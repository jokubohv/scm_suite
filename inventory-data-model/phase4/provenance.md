# Phase 4 P4-3 — D-09 provenance first slice (source-document registry + ledger DocumentLink)

**Owner:** `p4-provenance` (task-46) · **Date:** 2026-12-27 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–4 tree, prior head `0041_group_average_consolidation` →
**new head `0042_source_document_registry`** (42 revisions).
**Authority:** [`phase4/PHASE4-PLAN.md`](PHASE4-PLAN.md) P4-3; [`phase3/DECISIONS.md`](../phase3/DECISIONS.md) D-09;
`GAP-REMEDIATION-PLAN.md` M-04 / D-09 / Phase 4; NetSuite SCM reference set
(https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html).
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL only (`brave_lamarr` Postgres 16.16 container,
own databases `inv_p4_prov` and per-test temp DBs); `inv-s0-gate` untouched; no container cleanup; no contract files
edited; no `source_doc_type`/`source_doc_id` column removed; no full generic document rewrite.

---

## 1. Decision and NetSuite reference

NetSuite references consulted (reference data only; no NetSuite parity is claimed):

* **Inventory Transfer Orders** — https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html
  ("Inventory Transfer Orders", Inventory Management → Basic Inventory Management → Transferring Inventory):
  * "Transfer orders you create and process are **linked to any related item fulfillments and to item receipts**."
  * A transfer order is stage-based: approval commits source stock and raises destination On Order; **fulfilment**
    removes items from source On Hand and moves value to Inventory in Transit; **receipt** adds items to destination
    On Hand and removes destination On Order. "Lines on transfer orders cannot be partially fulfilled or partially
    received" (repo D-04 whole-line); a **basic inventory transfer changes both locations in one step** (repo T-09).
  * Transfer orders post to Inventory in Transit, not COGS (repo T-10/T-11 value-only cost behaviour is unchanged).
* **SCM root set** — https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html (reference
  hierarchy; Inventory Management book `book_N2249433.html`).
* D-09 (phase 3) already records the boundary: "source transactions are the audit trail. There is no NetSuite
  `DocumentLink` record for this repo's ledger." NetSuite has explicit transaction families and no single generic
  stock document; this repo keeps its explicit tables (no-go on generic stock-document rewrite) and uses
  `platform.document_link` as a **repo extension** for typed provenance edges, plus `transfer_order_stage_link`
  (M-14) as the transfer-order line/stage authority.

**Decision implemented (first slice, D-09):** add a global source-document registry
(`platform.source_document_type`, 35 codes seeded from the exhaustive `source_doc_type` literal inventory of app
code) and a reusable provenance helper (`app/core/document_links.py`). Wire it into the one ledger posting path so
every **new** `LedgerService.post` with a source document writes typed, idempotent `platform.document_link` edges:
`LEDGER_SOURCE` (registered source document → posted `INVENTORY_TRANSACTION`) and, for reversals,
`LEDGER_REVERSAL` (original transaction → reversal transaction). The legacy
`inventory_transaction.source_doc_type` / `source_doc_id` columns stay (compatibility window); existing boundary
`document_link` writers/read API are unchanged and no free-text column is removed in this slice. Backfill/repair,
boundary-writer migration, a registry read endpoint, a provenance completeness gate and posted-transaction FK
validation remain **P4-3b**.

Why not a strict "registry everywhere" rewrite now: P4-3 is explicitly high-churn and the plan requires a
compatibility window; 26 boundary `posted_transaction_id` columns, `serial_ids[]` arrays and boundary suppliers of
free-text source labels still need a migration/backfill plan. This slice establishes the vocabulary and the ledger
provenance authority without breaking the ledger API, the legacy columns or the existing boundary link graphs.

---

## 2. Source-document registry `platform.source_document_type`

### 2.1 Shape (migration 0042, SQLAlchemy metadata `app/core/models/platform.py`)

| Column | Type | Notes |
|---|---|---|
| `code` | `text NOT NULL`, **PK** | exact legacy `source_doc_type` string, case-sensitive, 1–64 chars (`'^[A-Za-z][A-Za-z0-9_.:-]{0,63}$'`) — same shape as the public document-link entity-type pattern; `quality.inspection` keeps its dotted lower-case legacy form |
| `label` | `text NOT NULL` | human label |
| `domain` | `text NOT NULL` | `INVENTORY`, `PROCUREMENT`, `COSTING`, `MANUFACTURING`, `WMS`, `QUALITY`, `CONSIGNED`, `SALES` (CHECK) |
| `description` | `text NULL` | what document/posting writes the code (seed documentation) |
| `is_active` | `boolean NOT NULL DEFAULT true` | `false` retires a code for new provenance; historical rows/edges remain readable; inherited legacy reversals pass through (§3.4) |
| `created_at` / `updated_at` | `timestamptz NOT NULL DEFAULT now()` | `trg_source_document_type_touch` maintains `updated_at` |
| `version` | `integer NOT NULL DEFAULT 1` | optimistic version (system/owner maintenance) |

Constraints/indexes: PK `pk_source_document_type` (`code`); CHECK `ck_source_document_type_code_format`,
`ck_source_document_type_domain`; index `ix_source_document_type_domain (domain, is_active)`; touch trigger. **No
`tenant_id`, no RLS/policies, no FK** — global/system reference data like `platform.currency`, shared by all tenants.
`platform_app` receives **SELECT only** when the role exists (migration owner seeds/writes).

### 2.2 Seeded codes — all 35 (system-managed, `is_active = true`)

| Domain | Codes |
|---|---|
| INVENTORY (8) | `INVENTORY_ADJUSTMENT`, `INVENTORY_WORKSHEET`, `INVENTORY_TRANSFER`, `INVENTORY_DISTRIBUTION`, `INVENTORY_COUNT`, `TRANSFER_ORDER`, `ORDER_FULFILLMENT`, `ORDER_RETURN` |
| PROCUREMENT (9) | `ITEM_RECEIPT`, `VENDOR_BILL`, `VENDOR_BILL_VARIANCE`, `VENDOR_BILL_LANDED_COST_VARIANCE`, `VENDOR_CREDIT`, `VENDOR_RETURN`, `SPECIAL_ORDER_LINK`, `PURCHASE_ORDER`, `STANDALONE` |
| COSTING (6) | `COST_REVALUATION`, `COST_REVALUATION_REVERSAL`, `COGS_ADJUSTMENT`, `COGS_ADJUSTMENT_REVERSAL`, `LANDED_COST`, `LANDED_COST_REVERSAL` |
| MANUFACTURING (3) | `ASSEMBLY_BUILD`, `ASSEMBLY_UNBUILD`, `WIP_TRANSACTION` |
| WMS (6) | `WMS_INVENTORY_CREATE`, `WMS_PUTAWAY_TASK`, `WMS_PICK_TASK`, `WMS_SHIPMENT`, `WMS_REPLENISHMENT_TASK`, `WMS_STATUS_CHANGE_TASK` |
| QUALITY (1) | `quality.inspection` (legacy dotted lower-case kept exactly; T-30 hold/release) |
| CONSIGNED (1) | `CONSIGNMENT_TRANSFER` |
| SALES (1) | `SALES_ORDER` (order-boundary demand source; not a ledger posting source today) |

The seed is the exhaustive scan of `source_doc_type` literals/assignments in non-test app code (`app/modules`,
`app/core`, `app/api`) at 0041, including ternary expressions and tuple unpacking. **Not registry codes:**

* `IMPORT` is an `adjustment_source`, not a `source_doc_type`. Import rows post as `INVENTORY_ADJUSTMENT`
  (`adjustment_source = 'IMPORT'`) with batch/row links; the ledger edge is from that adjustment id.
* `STANDARD` is a work-order/assembly type and a costing method, not a source-document type.
* `PURCHASE_ORDER` and `STANDALONE` are vendor-bill **event** source labels and `SALES_ORDER` is an order-boundary
  demand source; seeded for vocabulary completeness, they do not create ledger provenance edges in this slice.
* Test-only labels previously used in fixtures (`TEST_RECEIPT`, `TEST_TO`, `PURCHASE_RECEIPT`, `C02B_TEST`, ...) were
  replaced with registered codes (no test weakening) so new postings are always typed.
* The earlier "27 free-text literals (26 UPPER_SNAKE + `quality.inspection`)" count in M-04 / API-REVIEW was an
  audit snapshot; the exhaustive 0041 scan (assignments, keyword args, dict keys, ternaries, tuple unpacking)
  yields **32 ledger-posting codes + 3 event/boundary labels = 35**. The registry and its static scan test are the
  current authority; `IMPORT`/`STANDARD` were explicitly considered and excluded as non-`source_doc_type`.

Seed is idempotent (`INSERT ... ON CONFLICT (code) DO NOTHING`). `is_active=false` is the retirement mechanism;
a registry read API and tenant-specific codes are P4-3b.

---

## 3. Link semantics

`app/core/document_links.py` is the reusable helper:

* `get_source_document_type` / `list_source_document_types` / `require_source_document_type` — registry reads and
  validation (registered + active; malformed/missing → `SourceDocumentTypeNotFound`; retired →
  `SourceDocumentTypeInactive`).
* `create_document_link` — reuses the public API's `normalize_document_link_payload` validation (link-type pattern,
  entity-type pattern, UUID ends, non-negative finite qty/amount, no self-link) and inserts with
  `ON CONFLICT (tenant_id, link_type, from_type, from_id, to_type, to_id) DO NOTHING`, returning the new id or
  `None` when the natural key already existed. No `audit_event` row is written by this helper: the posting itself is
  the audit/outbox trail and the edge is inserted in the caller's transaction (a posting failure rolls it back).
* `record_ledger_provenance` — writes the ledger edges for one posted transaction.

### 3.1 `LEDGER_SOURCE`

`from_type = source_doc_type` (registered code), `from_id = source_doc_id`, `to_type = INVENTORY_TRANSACTION`,
`to_id = transaction_id`.

* Written for every new posting that carries **both** a registered `source_doc_type` and a `source_doc_id` (T-01
  receipt, T-07/T-08 adjustment/worksheet, T-09 transfer, T-10/T-11 TO legs, T-12/T-13 fulfillment/return, T-14 kit,
  T-15/T-16 build/unbuild, T-17/T-18/T-19 WIP, T-20/T-23 count variances, T-21/T-22 consigned, T-24/T-25/T-26/T-27
  value documents, T-28 drop-ship, T-29 bin transfer, T-30 status change, imports' T-07 adjustments).
* `qty` = `abs(total_qty_base)`, `amount_base` = `abs(total_value_base)` of the posted header, taken **after**
  costing valuation and stored non-negative to honour the existing document-link invariant/API. Balanced internal
  movements whose header totals net to zero (T-09 transfer, T-10/T-11 TO legs, a mixed count whose positive and
  negative variances offset) therefore carry `0`; the signed ledger lines remain the quantity/value truth.
  Value-only documents carry `qty = 0` and the absolute value.
* A registered `source_doc_type` with **no** `source_doc_id` remains a valid legacy label (the transaction header
  still stores it) and writes **no** edge. A `source_doc_id` **without** a `source_doc_type` is rejected
  `SOURCE_DOCUMENT_TYPE_REQUIRED` (except an inherited legacy reversal, §3.4).
* Validation occurs after the idempotency replay check and before fiscal-period resolution/valuation/insert. Unknown
  code → `UNKNOWN_SOURCE_DOCUMENT_TYPE` (HTTP 422, message names `platform.source_document_type`); retired code →
  `SOURCE_DOCUMENT_TYPE_INACTIVE` (422). Nothing is written on rejection.

### 3.2 `LEDGER_REVERSAL`

`from_type = INVENTORY_TRANSACTION`, `from_id = original transaction id`, `to_type = INVENTORY_TRANSACTION`,
`to_id = reversal transaction id`; `qty`/`amount_base` = absolute totals of the reversal transaction.

* Written when the posting command carries `reversal_of_transaction_id` — i.e. `LedgerService.reverse()` (generic
  transaction reverse, document reverse for adjustments/worksheets/transfers, procurement receipt/bill/landed-cost
  reverse, WMS/manufacturing/consigned reverses through `PostingPort.reverse`).
* The reversal **also** inherits the original `source_doc_type`/`source_doc_id` on its header and receives its own
  `LEDGER_SOURCE` edge (source document → reversal) when that source is registered. Thus provenance of a reversal is
  reachable both from the source document (both transactions) and from the original transaction (the reversal).
* Idempotent: `reverse()` returns a pre-existing reversal before posting; `post()` replay returns the existing
  transaction; `ON CONFLICT DO NOTHING` protects retries. There is no reverse-direction (reversal → original) edge.

### 3.3 Value-document reversals are compensating documents

`cost_revaluation`, `cogs_adjustment` and `landed_cost` reverse by posting a **new** value transaction with the
distinct source type `COST_REVALUATION_REVERSAL` / `COGS_ADJUSTMENT_REVERSAL` / `LANDED_COST_REVERSAL` and the same
document id — it is not `LedgerService.reverse()` and carries no `reversal_of_transaction_id`. Those transactions get
their own `LEDGER_SOURCE` edge from the `*_REVERSAL` source type and **no** `LEDGER_REVERSAL` edge; source→reversal is
the consistent chain. Landed cost that bridges to a receipt/vendor bill is sourced from `ITEM_RECEIPT`/`VENDOR_BILL`
(the actual-estimated mapping is unchanged).

### 3.4 Legacy / unregistered source compatibility

* Existing rows are untouched and not backfilled. A pre-0042 row with an unregistered free-text label remains
  readable and replays under its idempotency key (replay returns before validation).
* A **reversal of an existing row** that inherits an unregistered/retired source reference — or an untyped
  `source_doc_id` — is passed through on the reversal header (columns stay identical) and writes **only**
  `LEDGER_REVERSAL` — no `LEDGER_SOURCE` edge is created from a code that may not be an edge `from_type`, and no
  registry row is fabricated. This keeps old rows reversible.
* An arbitrary **new** posting with an unregistered or retired code is rejected 422; the pass-through applies only
  when `reversal_of_transaction_id` points at a row whose source type/id equal the inherited values.
* Fresh-rebuild path (Phase 3 W2: SCM data disposable) has no legacy rows; all app writers use registered codes.

### 3.5 What is unchanged

* Legacy `inventory_transaction.source_doc_type` / `source_doc_id` columns, indexes, API DTOs and
  `GET /api/v1/inventory-transactions?source_doc_type=&source_doc_id=` filters keep working; postings still store the
  exact validated values on the header.
* Existing boundary `document_link` writers and their link types are untouched: quality
  (`QUALITY_HOLD:*`/`QUALITY_RELEASE`), counts (`INVENTORY_COUNT_VARIANCE`/`INVENTORY_COUNT_CONSIGNED_ADJUSTMENT`),
  procurement landed-cost bridges (`LANDED_COST_ESTIMATE*`/`LANDED_COST_ACTUAL*`/...), pricing (`APPLIED_TO`),
  item master (`TYPE_MIGRATION`), coupons etc. A posting that already had a domain link now has the ledger provenance
  edge **in addition** (same `from_type`/`from_id`/`to_type`/`to_id`, different `link_type`).
* `/api/v1/document-links` (create/list/detail/guarded delete), its filters, append-only trigger and RLS are
  unchanged; ledger edges are normal rows readable through the same API.
* `transfer_order_stage_link` remains the TO line/role/qty provenance authority (M-14/D-09); `LEDGER_SOURCE` is
  doc-level provenance for each T-10/T-11 stage transaction and does not replace stage links.

---

## 4. Compatibility / deprecation window

`source_doc_type` / `source_doc_id` are **retained**; no removal, rename or data rewrite in this slice.

* **Window:** open-ended through Phase 4 and at least until the boundary/free-text writers are migrated (P4-3b) and
  an explicit signed removal decision exists. Removal candidate (not scheduled): a later migration that (a) migrates
  every remaining app writer and read consumer to `platform.document_link`/the registry, (b) has a backfill/repair
  plan or relies on the accepted fresh-rebuild path, (c) keeps API compatibility for one deprecation window, and
  (d) updates this document/DATA-MODEL. Until then the columns are the compatibility record and remain in APIs.
* **New postings:** `source_doc_type` must be a registered, active code when present; `source_doc_id` requires a type.
* **Old rows:** readable/replayable; a retrieval by `source_doc_type` still works. No link backfill is performed;
  legacy rows without edges are not claimed as linked. Reversal of a legacy row with an unregistered/retired label
  passes through and gets `LEDGER_REVERSAL` only (§3.4).
* **Callers:** callers that send a custom free-text `source_doc_type` on a new ledger posting must switch to a
  registered code (or a registry extension in P4-3b); callers that only read old rows are unaffected.

---

## 5. Migration `0042_source_document_registry`

File: `app/migrations/versions/0042_source_document_registry.py` (`down_revision = "0041_group_average_consolidation"`).

* **Upgrade** — `create_table(op, models.source_document_type)` from the SQLAlchemy metadata (PK, 2 CHECKs, explicit
  index), `install_updated_at_trigger`, idempotent 35-row seed (`ON CONFLICT (code) DO NOTHING`), conditional
  `GRANT SELECT` to `platform_app` when the role exists. `0001_platform_core` does not create the table (not in
  `REVISION_0001_TABLES`); this revision is both the fresh-build and the 0041→0042 dirty path. No data migration;
  existing ledger rows/links are not read or touched (no backfill).
* **Downgrade** — `DROP TABLE IF EXISTS platform.source_document_type CASCADE` (via `drop_table`): removes the
  registry/lookup only. Legacy `source_doc_type`/`source_doc_id` columns and existing `document_link` rows (including
  ledger `LEDGER_SOURCE`/`LEDGER_REVERSAL` rows from the 0042 window) survive. Re-upgrade recreates and re-seeds the
  same 35 codes.
* **Guards** — no preflight needed (new table, no data change). Refresh/rollback re-runs are safe: seed is
  `ON CONFLICT DO NOTHING`; table create/drop is the only DDL.

---

## 6. Measured counts — before (0041) vs after (0042)

Measured on fresh disposable PostgreSQL 16 (`inv_p4_prov`, `alembic upgrade head`, empty operational tables); the
0041→0042 dirty path and downgrade/re-upgrade are covered by the migration test and produce the same catalog.

| Metric | At 0041 | At 0042 | Δ |
|---|---|---|---|
| oracle tables | 287 | **288** | +1 `platform.source_document_type` |
| oracle FKs | 865 | **865** | 0 (global reference table, no FK) |
| oracle unique/PK constraints | 827 | **828** | +1 `pk_source_document_type` (`code`) |
| oracle CHECK constraints | 559 | **561** | +2 `ck_source_document_type_code_format`, `ck_source_document_type_domain` |
| oracle indexes | 1258 | **1260** | +2 (PK index + `ix_source_document_type_domain`) |
| costing / DEFAULT partitions | 48 / 3 | 48 / 3 | 0 |
| baseline `core_tables` | 86 | **86** | 0 (registry is platform, outside the 6-schema core) |
| baseline `core_partitions` | 57 | 57 | 0 |
| baseline `migration_only_fks` | 43 | 43 | 0 |
| baseline `metadata_fks` (core) | 257 | **257** | 0 |
| baseline `installed_fks` (core) | 300 | **300** | 0 |
| model entities | 51 | **52** | +1 `SourceDocumentType` |
| model relationships | 69 | 69 | 0 |
| model physical core tables | 86 | 86 | 0 |
| FK appendix edges / entity pairs | 112 / 99 | **112 / 99** | 0 (no new FK; `fk_edges.json` unchanged) |
| model validation | 51/51 PASS | **52/52 PASS** | +1 registry metadata check |
| Alembic chain | 41 revisions | **42 revisions** | +1 (single linear head 0042) |

Baseline `--strict` at 0042: exit 0 — `alembic=match core_tables=86/86 core_partitions=57/57 migration_fks=43/43
installed_fks=300/300`; probes **35 total, 35 ok, 0 unavailable, 0 error, 0 with rows**. Oracle `--check`: **ORACLE
MATCH: 288 tables, 865 FKs, 828 unique/PK, 561 checks, 1260 indexes, 48 costing partitions, 3 default partitions**.
Registry RLS: 0 RLS / 0 policies / 0 FKs (global reference rows; existing `platform.document_link` RLS unchanged).
`tools/phase3_checks.py` on the fresh head: exit 0, **22/22 gates PASS**.

---

## 7. Tests and evidence

All DB tests ran on the disposable PostgreSQL 16 container (`postgres:16-alpine`, `brave_lamarr`, port 32770, DB
`inv_p4_prov` built fresh by `alembic upgrade head`; per-test temp DBs for migration tests). No production DB, no
commit/push, `inv-s0-gate` untouched.

| Suite / command | Result |
|---|---|
| `pytest app/tests/migrations/test_0042_source_document_registry.py -q` | **4 passed** — static head/manifests/M26/metadata/35-code vocabulary; fresh head shape (columns/defaults/PK/2 CHECKs/index/touch trigger/no RLS, no policies, no FK), 35 seeded active rows, malformed-code/domain and duplicate-code rejection, touch trigger, conditional `platform_app` SELECT-only grant, downgrade/re-upgrade; dirty `0041→0042` (legacy `LEGACY_CUSTOM` transaction + `LEGACY_LINK` edge survive upgrade/downgrade/re-upgrade, no backfilled `LEDGER_*` edge). |
| `pytest app/tests/unit/document_links/test_document_links_pure.py -q` | **6 passed** — link/entity constants match public API patterns; seed exactly 35 unique codes incl. `quality.inspection`, not `IMPORT`/`STANDARD`; scan of app-code `source_doc_type` literals all registered; malformed code/error paths; `create_document_link` validation (negative qty/amount, bad types, self-link, zero totals). |
| `pytest app/tests/integration/inventory_ledger/test_provenance_links.py -q` | **9 passed** — receipt `LEDGER_SOURCE` fields + qty 5/amount 20 + legacy header + idempotent replay + `/api/v1/document-links` list/detail/filter over the real artifacts app; adjustment doc (qty 6/amount 24) and one-step transfer doc (balanced 0/0, real balances moved); TO create→approve→fulfil→receive (two `LEDGER_SOURCE` edges from `TRANSFER_ORDER` to T-10/T-11, stage links intact); import batch rows (2 edges from `INVENTORY_ADJUSTMENT`, batch/row chain intact); reversal (`LEDGER_SOURCE` original+reversal + `LEDGER_REVERSAL` original→reversal, replay no-op, sourceless reversal only `LEDGER_REVERSAL`); unknown/inactive/untyped rejection (422, nothing written), type-only legacy label, legacy-key replay; legacy `LEGACY_CUSTOM` inversion pass-through and retired-code reversal pass-through; global registry + tenant-isolated edges via repository and non-owner RLS probe. |
| `pytest app/tests/invariants -q` (incl. `test_quality_hold_status.py`) | **135 passed, 1 skipped** — the quality hold T-30 test now also asserts the `LEDGER_SOURCE` edge from the legacy dotted code `quality.inspection` to the posted transaction (abs header qty/amount); all other invariants incl. append-only/RLS/TO/count/costing stay green. |
| `pytest app/tests/integration/counts/test_counts_phase3.py app/tests/integration/inventory_ledger/test_imports_posting.py -q` | **27 passed** — count tests now assert the existing count-domain links **plus** `LEDGER_SOURCE` (owned T-20, mixed T-20/T-23, consigned-only T-23; absolute header qty/amount, 0 qty/amount for balanced variance kept explicit); import `_assert_c12` now also asserts a `LEDGER_SOURCE` edge per POSTED row from its adjustment with abs qty/amount and no duplicate edge. |
| `pytest app/tests/integration/inventory_ledger/test_transfer_order_flow.py app/tests/integration/manufacturing/test_wip_close_real_ledger.py app/tests/integration/costing/test_value_documents.py app/tests/integration/procurement/test_landed_cost_bridge.py app/tests/integration/platform_artifacts/test_document_links_api.py app/tests/integration/platform_data -q` | **35 passed** — TO flow unchanged; WIP real ledger asserts T-17/T-18/T-19 `LEDGER_SOURCE` edges (close 0/60); revaluation/COGS compensate reversals assert `*_REVERSAL` source edges; landed-cost bridge asserts `VENDOR_BILL` edges to T-04 + T-26 (20 + 12 = 32); existing document-link API tests (create idempotent, query filters/isolation, guarded delete, validation) remain green; platform metadata/schema tests now expect 35 platform tables. |
| `pytest app/tests/migrations -q` | **98 passed** — includes new 0042, updated 0001/phase2-exit oracle metadata counts (288 / 865 / 828), head-suffix assertions for 0035–0041 and the 0041 fresh/dirty tests now expecting post-`upgrade head` version 0042; 0033/0034 FK counts unchanged. |
| `pytest app/tests/integration -q` | **570 passed, 7 failed, 4 skipped** (581 collected; the 7 failures are exactly the pre-existing known set in `RELEASE-READINESS.md` §4.1: platform admin/finance/outbox/attachments/problem-json and the `available_to_build` outbox-partition fixture; none touch ledger/provenance; previously 561 passed / 7 known / 4 skipped, +9 new provenance tests). |
| `pytest app/tests/unit -q` | **895 passed, 5 skipped** (with DB URL; see run log; +6 new pure tests). |
| `pytest app/tests/contracts -q` | **158 passed** — no route/schema/DTO/scope changed; contracts/runtime artifacts untouched (lead-owned). |
| `python3 tools/phase2_oracle.py --dsn … --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH** (288 / 865 / 828 / 561 / 1260 / 48 / 3) |
| `python3 tools/inventory_baseline.py --dsn … --no-row-counts --strict` | **exit 0** — 86/86 core, 57/57 partitions, 43/43 migration-only, 300/300 installed; 35/35 probes ok |
| `python3 -m app.migrations.chain_guard --manifest design/feature-sets.json --require-complete` | **OK** — 42 revisions, single linear head `0042_source_document_registry` |
| `python3 tools/feature_sets.py validate`; `python3 tools/check_parallel_plan.py` | OK — 16 sets / 116 edges / 21 contracts / 10 waves; plan tasks=22, migrations=42 |
| `python3 inventory-data-model/build_model.py`; `python3 inventory-data-model/validate_model.py --write-report` | build prints 52 entities / 69 relationships / 86 core tables / 151 edges; validate **PASS 52/52** |
| `python3 tools/phase3_checks.py --dsn … --json` (fresh head 0042, empty data) | **exit 0; 22/22 gates PASS**, 0 failures/violations |
| `python3 -m ruff check` + `python3 -m mypy` on changed app files | see run log (`All checks passed`; mypy clean on changed modules/helper) |

**Contracts:** no endpoint, request/response DTO, scope or schema was added/changed. `app/contracts/*`,
`deployment/runtime.openapi.json` and contract tests were not edited; runtime at P4-3 first slice was 985 paths / 1,263 ops (now 988 / 1,266 after P4-3b + D-13 + residual sweep) and the
contract suite stays 158 passed. A read-only registry endpoint is deliberately left to P4-3b (would require a
contract addition/regen).

---

## 8. Files changed

| File | Change |
|---|---|
| `app/core/models/platform.py` | New `source_document_type` table (PK/2 CHECKs/index/touch); `REVISION_0042_TABLES`; `ALL_TABLES` 34→35; docstring. |
| `app/core/document_links.py` | **new** reusable helper: registry reads/validation, `create_document_link` (API-equivalent validation + idempotent insert), `record_ledger_provenance`, `LEDGER_SOURCE`/`LEDGER_REVERSAL` constants, typed registry errors. |
| `app/modules/inventory_ledger/service.py` | `validate_command` normalises/strips source type and UUID source/reversal ids; `post()` validates source types (unknown/inactive/untyped → 422; inherited legacy/retired reversal pass-through), writes `LEDGER_SOURCE`/`LEDGER_REVERSAL` in the posting transaction; legacy header columns unchanged. |
| `app/migrations/versions/0042_source_document_registry.py` | **new** migration: metadata-driven table + touch trigger + 35-code seed + conditional SELECT grant; downgrade drops lookup only. |
| `app/tests/unit/document_links/test_document_links_pure.py` | **new** 6 pure tests (patterns, 35-code seed, app-literal scan, error paths, API-equivalent validation). |
| `app/tests/migrations/test_0042_source_document_registry.py` | **new** 4 migration tests (static, fresh, dirty/round-trip). |
| `app/tests/integration/inventory_ledger/test_provenance_links.py` | **new** 9 real-Postgres provenance tests (receipt/adjustment/transfer/TO/import/reversal/validation/legacy pass-through/RLS+registry). |
| `app/tests/integration/counts/test_counts_phase3.py`; `app/tests/integration/inventory_ledger/test_imports_posting.py`; `app/tests/integration/manufacturing/test_wip_close_real_ledger.py`; `app/tests/integration/costing/test_value_documents.py`; `app/tests/integration/procurement/test_landed_cost_bridge.py`; `app/tests/invariants/test_quality_hold_status.py` | Real-writer provenance assertions added (count links incl. `LEDGER_SOURCE`; import C-12 + `LEDGER_SOURCE`; WIP T-17/T-18/T-19; revaluation/COGS compensating reversals; VENDOR_BILL → T-04/T-26; `quality.inspection` → T-30). |
| `app/tests/integration/reporting/test_stock_ledger_reporting.py`; `app/tests/integration/wms/conftest.py`; `app/tests/integration/costing/test_posting_port_integration.py`; `app/tests/integration/costing/test_group_average.py`; `app/tests/integration/manufacturing/test_wip_close_real_ledger.py`; `app/tests/integration/inventory_ledger/test_detail_value_allocation.py`; `app/tests/integration/inventory_ledger/test_costing_adapter.py`; `app/tests/integration/phase3/_helpers.py` | Test-only unregistered source labels replaced with registered codes (`TEST_RECEIPT`→`ITEM_RECEIPT`, `TEST_TO`→`TRANSFER_ORDER`, `TEST_FULFILLMENT`→`ORDER_FULFILLMENT`, `TEST_WORKSHEET`→`INVENTORY_WORKSHEET`, `C02B_TEST`→`INVENTORY_ADJUSTMENT`, `PURCHASE_RECEIPT`→`ITEM_RECEIPT`); no assertions weakened. |
| `app/tests/migrations/test_0001_0002_0003.py`, `test_0035..0041` (incl. 0041 fresh/dirty `upgrade head` = 0042), `test_phase2_exit_gates.py`; `app/tests/integration/platform_data/test_platform_schema_live.py`, `test_models_metadata.py`; `app/tests/unit/tools/test_inventory_baseline.py` | Head 0042 / platform 35 tables / 288 metadata tables / 828 unique-PK / 288 oracle tables updated; platform metadata test documents the global registry exception. |
| `tools/phase2_oracle.py`; `inventory-data-model/phase2/expected-head-catalog.json` | `EXPECTED_HEAD` 0042; snapshot regenerated (288/865/828/561/1260; counts Δ = +1 table, +1 unique/PK, +2 checks, +2 indexes). |
| `tools/inventory_baseline.py` | Head/notes only; `TARGETS` unchanged (86/57/43/257/300; registry is outside the core and adds no FK). |
| `design/DATA-MODEL.md`; `design/feature-sets.json`; `design/parallel-plan.json`; `design/ARCHITECTURE.md`; `design/FEATURE-SETS.md` | 288 base tables / platform 35; registry table row, `document_link` LEDGER semantics; M26 migration row; seed/reference row; migration registered (feature-sets FS-00 + parallel-plan PAR-00); counts refreshed. |
| `inventory-data-model/build_model.py`; `validate_model.py`; `inventory-data-model.json`; `ENTITY-CATALOGUE.md`; `inventory-erd.mmd`; `physical-coverage.md` | `SourceDocumentType` entity (52 entities; 86/86 core coverage unchanged; ERD unchanged 39 boxes/55 relations — supporting entity omitted), `DocumentLink` implemented notes, `InventoryTransaction` source note, D-09 resolution, `current_head` 0042, 52/52 validator check + README token; regenerated artifacts. |
| `inventory-data-model/README.md`, `INVENTORY-DATA-MODEL.md`, `STATUS.md`, `VALIDATION.md`, `DATA-FLOWS.md`, `phase0/BASELINE.md` | Current-state counts/head/provenance text refreshed; BASELINE §0c head-0042 refresh. |
| `inventory-data-model/phase4/provenance.md`, `PHASE4-STATUS.md`, `PHASE4-PLAN.md` | This record; P4-3 status/acceptance/next. |

**Not touched:** `app/contracts/**`, `deployment/runtime.openapi.json`, contract tests (lead-owned; no API change
anyway); `inventory-data-model/verification/fk_edges.json` (no FK change); historical verification/phase-3 evidence
and `phase0/audit.before.json`; no production DB, no commit/push, no container cleanup, `inv-s0-gate` untouched.

---

## 9. Residual / P4-3b (remaining D-09 work)

1. **Boundary/free-text writers not migrated:** quality, counts, WMS, manufacturing, consignment, procurement,
   pricing, item master and other boundary modules keep their domain `document_link` writers and their free-text
   `source_doc_type` usage; the registry now validates ledger postings only. Migrating those writers (and
   `serial_ids[]`, bare lot/FK references) to one generic typed-link contract is the rest of D-09.
2. **Legacy columns remain:** `inventory_transaction.source_doc_type/source_doc_id` (and boundary
   `posted_transaction_id` references) are retained; no removal until the deprecation window/migration criteria in §4
   are met. No backfill of `LEDGER_SOURCE` edges for pre-0042 rows; no legacy repair.
3. **No provenance completeness gate yet:** `phase3_checks.py` still has 22 gates; a C-22/read-only check for
   "new POSTED txn with source id ⇒ LEDGER_SOURCE edge (registry-known sources)" would flag legacy/direct-insert
   fixtures and needs a defined scope/exception list before gating. Not added in this slice (gate count unchanged).
4. **No posted-transaction FK/validated-link enforcement:** `document_link` ends stay polymorphic;
   `posted_transaction_id` columns are not FKs (Phase 3 D-09 deferral); FK/validated-link enforcement is P4-3b.
5. **No registry API:** no read-only `GET` endpoint for the registry (would add a contract operation/regen and a scope
   decision); registry is read via SQL/`app/core/document_links.py`. Tenant-specific registry codes/extensions are not
   supported (global 35-code system registry only); `is_active=false` can retire a code but there is no admin API.
6. **Casing/format:** codes are exact/case-sensitive (legacy `quality.inspection`); `validate_command` strips
   surrounding whitespace only. A free-text label that differs in case is rejected as unknown (no silent normalisation).
7. **Value-document reversal semantics:** `COST_REVALUATION_REVERSAL`/`COGS_ADJUSTMENT_REVERSAL`/
   `LANDED_COST_REVERSAL` are compensating documents (own `LEDGER_SOURCE`, no `LEDGER_REVERSAL`); if a
   txn→txn `LEDGER_REVERSAL` is also wanted for them, the value-document services would need to set
   `reversal_of_transaction_id` (not done; existing behaviour/status semantics unchanged).
8. **`qty`/`amount_base` meaning:** absolute header totals; balanced internal movements (T-09, T-10/T-11, offsetting
   count variances) carry 0 and the signed ledger lines are authoritative. A consumer wanting moved-line magnitudes
   should read the transaction lines, not the edge.
9. **P4-4 / P4-5** remain planned and were not touched; complete Phase 4 exit still requires their decisions plus
   independent review of this slice (review 16) and lead contract/release bookkeeping.

---

## 10. P4-3b — provenance completion (boundary writers, registry API, completeness gate)

**Owner:** `p4-provenance-b` (task-48) · **Date:** 2026-12-27 (America/New_York)
**Baseline/head:** `main` @ `8058075` + uncommitted Phase 0–4 tree; head stays **`0042_source_document_registry`**
(42 revisions). **No migration 0043 was needed** — no table/index/constraint change; catalog counts are unchanged
(§10.7).
**Authority:** [`phase4/PHASE4-PLAN.md`](PHASE4-PLAN.md) P4-3; [`phase3/DECISIONS.md`](../phase3/DECISIONS.md) D-09;
`GAP-REMEDIATION-PLAN.md` M-04 / D-09 / Phase 4; NetSuite SCM reference set
(https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html), Inventory Transfer Orders
(https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html).
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL only (`brave_lamarr`, own DBs
`inv_p4_prov_b` and per-test temp DBs); `inv-s0-gate` untouched; no contract files or design/model manifests edited
by this task; no `source_doc_type`/`source_doc_id` column removed; no generic document rewrite.

### 10.1 Decision and NetSuite reference (what truly remained after P4-3)

The NetSuite references are **reference data only**, not a parity claim: Inventory Transfer Orders "are linked to any
related item fulfillments and to item receipts" (`section_N2308766`), and source transactions are the audit trail;
NetSuite has explicit transaction families and no single generic stock document (`set_N1734902`). The repo therefore
keeps explicit document tables plus `platform.document_link` as a typed provenance extension (D-09).

The P4-3 slice already covered every **ledger posting** path: WMS (`WMS_*`), manufacturing (`WIP_TRANSACTION`,
`ASSEMBLY_BUILD`, `ASSEMBLY_UNBUILD`), consigned (`CONSIGNMENT_TRANSFER`), counts (`INVENTORY_COUNT`), quality
(`quality.inspection`) and procurement/boundary postings all go through `LedgerService.post`, which validates the
source code against the 35-code registry and writes `LEDGER_SOURCE`/`LEDGER_REVERSAL`. The inventory in §10.2
established that the remaining D-09 work was **not** another ledger edge writer:

* **Non-ledger boundary `document_link` writers** still inserted rows directly (raw ORM/SQL, bypassing public-API
  shape validation and natural-key idempotency) with hand-written link types and `from_type`/`to_type` values;
  several source ends (`INVENTORY_COUNT`, `quality.inspection`, `ITEM_RECEIPT`, `VENDOR_BILL`) are registered
  source-document codes and were not registry-validated there.
* **Source types without a ledger posting** exist and are legitimate vocabulary: `PURCHASE_ORDER`/`STANDALONE` are
  vendor-bill creation-event/posting-rule labels (and journal-intent labels), and `SALES_ORDER` is the external
  order-boundary demand source. They are not `document_link` edges and require none; `IMPORT` is an
  `adjustment_source` and `STANDARD` a work-order/assembly type (not source codes), as recorded in §2.2.
* **No registry read API** (`GET`), **no provenance completeness gate**, **no written backfill/repair policy** and no
  explicit posted-link FK decision existed. Those are now delivered below.

**Decision implemented (P4-3b):**

1. Route every safe non-ledger boundary `document_link` writer through the shared helper
   (`app/core/document_links.py`: API-equivalent payload validation + `ON CONFLICT DO NOTHING` natural-key
   idempotency), validating registry-backed source ends; keep the one legacy non-public link family
   (`QUALITY_HOLD:<status id>` / target `inventory.transaction`) verbatim and document it as residual.
2. Expose a **read-only global registry API** with the existing `platform.reference.read` scope.
3. Add **`tools/provenance_checks.py`** — a read-only gate with 8 gates (P-00..P-07) and 3 report-only checks
   (R-01..R-03), a defined cutover and explicit legacy exemptions, positive/negative tests on disposable Postgres.
4. Define the **legacy deprecation window, backfill/repair policy and no-FK decision** (§10.6–§10.7); retain all
   legacy columns and existing links; no removal/rewrite.
5. Fix the pre-existing manufacturing movement-label mismatch discovered while proving real-ledger assembly
   provenance (§10.2, manufacturing) — no schema change.

### 10.2 Boundary provenance inventory and changes

| Family | Writer / link families | Source type(s) | P4-3b change | Status |
|---|---|---|---|---|
| **Quality** | `app/modules/quality/repository.py::link_document`; `QUALITY_HOLD:<status id>`, `QUALITY_RELEASE`, `QUALITY_IMAGE` | `quality.inspection` | `from_type` validated with `require_source_document_type`; `QUALITY_RELEASE`/`QUALITY_IMAGE` use `create_document_link` (shape validation + idempotent insert, preserving legacy target `inventory.transaction` and `platform.attachment`). `QUALITY_HOLD:<status id>` keeps its non-public link_type (lower-case/colon fails `LINK_TYPE_PATTERN`) and historical target verbatim via the existing direct insert (existing read paths/tests unchanged). T-30 hold/release postings already carry `LEDGER_SOURCE`. | Migrated where safe; legacy hold link format recorded residual |
| **Counts** | `counts/repository.py::document_links` → `INVENTORY_COUNT_VARIANCE`, `INVENTORY_COUNT_CONSIGNED_ADJUSTMENT`; `counts/approvals.py::link_request` → `COUNT_APPROVAL_REQUEST` | `INVENTORY_COUNT` | Both now validate `INVENTORY_COUNT` against the registry and insert via the shared helper (idempotent on the natural key; raw `version=1` inserts removed). T-20/T-23 ledger edges unchanged (already P4-3). | Migrated |
| **Procurement** | `procurement/service.py::_link_document` → `LANDED_COST_ESTIMATE`, `LANDED_COST_ACTUAL`, `LANDED_COST_ESTIMATE_REVERSAL`; `_link_reversal_document` → `VENDOR_BILL_REVERSAL`, `LANDED_COST_ACTUAL_REVERSAL`, `LANDED_COST_VARIANCE_REVERSAL` | `ITEM_RECEIPT`, `VENDOR_BILL` | Both helpers validate `from_type` against the registry and use `create_document_link`; targets `COSTING_LANDED_COST`/`COST_VARIANCE`/`INVENTORY_TRANSACTION` unchanged. The legacy `LANDED_COST_ESTIMATE_REVERSAL` edge keeps its historical negative `amount_base` through the narrow `allow_signed_amount=True` option (default validation still rejects negative amounts). | Migrated; signed legacy amount preserved |
| **WMS** | No direct `document_link` writer; six codes post through `PostingPort` → `LedgerService.post` | `WMS_INVENTORY_CREATE`, `WMS_PUTAWAY_TASK`, `WMS_PICK_TASK`, `WMS_SHIPMENT`, `WMS_REPLENISHMENT_TASK`, `WMS_STATUS_CHANGE_TASK` | No writer change needed (P4-3 already writes `LEDGER_SOURCE`). Tests now assert `LEDGER_SOURCE` for all six real paths: inventory create (source id = warehouse id), putaway (T-29), pick (T-13), manual shipment (T-13), replenishment (T-29), status change (T-30). | Covered by ledger helper |
| **Manufacturing** | No direct `document_link` writer; `WIP_TRANSACTION`, `ASSEMBLY_BUILD`, `ASSEMBLY_UNBUILD` post through `PostingPort` → `LedgerService.post` | `WIP_TRANSACTION`, `ASSEMBLY_BUILD`, `ASSEMBLY_UNBUILD` | No document-link writer change. **Incidental fix:** the real-ledger assembly build/unbuild writer used `movement_type` labels `ASSEMBLY_CONSUMPTION` / `ASSEMBLY_UNBUILD_RETURN`, which are not in the ledger `MOVEMENT_TYPES` CHECK vocabulary — real T-15/T-16 postings failed the line CHECK (existing tests used a recording port). Changed to the allowed `ASSEMBLY_BUILD` / `ASSEMBLY_UNBUILD` (`MOVEMENT_TYPE_MAP`/reporting already use these); real build→unbuild→reverse now posts and gets `LEDGER_SOURCE`/`LEDGER_REVERSAL`. No schema change. | Covered; movement label fix evidenced |
| **Consigned** | No direct `document_link` writer; `CONSIGNMENT_TRANSFER` posts through `PostingPort` → `LedgerService.post` | `CONSIGNMENT_TRANSFER` | No writer change. Flow test now asserts `LEDGER_SOURCE` (from transfer id to the posted transaction, abs header qty/amount) for receipt, consume, adjust and return postings. | Covered by ledger helper |
| **Pricing** | `pricing/repository.py::redeem_coupon` → `APPLIED_TO` (`COUPON` → `SALES_ORDER`); `_link` → `APPLIED_TO`/`SUPERSEDED_BY` (`PRICE_UPDATE` → `ITEM_PRICE`) | Not source-document codes (`COUPON`, `PRICE_UPDATE` are platform entity types) | Raw inserts replaced by `create_document_link` (shape validation + idempotent insert; discount/amount and `created_by` retained; server `created_at`/`updated_by` defaults). Tests assert coupon link fields and both price-update link families from a real apply. | Migrated (entity types, not registry codes) |
| **Item master** | `item_master/service.py::convert_to_inventory` → `TYPE_MIGRATION` (`ITEM` → `ITEM`) | Not a source-document code (`ITEM` entity type) | Raw SQL insert replaced by `create_document_link`; existing target lookup/replay retained. Tests assert endpoints/target and that replay leaves exactly one link. | Migrated (entity types, not registry codes) |
| **Event/boundary labels** | `PURCHASE_ORDER`, `STANDALONE` (vendor-bill created event / posting rules / journal intents); `SALES_ORDER` (order-boundary demand fixtures/contract) | n/a | No ledger posting in repo → no `LEDGER_SOURCE` edge expected; retained in the 35-code registry as vocabulary. Documented, not linked. | No link required |

Registry codes **not** used as `source_doc_type` in app code remain non-codes (`IMPORT`, `STANDARD`); the registry
stays exactly 35 codes (P-00 gates the set).

### 10.3 Shared helper changes (`app/core/document_links.py`)

* `KNOWN_DOCUMENT_LINK_TYPES` (16 families: `LEDGER_SOURCE`, `LEDGER_REVERSAL`, `QUALITY_RELEASE`,
  `QUALITY_IMAGE`, `INVENTORY_COUNT_VARIANCE`, `INVENTORY_COUNT_CONSIGNED_ADJUSTMENT`,
  `COUNT_APPROVAL_REQUEST`, `LANDED_COST_ESTIMATE`, `LANDED_COST_ACTUAL`,
  `LANDED_COST_ESTIMATE_REVERSAL`, `LANDED_COST_ACTUAL_REVERSAL`, `LANDED_COST_VARIANCE_REVERSAL`,
  `VENDOR_BILL_REVERSAL`, `APPLIED_TO`, `SUPERSEDED_BY`, `TYPE_MIGRATION`) + legacy
  `QUALITY_HOLD_LINK_TYPE_PREFIX = "QUALITY_HOLD:"` and `is_known_document_link_type()`.
* `KNOWN_PLATFORM_ENTITY_TYPES` (10 non-registry link-end types: `INVENTORY_TRANSACTION`,
  `inventory.transaction` (retained legacy quality target), `platform.attachment`, `APPROVAL_REQUEST`, `ITEM`,
  `COUPON`, `PRICE_UPDATE`, `ITEM_PRICE`, `COSTING_LANDED_COST`, `COST_VARIANCE`).
* `create_document_link(..., allow_signed_amount: bool = False)`: default behaviour is unchanged (API-equivalent
  validation via `normalize_document_link_payload` + `ON CONFLICT DO NOTHING` on `uq_document_link_key`). The opt-in
  relaxes **only** the non-negative `amount_base` check to a finite decimal for the one legacy estimate-reversal
  amount; `qty` and all other validation/self-link checks remain. No `audit_event` row is written by the helper
  (unchanged from P4-3).
* `record_ledger_provenance` unchanged; `LEDGER_SOURCE`/`LEDGER_REVERSAL` semantics unchanged.

### 10.4 Registry read API (contract/endpoint change)

Added to `app/api/routers/platform/artifacts.py` (router already registered in `app/api/main.py`; scope is existing
catalogued `platform.reference.read`, same as currencies/exchange-rates; no new scope/permission):

| Operation | Scope | Request | Response |
|---|---|---|---|
| `GET /api/v1/source-document-types` (`operationId` `list_source_document_type_codes_api_v1_source_document_types_get`, tag `platform-artifacts`) | `platform.reference.read` | Optional query `domain` (must be one of `SOURCE_DOCUMENT_TYPE_DOMAINS`, else 422 `VALIDATION_ERROR`); `include_inactive: bool = false` | `PlatformObject`: `{"items": [{"code","label","domain","description","is_active"}], "count": n}` ordered by `(domain, code)`; default only `is_active=true` |
| `GET /api/v1/source-document-types/{code}` (`operationId` `get_source_document_type_code_api_v1_source_document_types__code__get`) | `platform.reference.read` | Path `code` (exact/case-sensitive; e.g. `quality.inspection`) | `PlatformObject` object `{"code","label","domain","description","is_active"}` (retired codes readable); 404 `SOURCE_DOCUMENT_TYPE_NOT_FOUND` for unknown |

* Global, tenant-independent reference data (no `tenant_id`/RLS; no admin alias); authentication/`require_scope` is
  enforced by the router; a `platform.documentlink.read` token is denied 403 (tested).
* `ROUTE_SCOPES` in that module now includes the two `platform.reference.read` routes; the module router-scope unit
  test was updated. No `app/contracts/**`, `contracts/**` or `deployment/runtime.openapi.json` edits were made by
  this task: p4-residual/lead regenerated them after the router change. **Measured after regen:** contract == runtime
  **988 paths / 1,266 operations** (includes these +2 paths/+2 ops plus P4-2/reporting-export and stage-link ops;
  aggregate `x-skeleton` 0), contract suite **159 passed**.
* **Lead-owned count rebase pending:** `inventory-data-model/validate_model.py` still carries its pre-P4-3b
  "runtime has exactly 988 paths" check (lead-rebased to 988/1,266); at the P4-3b handoff README still said 985/1,263 and lead explicitly asked this agent not to edit
  those files while other Phase 4 agents are still landing endpoints (p4-reporting-b). At hand-off `validate_model.py`
  now reports 52/52 after lead rebased to 988/1,266 (model/entity/coverage/relationship checks pass);
  rebase to 988/1,266.

### 10.5 Provenance completeness gate (`tools/provenance_checks.py`)

New read-only tool; `tools/phase3_checks.py` is **not** changed (still 22 gates C-01..C-21). Same read-only
guarantees as phase3: `default_transaction_read_only=on`, one `REPEATABLE READ READ ONLY` transaction, every
statement checked by `assert_read_only_sql` (single SELECT/WITH, no DML/DDL/forbidden keywords), refuses to run
unless `transaction_read_only` is observed `on`. Report schema `inventory-provenance-gates/1`; CLI exit codes
0 = all selected gates PASS (report-only findings never fail), 1 = a gate FAILED, 2 = usage/connection/query/output
error. Options: `--dsn`, `--json`, `--output`, `--checks`, `--exclude`, `--kind gate|report-only`, `--tenant`,
`--legacy-before`, `--list`, `--label`, `--sample-limit`, `--statement-timeout-ms`, `--connect-timeout`.

| Check | Kind | Rule / scope |
|---|---|---|
| **P-00** Registry vocabulary | gate | `platform.source_document_type` contains exactly the 35 seeded codes, all with valid code format/domain/label (retired rows allowed). |
| **P-01** Ledger source completeness | gate | Every post-cutover `inventory_transaction` with a registered `source_doc_type` and non-null `source_doc_id` has exactly one `LEDGER_SOURCE` edge matching `(from_type, from_id, INVENTORY_TRANSACTION, transaction id)`. Active codes are gated for any row; inactive/retired codes are gated for non-reversal rows (history keeps its edge; inherited legacy pass-through reversals are exempt). |
| **P-02** Ledger reversal completeness | gate | Every post-cutover transaction with `reversal_of_transaction_id` has a matching `LEDGER_REVERSAL` edge original→reversal. |
| **P-03** Post-cutover source typing | gate | Post-cutover non-reversal transactions carrying a source label use a registered `source_doc_type`; untyped id/unregistered free-text labels fail. Inherited legacy/retired-source reversals are exempt (documented pass-through, §3.4) and reported by R-01. |
| **P-04** Ledger-edge integrity | gate | `LEDGER_SOURCE`: to-type `INVENTORY_TRANSACTION`, registered from-type, target exists, header `(source_doc_type, source_doc_id)` matches edge, edge `qty`/`amount_base` equal abs header totals. `LEDGER_REVERSAL`: both ends transactions, both exist, target `reversal_of_transaction_id = from_id`, abs totals match, no self-link. Components reported separately. |
| **P-05** Known link families | gate | Every post-cutover `platform.document_link.link_type` is one of the 16 known families or legacy `QUALITY_HOLD:<status id>`; free-text link types fail. |
| **P-06** Link endpoint vocabulary | gate | Every post-cutover link `from_type`/`to_type` is a registered source-document code or one of the 10 known platform entity types. |
| **P-07** Link reference integrity (no orphans) | gate | Transaction-target links (`to_type` `INVENTORY_TRANSACTION`/legacy `inventory.transaction`) reference an existing transaction; non-ledger boundary families (counts, quality, vendor bill/receipt, item, coupon, price update, approval request, landed cost, cost variance, item price, attachment) reference existing source/target documents in their owning tables. `LEDGER_SOURCE` external source docs are **not** existence-checked (deferred FK / external order-boundary source ids; header match is P-04). |
| **R-01** Legacy/pre-cutover provenance report | report-only | Pre-cutover unlinked registered-source txns, unlinked reversals, legacy unregistered labels (all-time) and post-cutover inherited legacy reversal pass-throughs. Backfill planning input. |
| **R-02** Registry usage report | report-only | Active/inactive counts by domain, inactive codes, transactions/links referencing inactive codes, active codes currently unreferenced (boundary/event labels). |
| **R-03** Pre-cutover link anomalies report | report-only | Pre-cutover links with unknown families/endpoints or orphan references (legacy compatibility window; never gated). |

**Scope / cutover / exceptions.** `--legacy-before` defaults to **`2026-12-27T00:00:00+00:00`**, the date the 0042
registry/ledger provenance slice was accepted. Rows/links created before it are legacy (readable, unbackfilled;
report-only). Rows created at/after it are gated. Fresh rebuilds contain only post-cutover rows, so every row is
gated. A reversal of a legacy row whose source type is unregistered/retired passes through on the header and writes
only `LEDGER_REVERSAL` (§3.4); P-03 excludes reversals, P-01 exempts inactive-code reversals and unregistered types, and R-01 reports
these pass-throughs. Deployments whose 0042 was applied at another instant pass their own `--legacy-before`.
`--tenant` scopes row/link checks to one tenant (P-00 stays global). P-05/P-06/P-07 gate **all** post-cutover links,
including links written by the public `/api/v1/document-links` API: the API remains open during the compatibility
window, but the gate flags post-cutover unclassified/free-text link families or endpoints (fresh rebuilds must stay
clean). This is a deliberate, documented gate scope, not a DB constraint.

**Evidence run on fresh head 0042 (`inv_p4_prov_b`, empty operational tables):** exit 0; **8/8 gates PASS**, 3/3
report-only ran, 11/11 selected; P-00 `codes_present=35`, `missing=0`, `unexpected=0`. Real-writer + corruption
test in §10.8 proves non-vacuous metrics (real WIP postings, real `TYPE_MIGRATION` link) and each negative failure.

### 10.6 Backfill / repair policy and legacy `source_doc_type` deprecation window

**Backfill/repair policy (defined; deliberately not auto-executed):**

* No migration and no gate run writes/repairs provenance. `tools/provenance_checks.py` is read-only; it reports
  pre-cutover gaps via R-01/R-03 and never fabricates registry rows or edges.
* Accepted Phase 3 W2 (fresh-rebuild path): a fresh SCM rebuild has no pre-0042 legacy rows, so no backfill is
  required for the supported path.
* For a dirty/legacy database (if an owner explicitly requires repair), the repair is an **owner-approved,
  idempotent, offline script/command run outside migrations and outside the gate**, in one transaction:
  1. take a verified backup and capture R-01/R-03 baseline;
  2. for each pre-cutover transaction with a registered **active** `source_doc_type` and non-null `source_doc_id`
     lacking `LEDGER_SOURCE`, create the edge with the same `create_document_link`/`record_ledger_provenance`
     semantics (edge `qty`/`amount_base` = abs header totals; natural-key `ON CONFLICT DO NOTHING` so reruns are
     idempotent; target transaction/header verified first);
  3. for each pre-cutover reversal lacking `LEDGER_REVERSAL`, create original→reversal with abs reversal totals;
  4. do **not** backfill unregistered/free-text labels or fabricate registry codes: those remain readable legacy
     labels (R-01) and are either left as-is (compatibility record) or migrated by an explicit owner mapping
     decision; do not rewrite `source_doc_type` history silently;
  5. do not delete/update existing links (`platform.document_link` is append-only, DM-PLAT-02); orphan/unknown
     pre-cutover links stay reported by R-03, post-cutover anomalies must be fixed by the owning writer/tenant
     correction, not by rewriting link rows;
  6. re-run R-01/R-03 and then the full gate; expected result is a clean P-00..P-07 and a documented reduced
     legacy report.
  No repair script is added in P4-3b; this policy is the precondition for any later repair ticket.

**Legacy deprecation window:** `inventory_transaction.source_doc_type`/`source_doc_id`, `inventory_transaction`
filters/DTO fields, and legacy boundary link shapes remain in place; **nothing is removed or renamed in P4-3b**.
The window stays open through Phase 4 and at least one full release/deprecation cycle after the last writer
migration. Removal candidate (not scheduled; requires an explicit signed decision and a later migration) only after:
(a) every app writer uses registered codes + the shared helper (or an explicitly registered family) and P-00..P-07
are green on a populated DB; (b) the backfill/repair policy above is executed or the fresh-rebuild path is formally
relied on; (c) API read/filter compatibility has been provided for one deprecation window; and (d) this document,
DATA-MODEL and release notes are updated. Until then the columns are the compatibility record and the authority for
pre-cutover/legacy rows. New postings must be registered/active; new non-reversal source labels must be registered
(P-03).

**Posted-transaction FK / validated-link enforcement decision (no migration 0043):** no FKs are added on
`platform.document_link.from_id`/`to_id` (polymorphic ends; public API links may target arbitrary entities; external
boundary source ids such as `ORDER_FULFILLMENT`/`ORDER_RETURN` have no repo table) or on the legacy
`posted_transaction_id` columns (D-09 Phase 3 deferral). Adding a CHECK on `link_type` would reject the public API's
open family and the legacy `QUALITY_HOLD:<status id>` format. Instead, provenance correctness is enforced by the app
writers/helper and audited read-only by P-00..P-07. A future normalized link-target table or per-family FK needs its
own design/migration; it is not safe in P4-3b. **No 0043 migration**: table/catalog/oracle/baseline/model counts are
unchanged (§10.7); registry codes remain **35**.

### 10.7 Measured counts (unchanged; no 0043)

| Metric | At 0042 / after P4-3b |
|---|---|
| oracle | **288 tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes / 48 costing + 3 default partitions** |
| baseline `--strict` | **86/86 core / 57/57 partitions / 43/43 migration-only / 257 metadata / 300 installed FKs / 35 probes ok** |
| model | 52 entities / 69 relationships / 86 core tables / 151 FK edges / 135 pairs; `validate_model` 52/52 (lead rebased runtime 988/1,266) |
| migrations / chain | 42 revisions; single linear head `0042_source_document_registry` |
| registry codes | 35 active seeded codes (P-00); no new codes/table |
| `phase3_checks.py` | 22/22 gates PASS on fresh head; unchanged |

### 10.8 Tests and evidence

All DB tests ran on the disposable PostgreSQL 16 container (`brave_lamarr`, port 32770; `inv_p4_prov_b` built fresh by
`alembic upgrade head`; per-test temp DBs for the gate test). No production DB, no commit/push, `inv-s0-gate`
untouched.

| Suite / command | Result |
|---|---|
| `pytest app/tests/unit/provenance app/tests/unit/document_links app/tests/unit/services_artifacts app/tests/integration/provenance app/tests/unit/tools/test_phase3_checks.py` | **71 passed** — 21 new tests: `test_provenance_checks_pure.py` (9: registry/selection, 35-code seed, cutover parsing, read-only SQL guard, orphan predicate mappings, DSN redaction, report/gate semantics, CLI list/invalid args), `test_document_links_extended.py` (7: known link families + endpoints, legacy `QUALITY_HOLD` acceptance, default negative-amount rejection, `allow_signed_amount` legacy edge, non-finite/negative-qty/self-link rejection, positive unchanged), `test_registry_api.py` (4: 35-code list + scope deny-by-default, domain filters + 422, detail/404/inactive retirement, global across tenants/no RLS), `test_provenance_gate.py` (1: real-writer positive + legacy report-only + cutover override + P-00..P-07 negative corruption fails). |
| `pytest app/tests/integration/quality app/tests/integration/counts app/tests/integration/procurement app/tests/integration/wms app/tests/integration/manufacturing app/tests/integration/consigned app/tests/integration/pricing app/tests/integration/item_master app/tests/integration/inventory_ledger/test_provenance_links.py` | **185 passed** — boundary/post/link paths: quality hold/release/image (helper + registry validation, legacy hold link intact, T-30 `LEDGER_SOURCE`), counts T-20/T-23 + approval links, procurement estimate/actual/reversal links incl. signed `-25`, WMS all six source types (`WMS_INVENTORY_CREATE`/`WMS_PUTAWAY_TASK`/`WMS_PICK_TASK`/`WMS_SHIPMENT`/`WMS_REPLENISHMENT_TASK`/`WMS_STATUS_CHANGE_TASK`), manufacturing WIP real ledger + new real-ledger assembly build/unbuild/reversal (`ASSEMBLY_BUILD`/`ASSEMBLY_UNBUILD` `LEDGER_SOURCE`, `LEDGER_REVERSAL`), consigned receipt/consume/adjust/return `LEDGER_SOURCE`, pricing coupon `APPLIED_TO` + `PRICE_UPDATE` `APPLIED_TO`/`SUPERSEDED_BY`, item-master `TYPE_MIGRATION` endpoints + replay idempotency, existing ledger `test_provenance_links.py` unchanged. |
| `pytest app/tests/invariants` | **136 passed, 1 skipped** — quality hold/release/image invariant plus existing invariants green. |
| `pytest app/tests/migrations` | **98 passed** — head/oracle/catalog and 0041/0042 fresh/dirty/downgrade tests unchanged. |
| `pytest app/tests/contracts` | **159 passed** with p4-residual's regenerated contract/runtime artifacts (registry endpoints + scope alignment). |
| `python3 tools/provenance_checks.py --dsn … --json` (fresh head, empty data) | exit 0; **11/11 selected, 8/8 gates PASS**, 0 violations, P-00 35/35; `--kind report-only` → R-01..R-03; invalid `--legacy-before`/check id → exit 2. |
| `python3 tools/phase2_oracle.py --dsn … --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH**: 288 / 865 / 828 / 561 / 1,260 / 48 / 3. |
| `python3 tools/inventory_baseline.py --dsn … --no-row-counts --strict --output …` | exit 0 — 86/86 core, 57/57 partitions, 43/43 migration-only, 300/300 installed, 35/35 probes ok. |
| `python3 -m app.migrations.chain_guard --manifest design/feature-sets.json --require-complete` | **OK** — 42 revisions, single linear head `0042_source_document_registry`. |
| `python3 tools/phase3_checks.py --dsn … --json` (fresh head) | exit 0; **22/22 gates PASS**, 0 failures. |
| `python3 -m ruff check` on changed/new app/tool/test files; `python3 -m mypy` on 9 changed app modules | clean (`All checks passed`; `Success: no issues found in 9 source files`). |

`test_provenance_gate.py` detail: fresh temp DB migrated to head, real WIP flow (`_live`) plus real
`TYPE_MIGRATION` link on existing item rows → 11/11 PASS with `P-01 scope_transactions >= 1`,
`P-04 ledger_edges_checked >= 1`, `P-05/P-07 links_checked >= 2`, `WIP_TRANSACTION` referenced in R-02. Pre-cutover
rows/links (registered source without edge, unlinked reversal, unregistered legacy label, unknown/orphan legacy link)
→ gates still PASS, R-01/R-03 non-zero. Post-cutover corruptions (missing source edge, unlinked reversal,
free-text source, mismatched ledger edge, unknown link family `FREE_TEXT_LINK`, unknown endpoint
`MYSTERY_ENTITY`, orphan `ITEM`→`ITEM` link, retired `SALES_ORDER` registry row) → exit 1 with **exactly
`gate_failures == [P-00..P-07]`**, each with its own sample/reason; `--legacy-before 2099-01-01T00:00:00Z --exclude P-00`
passes, proving cutover scope.

### 10.9 Files changed

| File | Change |
|---|---|
| `app/core/document_links.py` | Known link-family/entity-type constants + `is_known_document_link_type`; `create_document_link(..., allow_signed_amount=False)` narrow legacy option; docs. |
| `app/modules/quality/repository.py` | `link_document`: registry validation for `from_type`; helper for `QUALITY_RELEASE`/`QUALITY_IMAGE`; legacy `QUALITY_HOLD:*` raw insert retained. |
| `app/modules/counts/repository.py`, `app/modules/counts/approvals.py` | Count/approval links via helper + `INVENTORY_COUNT` registry validation. |
| `app/modules/procurement/service.py` | `_link_document` / `_link_reversal_document` via helper + registry validation; signed estimate-reversal amount preserved. |
| `app/modules/pricing/repository.py` | Coupon redemption + `_link` via helper (entity types validated, idempotent). |
| `app/modules/item_master/service.py` | `TYPE_MIGRATION` via helper. |
| `app/modules/manufacturing/service.py` | Incidental real-ledger fix: assembly build/unbuild movement labels → allowed `ASSEMBLY_BUILD` / `ASSEMBLY_UNBUILD` (no schema change). |
| `app/api/routers/platform/artifacts.py` | Registry read API: list + detail (`platform.reference.read`), serializers, ROUTE_SCOPES. |
| `app/tests/unit/services_artifacts/test_serialization_and_router_contract.py` | Router scope-set assertion includes `platform.reference.read`. |
| `app/tests/unit/provenance/test_provenance_checks_pure.py`, `test_document_links_extended.py` | New pure tests (9 + 7). |
| `app/tests/integration/provenance/_helpers.py`, `test_registry_api.py`, `test_provenance_gate.py` | New disposable-PG helpers + API/gate tests (4 + 1). |
| `app/tests/integration/wms/conftest.py`, `test_wms_inbound.py`, `test_wms_inventory_tasks.py`, `test_wms_outbound.py`, `test_wms_setup.py` | `assert_ledger_source_edge` helper + assertions for all six WMS source types; new manual-shipment `WMS_SHIPMENT` test. |
| `app/tests/integration/manufacturing/test_assembly_posting_provenance.py` | New real-ledger assembly build/unbuild/reversal provenance test. |
| `app/tests/integration/consigned/test_consigned_flow.py` | `CONSIGNMENT_TRANSFER` `LEDGER_SOURCE` assertions. |
| `app/tests/integration/procurement/test_landed_cost_bridge.py`, `test_landed_cost_bill_reversal.py` | Landed-cost/reversal link assertions + signed estimate-reversal edge. |
| `app/tests/integration/pricing/test_pricing_api.py` | Coupon link fields; new price-update `APPLIED_TO`/`SUPERSEDED_BY` test. |
| `app/tests/integration/item_master/test_fs01_guards.py` | `TYPE_MIGRATION` endpoint/target/one-link replay assertions. |
| `app/tests/invariants/test_quality_hold_status.py` | `QUALITY_RELEASE`/`LEDGER_SOURCE` assertions; new `QUALITY_IMAGE` helper/idempotency test. |
| `tools/provenance_checks.py` | **New** read-only P-00..P-07 / R-01..R-03 gate tool. |
| `inventory-data-model/phase4/provenance.md` | This P4-3b section. |

**Not touched by this task:** `app/contracts/**`, `contracts/**`, `deployment/runtime.openapi.json`, contract
generation/feature-set manifests (p4-residual/lead); `inventory-data-model/validate_model.py`, README,
PHASE4-STATUS/PLAN, DATA-MODEL/architecture docs (lead); `tools/phase3_checks.py`; migrations
(`app/migrations/versions/**`); `inventory-data-model/verification/**`; no production DB, no commit/push, no
container cleanup, `inv-s0-gate` untouched.

### 10.10 Residual after P4-3b

1. **No posted-transaction FK/validated-link DB enforcement** (decided, §10.6): provenance is enforced by app
   writers/helper and the read-only gate; polymorphic/external link ends stay unfettered. Future normalized
   link-target table/per-family FKs need separate design.
2. **Legacy quality hold link format retained:** `QUALITY_HOLD:<status id>` link_type (lower-case/colon, not a
   public `LINK_TYPE_PATTERN` value) and target `inventory.transaction` remain for existing rows/read paths; not
   helper-routed. Its natural key does not include the position, so multiple hold positions sharing the same status
   id in one posting could collide (existing behaviour, unchanged); a future cleanup may normalize it to a registered
   family with a position dimension.
3. **Legacy columns/rows retained (open-ended window):** `source_doc_type`/`source_doc_id` and pre-cutover rows/links
   are not removed/rewritten; no backfill/repair script implemented (policy only, §10.6). Legacy/unregistered labels
   remain R-01/R-03 report-only; changing them requires an owner mapping/reclassification decision.
4. **Gate scope is cutover-based:** default cutover `2026-12-27T00:00:00Z`; deployments with a different 0042 apply
   time overrides `--legacy-before`. Post-cutover public-API custom/free-text links fail P-05/P-06/P-07 until a
   registered family/entity type is added; no admin API for family/registry extension or tenant-specific codes
   (unchanged).
5. **Event/boundary source labels (`PURCHASE_ORDER`, `STANDALONE`, `SALES_ORDER`)** remain registry vocabulary
   without ledger/link edges (not postings in repo); no provenance edge is expected. `ORDER_FULFILLMENT`/
   `ORDER_RETURN` external order ids have no repo source table, so P-07 does not existence-check `LEDGER_SOURCE`
   source docs (header match is P-04).
6. **Signal wiring:** `tools/provenance_checks.py` is standalone and not wired into `phase3_checks.py` or CI/release
   gates by this task; lead may wire it. `phase3_checks.py` remains 22 gates.
7. **Contract counts / model validator:** runtime/aggregate are 988/1,266 with x-skeleton 0 and contract tests pass;
   lead rebased `validate_model.py` to 988 paths and README/status counts after all Phase 4 agents finished (52/52).
8. **Manufacturing label fix** is documented as incidental: `ASSEMBLY_CONSUMPTION`/`ASSEMBLY_UNBUILD_RETURN` were
   invalid ledger movement labels; the real-ledger assembly path had been untested (recording-port tests only). It
   now posts and is covered by `test_assembly_posting_provenance.py`; no schema change.
9. **P4-4 / P4-5** remain planned and were not touched; complete Phase 4 exit also needs independent review of
   P4-3b.

> **Status update (task-56, 2026-12-28):** §10.10 items **3** (no backfill/repair script) and **6** (gate/smoke not
> wired into CI) are closed by §11 (`tools/provenance_backfill.py`, `.github/workflows/ci.yml`,
> `.github/workflows/deploy-vps.yml`). The legacy-column deprecation window/removal criteria are now a dated
> proposal (§11.3), and the legacy `QUALITY_HOLD:<status>` retain decision, per-tenant registry deferral,
> posted-link FK gate-only decision and cutover default are recorded in §11.4. Legacy columns and the
> `QUALITY_HOLD:<status>` format remain **retained**; no migration/column removal was performed. Other §10.10
> items remain as recorded unless §11 states a decision (FK/validated-link enforcement stays gate-only).

---

## 11. P4-3b residual completion — offline backfill/repair, dated deprecation proposal, CI wiring, decisions

**Owner:** `p4-prov-backfill` (task-56) · **Date:** 2026-12-28 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–4 tree; this task added **no migration**, no app-code change
and no contract/design/model change. At the start of the task the chain head was `0042_source_document_registry`
(42 revisions); during the task, the concurrent `p4-partition` P4-4a work added untracked
`0043_partition_defaults` (43 revisions), which was present for the final disposable-Postgres evidence runs.
Catalog/oracle/baseline/model counts for 0043 are owned by `p4-partition`/lead and are **not** claimed here.
**Authority:** [`phase4/PHASE4-PLAN.md`](PHASE4-PLAN.md) P4-3 (no break without a deprecation window);
[`phase3/DECISIONS.md`](../phase3/DECISIONS.md) D-09; `GAP-REMEDIATION-PLAN.md` M-04 / D-09 / I-03;
§10.6 (accepted backfill/repair policy); `design/DATA-MODEL.md` DM-PLAT-02 (append-only `document_link`);
NetSuite reference set (https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html),
Inventory Transfer Orders (https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html)
— reference data only: transfer orders are linked to related item fulfillments/receipts and source transactions
are the audit trail; no NetSuite parity is claimed.
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL only (`inv-p4-prov2-pg`,
`postgres:16-alpine`, `127.0.0.1:55487`, own DB `inventory_test` + per-test temp DBs); `inv-s0-gate` untouched;
no migration or legacy-column removal; no edits to `app/contracts/**`, `design/**`, `inventory-data-model/verification/**`,
or the concurrent `p4-partition` files (`tools/ensure_partitions.py`, `tools/phase3_checks.py`,
`tools/phase2_oracle.py`, `tools/inventory_baseline.py`, `tools/refresh_fk_appendix.py`, `app/core/jobs`);
`tools/provenance_checks.py` and `tools/sdk_smoke.py` were **not modified**.

### 11.1 What closed and decisions at a glance

| # | P4-3b residual (§10.10) | Outcome |
|---|---|---|
| 1 | No offline backfill/repair script | **`tools/provenance_backfill.py`** added: read-only dry-run by default, explicit `--apply`, single transaction, idempotent, deterministic header rules only, no auto-match/ambiguity resolution, legacy `QUALITY_HOLD:<status>` recognised and retained, fresh-rebuild no-op, JSON + human summary (§11.2). |
| 2 | Legacy-column deprecation window "open-ended" | **Dated removal proposal** (Windows 0/1/2, owners/sign-off matrix, preconditions, earliest removal `2027-07-01`) recorded in §11.3 — **PROPOSED, requires sign-off; not executed**. Columns remain. |
| 3 | `tools/provenance_checks.py` not wired into CI | **Wired** in `ci.yml` (new `provenance-gates` job: fresh Postgres 16, install, migrate, backfill dry-run, P-00..P-07 gate, offline SDK smoke) and `deploy-vps.yml` `verify` job (before `pytest`) — §11.5. |
| 4 | `tools/sdk_smoke.py` not wired into CI | **Wired** as an offline step in the same two jobs; `--require-ts` intentionally omitted because `web/node_modules` is untracked, so TypeScript reports `skipped_unavailable` and validation + Python subset still gate (§11.5). |
| 5 | Legacy `QUALITY_HOLD:<status>` decision | **RETAIN** legacy family/target through the compatibility window; no rewrite; deterministic quality-hold backfill is the T-30 header rule; link-only/conflicting rows are reported, never auto-linked (§11.4.1). |
| 6 | Per-tenant registry extension | **DEFER**: global 35-code registry only; re-open trigger and required design captured (§11.4.2). |
| 7 | Posted-link FK / DB validated-link enforcement | **KEEP app-writer + read-only gate-only** (no FK/CHECK/trigger, no migration); rationale/citations and re-open trigger recorded (§11.4.3). |
| 8 | Cutover default `2026-12-27` behavior | **Confirmed and locked**: both tools default to `2026-12-27T00:00:00+00:00`; pre-cutover only for backfill; post-cutover gate/writer-owned; override `--legacy-before` documented/tested (§11.4.4). |
| 9 | Tests/evidence/residual docs | New unit/CI/integration tests (20 + 11 + 3) and evidence in §11.6; §11.9 residual; `residuals.md` updated. Status/register rebase remains lead-owned. |

**Decisions still requiring owner sign-off:** the dated deprecation/removal proposal (§11.3), the `QUALITY_HOLD`
retain decision as a formal product/quality sign-off, and the deferred per-tenant/FK positions if any owner wants
to re-open them. Nothing in this task removes, rewrites or auto-repairs production data.

### 11.2 `tools/provenance_backfill.py` — offline backfill/repair

**Authority/policy:** implements §10.6 steps 2–6 as an owner-approved, offline, idempotent script run **outside
migrations and outside the read-only gate**, in one transaction. It **never** modifies/deletes an existing row and
**never** runs `--apply` from CI.

**Deterministic actions only (pre-cutover rows, `created_at < --legacy-before`):**

1. **`LEDGER_SOURCE`** — `inventory_ledger.inventory_transaction` with a **registered, active**
   `source_doc_type` and non-null `source_doc_id` and no matching edge: append
   `(source_doc_type, source_doc_id) -> (INVENTORY_TRANSACTION, transaction_id)` with
   `qty = abs(total_qty_base)` and `amount_base = abs(total_value_base)`. Payload is validated with the public-API
   `normalize_document_link_payload` and inserted with the same natural-key
   `ON CONFLICT (tenant_id, link_type, from_type, from_id, to_type, to_id) DO NOTHING` as
   `app.core.document_links.create_document_link` (same semantics as `record_ledger_provenance`).
2. **`LEDGER_REVERSAL`** — pre-cutover transaction with `reversal_of_transaction_id`, original transaction exists
   in the same tenant, no matching edge: append `(INVENTORY_TRANSACTION, original_id) ->
   (INVENTORY_TRANSACTION, reversal_id)` with the reversal's abs header totals.
3. **Legacy `QUALITY_HOLD:<status>` handling** — legacy hold links are **recognised and retained verbatim**
   (never rewritten/deleted/duplicated). A quality T-30 transaction that carries the standard writer header
   (`source_doc_type = quality.inspection`, `source_doc_id = inspection id`) is backfilled by rule 1; any
   pre-cutover `QUALITY_HOLD:*` links targeting it must agree with the header (`from_type = quality.inspection`,
   target type `inventory.transaction`/`INVENTORY_TRANSACTION`, same `from_id`) and are reported as
   `origin = quality_hold_header`. A hold link whose transaction has no source header is **not** auto-linked
   (an inferred edge would not match the header that P-04 checks); it is reported as
   `quality_hold_link_without_source_header` / `ambiguous_quality_hold_link` for owner reconciliation. A hold
   link that conflicts with the header is reported as `ambiguous_quality_hold_header_conflict`.

**Never done / reported instead (no auto-match, never invents links):**

* No registry row is fabricated, no `source_doc_type`/`source_doc_id` header value is rewritten, no boundary
  `posted_transaction_id`/serial/lot reference is touched, no existing `document_link` row is updated/deleted
  (append-only, DM-PLAT-02).
* `unregistered_source_doc_type` (free-text legacy labels), `untyped_source_doc_id` (id without type),
  `inactive_source_doc_type` (retired code), `reversal_original_missing`, `reversal_self_reference`.
* Ambiguity/conflict with existing ledger edges: `existing_edge_value_mismatch` (same natural key but qty/amount
  differs from abs header totals), `ambiguous_conflicting_source_edge` / `ambiguous_conflicting_reversal_edge`
  (existing edge targets the transaction from another source/original, or wrong `to_type`),
  `ambiguous_multiple_source_edges` / `ambiguous_multiple_reversal_edges`, `invalid_edge_payload`.
* Type-only labels (registered or unregistered) are informational (`type_only_label` /
  `type_only_unregistered_label`); they require no edge.
* Post-cutover rows (`created_at >= --legacy-before`) are **not eligible and not reported as skipped**: they are
  owned by the writers and the gate (§10.6 step 5). The default cutover is the accepted 0042 date
  `2026-12-27T00:00:00+00:00`; deployments with another 0042 apply instant pass their own `--legacy-before`.
* Inserted edges use the database default `created_at = now()` (the repair time), **not** the legacy
  transaction's timestamp; `created_by`/`updated_by` are NULL (no actor). Because a repaired edge is post-cutover,
  P-04 checks its header/value integrity immediately; the repaired row remains pre-cutover for P-01/P-02/R-01.

**Modes / safety:**

* **Dry-run is the default** (and explicit `--dry-run`; mutually exclusive with `--apply`): connects with
  `default_transaction_read_only=on`, runs one `REPEATABLE READ READ ONLY` transaction, checks every statement
  with `assert_read_only_sql` (single `SELECT`/`WITH`, no DML/DDL), refuses to run unless
  `transaction_read_only` is observed `on`, writes nothing, and reports `read_only.enforced=true`,
  `writes_issued=false`.
* **`--apply`** is explicit: one transaction, advisory-locked (`pg_advisory_xact_lock` fixed key
  `20261227`), executes **only** the single parameterised `INSERT INTO platform.document_link ... ON CONFLICT ...
  DO NOTHING RETURNING id` guarded by `assert_backfill_insert_sql`; any error rolls the whole repair back;
  inserted + `already_present` must equal the planned candidates. Re-running is idempotent (existing edges are
  counted under `already_linked`; candidates become 0).
* **Fresh rebuild is a no-op:** there are no pre-cutover rows, so dry-run and apply both report all-zero
  candidates/skips and insert nothing (verified on a fresh head DB; §11.6).
* **Selected rows only:** `--tenant <uuid>` scopes the plan/apply; `--legacy-before` sets the cutover;
  `--sample-limit` bounds report samples.

**CLI / report:** `--dsn` (or `DATABASE_URL`/`ALEMBIC_DATABASE_URL`/`TEST_DATABASE_URL`; `+asyncpg` accepted),
`--apply` / `--dry-run`, `--json`, `--output PATH` (atomic write), `--legacy-before` (default
`2026-12-27T00:00:00+00:00`), `--tenant`, `--label`, `--sample-limit` (default 20, 0..100),
`--statement-timeout-ms` (60000), `--connect-timeout` (15). Report schema
**`inventory-provenance-backfill/1`** (`mode`, `read_only`, `filters`, `registry`, `legacy_quality_hold`,
`summary`, `actions`, `skipped`, `already_linked_samples`, `ok`); every candidate/skip is json-safe
(Decimal/UUID/datetime serialised) with reason codes and details. Exit codes: **0** completed (dry-run or apply;
skipped/ambiguous rows are reported, not failures); **1** apply failed/rolled back or post-apply verification
failed; **2** usage/connection/query/read-only-guarantee/output error.

**CI:** only the **read-only dry-run** is wired (§11.5); **`--apply` is never run by CI**. The tool is not invoked
by migrations, `phase3_checks.py` or the gate.

### 11.3 Legacy-column deprecation window / removal criteria — decision proposal (dated, pending sign-off)

**Status:** **PROPOSED** (2026-12-28, `p4-prov-backfill`, task-56) — requires the sign-off below; **not executed**.
No column, API filter/DTO field or legacy link format is removed/renamed/rewritten in task-56. This proposal
supersedes the open-ended wording in §4/§10.6 with dated windows while keeping the same guardrails.

**Scope:** (a) legacy `inventory_transaction.source_doc_type` / `source_doc_id` columns and their
`GET /api/v1/inventory-transactions?source_doc_type=&source_doc_id=` filters / DTO fields; (b) the legacy
`QUALITY_HOLD:<status id>` link family and its `inventory.transaction` target (retain/normalize, never rewrite
history — append-only DM-PLAT-02). Boundary `posted_transaction_id` columns, `serial_ids[]` and lot references are
outside this proposal (their own D-09/M-04 work).

**Dated windows (UTC; calendar proposal):**

| Window | Dates (UTC) | Rules |
|---|---|---|
| **W0 — Compatibility + repair** | **2026-12-28 → 2027-03-31** | Legacy columns remain the compatibility record; new postings store exact validated values **and** typed edges; API filters/DTOs unchanged; dirty-DB owners may run the approved offline backfill (`provenance_backfill.py --apply`) with backup + R-01/R-03 baseline; fresh-rebuild path remains the supported release path; P-00..P-07 green; R-01/R-03 report-only. **No removal.** |
| **W1 — Deprecation notice / dual-read** | **2027-04-01 → 2027-06-30** (at least one full release/deprecation cycle, ≥ 90 days) | Deprecation notice for legacy columns/filters/DTO fields in release notes/API docs; reads/writes and API compatibility remain; legacy labels still readable; no removal. If the removal preconditions are not met by 2027-06-30, the window rolls forward one quarter (next review **2027-09-30**) without removal. |
| **W2 — Earliest removal candidate** | **earliest 2027-07-01** (not before) | A separate, signed, later migration/change may remove the legacy columns and retire the API filter/DTO fields **only if every precondition below is met**; otherwise retained and re-evaluated quarterly (2027-09-30, 2027-12-31, …). |
| **`QUALITY_HOLD:<status>` retention** | retained at least through **2027-06-30**; normalization/retirement **earliest 2027-07-01** | Only under the same sign-off plus the quality-specific preconditions below. Existing legacy hold links stay readable and are never rewritten; no new hold link format is introduced by task-56. |

**Owners / sign-off matrix (proposal):**

| Role | Owner | Signs off |
|---|---|---|
| Accountable decision owner | Phase 4 lead / data architecture (D-09 owner) | Dated removal/normalization decision recorded in provenance.md + RESIDUAL-REGISTER; confirms all preconditions; authorises any later migration. |
| Ledger/inventory backend owner | inventory-ledger module owner | All writers/consumers migrated off legacy provenance columns; helper validation + P-00..P-07 green; tests updated. |
| API/product owner | API/contract owner | Deprecation notice; API filter/DTO retirement under the repo's API deprecation policy; consumer/contract impact accepted. |
| Quality module owner | quality module owner | `QUALITY_HOLD` retain vs normalize decision; if normalizing: position-dimension family design, dual-read/write window, invariants/tests. |
| QA / verification owner | independent reviewer/QA | Fresh + dirty upgrade/downgrade migration tests, gate green, backfill evidence reproduced, no test weakening. |
| Release / ops owner | release owner | Migration rehearsal on disposable Postgres (fresh + upgraded dirty), backup/rollback, release notes; no production execution before approval. |
| Data/tenant owner(s) (if any retained dirty DB) | tenant/data owner | Legacy rows/backfill exceptions confirmed; R-01/R-03 residual list accepted. |

**Removal preconditions — ALL must hold (proposal):**

1. **Writer/consumer migration:** exhaustive app-code scan shows no writer or read path depends on legacy
   `source_doc_type`/`source_doc_id` for provenance; new postings use registered active codes and write
   `LEDGER_SOURCE`/`LEDGER_REVERSAL`; boundary/`posted_transaction_id`/serial/lot decisions are migrated or
   explicitly documented as out of scope; API filter/DTO deprecation is planned under policy.
2. **Data repaired or fresh-rebuild relied on:** for every retained dirty DB the approved
   `provenance_backfill.py --apply` procedure was executed (backup + R-01/R-03 baseline + post-repair gate), or
   the fresh-rebuild path is formally chosen; R-01 `legacy_unlinked_registered_source_txns` and
   `legacy_unlinked_reversal_txns` are **0** (or an explicit owner-signed exception list, e.g. ambiguous
   conflicting edges); R-01 unregistered legacy labels are mapped by an explicit owner decision or accepted as
   archive-only; R-03 anomalies reviewed/accepted; **P-00..P-07 green on fresh and repaired DB**.
3. **Dated window elapsed:** deprecation notice has been in release notes/API docs for at least one full
   release/deprecation cycle and the calendar date is **≥ 2027-07-01** (no break without a deprecation window,
   PHASE4-PLAN guardrail).
4. **Separate migration design + reversibility:** a later migration/change (not created by task-56; not 0043)
   removes only the agreed columns/API fields, with fresh + dirty upgrade tests, documented downgrade/re-upgrade
   behaviour, backup/rollback rehearsal on disposable Postgres, no silent data loss, and data preserved in
   `platform.document_link`/the registry or archived per plan.
5. **Docs/contracts/register:** provenance.md (dated signed decision), `DATA-MODEL.md`, `ENTITY-CATALOGUE.md`,
   feature-sets/contracts/release notes as applicable and RESIDUAL-REGISTER are updated; the accountable owner
   records the signed decision; no production execution without explicit authorization.
6. **`QUALITY_HOLD:<status>` additional preconditions (if normalizing/retiring):** normalized family with a
   position dimension designed; dual-read/write window completed; legacy rows remain readable (append-only, no
   rewrite) or an append-only relink plan approved; quality invariants/read paths/tests updated; quality owner
   sign-off. If not met, the legacy family is retained.

Until every applicable precondition is met, legacy `source_doc_type`/`source_doc_id`, their API filters/DTOs and
`QUALITY_HOLD:<status>` remain the compatibility record.

### 11.4 Decisions (recorded; no schema/API change)

#### 11.4.1 Legacy `QUALITY_HOLD:<status id>` format — RETAIN (compatibility)

**Decision:** retain the legacy `QUALITY_HOLD:<status id>` link family and its legacy target type
`inventory.transaction` through the compatibility window (at least through 2027-06-30 per §11.3); do not migrate,
rename, normalize or rewrite existing hold links in task-56; new quality hold postings continue to write the
legacy format. `QUALITY_RELEASE` / `QUALITY_IMAGE` remain helper-routed (`create_document_link`); the hold branch
in `app/modules/quality/repository.py::link_document` keeps its direct insert after registry validation of
`from_type = quality.inspection`.

**Compatibility/evidence:** `is_known_document_link_type` recognises the family (`prefix + non-empty suffix`), so
P-05 accepts it; P-06 accepts `quality.inspection` and legacy `inventory.transaction`; P-07 checks the target
transaction exists (pre-cutover legacy hold links whose inspection rows are absent remain R-03 report-only);
quality read paths use `startswith("QUALITY_HOLD")`. The format is **not** a public
`LINK_TYPE_PATTERN` value (lower-case/colon), so it cannot be created through `/api/v1/document-links`; no public
API widening. `provenance_backfill.py` counts/retains these links verbatim and, for the deterministic quality
case, backfills `LEDGER_SOURCE` from the T-30 header (`quality.inspection` + inspection id); link-only or
conflicting rows are reported, not auto-linked (§11.2).

**Known limitation (pre-existing, unchanged):** the natural key omits the hold position, so multiple positions
sharing the same status id in one hold posting can collide (one link row); the ledger postings and their
`LEDGER_SOURCE` edges still record the transaction. Normalizing to a registered family with a position dimension
remains a future cleanup, earliest 2027-07-01 under §11.3 and only with dual-read/write + quality sign-off; no DB
CHECK is added because that would reject legacy rows.

#### 11.4.2 Per-tenant registry extension — DEFER

**Decision:** **defer** per-tenant source-document codes; keep the single **global** 35-code system registry
(`platform.source_document_type`, no `tenant_id`/RLS/FK, system-seeded, `platform_app` SELECT only). The read API
`GET /api/v1/source-document-types` (+ `/{code}`) remains global (`platform.reference.read`); `is_active=false`
retires a code globally; there is no admin write API. Exhaustive app-code scanning shows all writers use the 35
codes; `IMPORT`/`STANDARD` remain non-codes (§2.2).

**Rationale:** per-tenant codes would require schema/RLS changes (`tenant_id`, composite uniqueness or overlay
table), system-vs-tenant precedence, a tenant-aware registry API/contract, an admin write path + new permission
(read-only today), seed/lifecycle handling, backfill/migration, and P-00/P-06/P-07 changes. A tenant extension
also risks re-introducing free-text vocabulary under another name, while the fresh-rebuild path needs no tenant
extensions. No current producer requires a code outside the 35.

**Re-open trigger / required design (if a producer needs a new source):** first try mapping to a registered global
code (an added global code requires updating the 0042 seed / P-00 expected set + registry docs); only if that is
impossible and product/data owners approve a tenant extension, a design must cover: `tenant_id` + RLS + composite
uniqueness `(tenant_id, code)` or a tenant overlay table, resolution precedence (tenant overrides vs additive),
code format/domain validation, admin lifecycle + scope/contract, seed/backfill, audit, and P-00/P-06/P-07 updates
with fresh/dirty tests. Not built in P4-3b/task-56.

#### 11.4.3 Posted-link FK / DB validated-link enforcement — KEEP app-writer + read-only gate-only

**Decision:** keep provenance correctness enforced by the **application writers/helper** (registry validation in
`LedgerService.post`/`require_source_document_type`, public-API-equivalent payload validation in
`create_document_link`, transactional edge insert) plus the **read-only completeness gate** (P-00..P-07,
report-only R-01..R-03). Do **not** add FKs, CHECKs or validating triggers on `platform.document_link` ends or on
legacy `posted_transaction_id` columns; do **not** add a migration for this (no 0043/0044 from task-56).

**Rationale / citations:**

* **D-09/Phase 3 deferral + M-04 sequencing:** the 26 boundary `posted_transaction_id` columns are not FKs and
  `serial_ids[]`/lot references need separate work; M-04 sequences "adopt registry + DocumentLink; backfill links;
  validate; **only then** add FKs/unique links". Validation is now delivered by the 0042 registry + helper +
  P-00..P-07; the FK step is deliberately deferred rather than bundled into P4-3b.
* **Polymorphic ends + external sources:** `platform.document_link` (`from_type`, `from_id`, `to_type`, `to_id`)
  is polymorphic; a single FK cannot reference multiple tables. Several legitimate `LEDGER_SOURCE` sources are
  external order-boundary documents with no repo table (`ORDER_FULFILLMENT`, `ORDER_RETURN`, `SALES_ORDER`,
  `PURCHASE_ORDER`, `STANDALONE`), so P-07 deliberately excludes `LEDGER_SOURCE` sources from existence checks
  (header match is P-04). A normalized link-target table or per-family FK/trigger needs its own design,
  data cleanup, migration and gate update.
* **Compatibility window:** the public `/api/v1/document-links` API remains open family/entity types and can
  write custom links during the window; a CHECK on `link_type` would reject legacy `QUALITY_HOLD:<status id>` and
  public custom links, and a CHECK on endpoints would reject legacy `inventory.transaction`. `platform.document_link`
  is append-only (DM-PLAT-02), so correcting historical anomalies is not a simple UPDATE.
* **Evidence:** independent review 17 accepted the app-writer + P-00..P-07 model with no blocker; real-writer
  tests plus each negative corruption (P-00..P-07) prove non-vacuous enforcement; the repair tool restores
  deterministic historical edges; ambiguous rows remain reported for owner action rather than masked.
* **Migration sequencing:** 0042/0043 are already used by P4-3/provenance and P4-4a; any FK/normalized-target
  migration is a separate, reversible, tested change after the deprecation window.

**Re-open trigger:** recurring post-cutover orphan/vocabulary failures, a release requirement for DB-enforced
integrity, or a normalized link-target design. Then design the target table/per-family FK/trigger + repair +
fresh/dirty migration tests + gate changes; until then P-00..P-07 is the audit authority.

#### 11.4.4 Cutover default `2026-12-27` behavior — confirmed

`--legacy-before` defaults to **`2026-12-27T00:00:00+00:00`** in both `tools/provenance_checks.py` and
`tools/provenance_backfill.py` (the accepted 0042 provenance date). Semantics:

* rows/links created **before** it: legacy — readable, unbackfilled, R-01/R-03 report-only, P-01/P-02/P-03/P-04/
  P-05/P-06/P-07 do not gate them; the backfill tool may repair deterministic missing edges for pre-cutover
  transactions only;
* rows/links created **at/after** it: gated by P-00..P-07 and **never touched** by the backfill tool (owners fix
  writer defects; the tool does not mask post-cutover gaps);
* **fresh rebuild:** no pre-cutover rows exist, so every row/link is gated and the backfill run is a no-op;
* deployments whose 0042 was applied at another instant pass their own `--legacy-before` to both tools (covered by
  `test_backfill_ignores_post_cutover_rows_unless_cutover_override` and the existing gate test).

Changing the default cutover is **not** part of task-56: it would change which historical rows become gated and is
a decision that must be documented/reviewed separately. CI uses the default cutover on a fresh DB (no override);
the backfill CI step is dry-run only.

### 11.5 CI wiring (offline-safe; no network in the new steps)

`tools/provenance_checks.py`, `tools/provenance_backfill.py` (dry-run only) and `tools/sdk_smoke.py` are wired
into the repo's GitHub Actions workflows. **No commit/push/CI run was performed** (guardrail); the workflows were
validated offline (§11.6). Existing `plan-gates` and `test` jobs/behaviour are preserved; `tools/provenance_checks.py`
and `tools/sdk_smoke.py` CLIs/behaviour are **unchanged**.

| Workflow / job | Step (order) | Command / notes |
|---|---|---|
| `.github/workflows/ci.yml` → new **`provenance-gates`** job | checkout, setup-python 3.12, `Install` (`pip install -e ".[dev]"`), `Migrate fresh provenance database` (`python -m alembic upgrade head`) — Postgres service `postgres:16-alpine`, DB `inventory` | Environment mirrors the `test` job: `TEST_DB_PROFILE=url`, `TEST_DATABASE_URL` / `DATABASE_URL` = `postgresql+asyncpg://inventory:inventory@localhost:5432/inventory`. |
| | `Provenance backfill dry-run (fresh rebuild no-op; read-only)` | `python tools/provenance_backfill.py --dsn "$DATABASE_URL" --label ci-fresh --json --output "$RUNNER_TEMP/provenance-backfill.json"` — **no `--apply`**; proves tool runnable + fresh no-op. |
| | `Provenance completeness gates (P-00..P-07)` | `python tools/provenance_checks.py --dsn "$DATABASE_URL" --label ci-fresh --json --output "$RUNNER_TEMP/provenance-gates.json"` — default cutover, no override; exit 0 required (8 gates PASS). |
| | `Generated-SDK smoke (offline)` | `python tools/sdk_smoke.py --out-dir "$RUNNER_TEMP/sdk-smoke"` — offline; `--require-ts` intentionally omitted because `web/node_modules` is untracked in git, so TypeScript reports `skipped_unavailable` and validation + Python subset still gate (`ok=true`). |
| `.github/workflows/deploy-vps.yml` → `verify` job | after `Plan + contract gates`, before `Tests` | Same three commands with `--label release-verify` (backfill dry-run, P-00..P-07 gate, offline SDK smoke) on the already-migrated fresh Postgres service DB. |

The new steps run only local tools against the fresh migrated DB/Git artifacts; they contain no `curl`/`wget`/
`npm install`/`docker pull`/network fetch, no `--apply`, and no `--require-ts`. `pip install -e ".[dev]"` is the
existing job convention needed by `sdk_smoke.py`'s `mypy` subset check. The output files go to `$RUNNER_TEMP`
(not the repo). `tools/phase3_checks.py` remains unchanged (22 gates) and is not wired to provenance.

### 11.6 Tests and evidence

All DB tests ran on the disposable PostgreSQL 16 container **`inv-p4-prov2-pg`** (`postgres:16-alpine`,
`127.0.0.1:55487`, user/password `inventory`/`inventory`, DB `inventory_test`; per-test temp DBs created/dropped by
the test modules). `alembic upgrade head` was run fresh; at final evidence time head was
`0043_partition_defaults` (concurrent P4-4a migration; task-56 added none). No production DB; no commit/push;
`inv-s0-gate` untouched; container removed after evidence.

| Suite / command | Result |
|---|---|
| `pytest app/tests/unit/tools/test_phase4_provenance_backfill.py -o addopts='-q'` | **20 passed** — CLI defaults/conflicts + usage exit 2, cutover parsing, DSN redaction, read-only SQL guard, single-INSERT write guard, source classification (candidate/abs totals, already-linked, inactive/unregistered/untyped/type-only, mismatch/conflict/multiple-edge skips), quality-hold header + agreeing/conflicting/link-only cases, reversal classification (candidate, missing/self/mismatch/conflict/multiple), dry-run vs apply report semantics/truncation/human format/fresh no-op. |
| `pytest app/tests/unit/tools/test_phase4_provenance_ci.py -o addopts='-q'` | **11 passed** — all workflow YAML valid; existing `plan-gates`/`test`/`verify`/`build-push`/`deploy` preserved; `provenance-gates` job (Postgres 16, install, migrate order, dry-run backfill, gate, offline SDK smoke, no `--apply`/`--require-ts`/network/pipe masking); `deploy-vps` verify steps before `pytest`; all referenced `tools/*.py` exist; CLIs runnable offline (`--help`, gate `--list --json` = 8 gates + 3 report-only). |
| `pytest app/tests/unit/tools/test_phase4_provenance_backfill.py app/tests/unit/tools/test_phase4_provenance_ci.py app/tests/unit/tools/test_sdk_smoke.py app/tests/unit/provenance -o addopts='-q'` | **52 passed** — new tests plus existing SDK smoke (5) and `app/tests/unit/provenance` (16). |
| `pytest app/tests/integration/provenance app/tests/integration/inventory_ledger/test_provenance_links.py app/tests/integration/phase4/test_phase4_provenance_backfill.py -o addopts='-q'` | **17 passed** — 3 new real-PG backfill tests + 14 existing provenance/registry/gate/link tests, all green. |
| `python3 tools/provenance_backfill.py --dsn … --label fresh-0043` (fresh head) | exit 0 — dry-run, read-only enforced, `transactions_before_cutover=0`, candidates 0, skipped 0, legacy hold links 0, `writes_attempted=0`, `writes_committed=0` (fresh-rebuild no-op). |
| `python3 tools/provenance_checks.py --dsn … --label fresh-0043` (fresh head) | exit 0 — **11/11 selected, 8/8 gates PASS**, 0 violations, P-00 35 codes, report-only R-01..R-03 ran. |
| `python3 -m ruff check tools/provenance_backfill.py app/tests/unit/tools/test_phase4_provenance_backfill.py app/tests/unit/tools/test_phase4_provenance_ci.py app/tests/integration/phase4/test_phase4_provenance_backfill.py` | **All checks passed!** |

**Real-PG lifecycle evidence (`test_backfill_dry_run_apply_idempotent_ambiguous_quality_hold_and_gate_clean`):**
seeded 12 pre-cutover tenant-A transactions + 1 tenant-B candidate (2 pre-existing ledger edges, 3 legacy
`QUALITY_HOLD:<status>` links, one retired code `INVENTORY_DISTRIBUTION`):

* **Gate before:** P-00..P-07 all PASS; R-01 unlinked registered sources **6**, unlinked reversals **2**,
  unregistered labels **2**; R-02 inactive code 1 txn; R-03 pre-cutover links 5, orphan links 3 (report-only).
* **Dry-run (tenant A):** candidates **4** (3 `LEDGER_SOURCE` + 1 `LEDGER_REVERSAL`), skipped **8**
  (`unregistered_source_doc_type`, `untyped_source_doc_id`, `existing_edge_value_mismatch`,
  `ambiguous_conflicting_source_edge`, `ambiguous_quality_hold_header_conflict`, `inactive_source_doc_type`,
  `reversal_original_missing`, `quality_hold_link_without_source_header`), informational `type_only_label=1`;
  legacy hold metrics 3 links/3 targets, 1 consistent with header, 1 conflict, 1 link-only skipped; read-only
  enforced; **no rows changed**.
* **Apply (tenant A):** inserted **4** edges — `ITEM_RECEIPT` doc→s1 (qty 5/amount 20), `ITEM_RECEIPT` doc→r1
  (5/20), `s1→r1` `LEDGER_REVERSAL` (5/20), `quality.inspection` inspection→q1 (3/15); tenant B untouched; the 3
  legacy hold rows and the 2 pre-existing edges are byte-identical (append-only); ambiguous/skipped rows have no
  new edge.
* **Second apply (tenant A):** candidates **0**, inserted **0**, `already_linked=4`, skipped 8, writes 0; edge
  count unchanged (idempotent).
* **Tenant B / global:** global dry-run shows 1 candidate + `already_linked=4`; apply inserts 1 `ITEM_RECEIPT`
  edge (qty 2/amount 8); total new edges **5** (4 + 1).
* **Gate after:** **P-00..P-07 all PASS**; P-04/P-05/P-07 check 5 post-cutover backfilled edges, 0 violations;
  R-01 drops to unlinked registered sources **2** (ambiguous s5 + conflicting q3), unlinked reversals **1**
  (missing original), unregistered labels still **2** (never fabricated); R-03 pre-cutover links still 5 / orphan
  links 3 (legacy rows untouched).

**Fresh rebuild evidence (`test_backfill_fresh_rebuild_is_a_noop_and_gate_is_clean`):** fresh temp DB at head →
backfill dry-run all-zero + read-only enforced; `--apply` inserts 0 / commits 0 / `document_link` empty; gate
8/8 PASS with zero legacy findings.
**Cutover override evidence (`test_backfill_ignores_post_cutover_rows_unless_cutover_override`):** a post-cutover
row is ignored by default (`transactions_at_or_after_cutover=1`, candidates 0, apply inserts 0); with
`--legacy-before 2026-12-28T00:00:00Z` it becomes eligible and is backfilled (1 edge, qty 4/amount 16).

**Environment caveat:** an earlier integration run aborted with `DiskFullError` while the shared Docker VM disk was
100% full (unrelated containers/logs); after the lead freed space the same tests were re-run from clean temp DBs
and passed (no code change). GitHub Actions was **not** executed (no commit/push); the workflow YAML, referenced
scripts and offline CLIs were validated by `test_phase4_provenance_ci.py`.

### 11.7 Files changed by task-56

| File | Change |
|---|---|
| `tools/provenance_backfill.py` | **New** offline backfill/repair tool: read-only dry-run default, explicit `--apply` single-transaction idempotent insert, deterministic `LEDGER_SOURCE`/`LEDGER_REVERSAL` rules, legacy `QUALITY_HOLD` recognition/retention/consistency, ambiguity reports, cutover/tenant filters, JSON/human report (`inventory-provenance-backfill/1`). |
| `.github/workflows/ci.yml` | New `provenance-gates` job (Postgres 16 service, install, migrate, backfill dry-run, P-00..P-07 gate, offline SDK smoke). Existing jobs unchanged. |
| `.github/workflows/deploy-vps.yml` | `verify` job: the same three provenance/SDK steps (`--label release-verify`) inserted after plan/contract gates and before `pytest`. |
| `app/tests/unit/tools/test_phase4_provenance_backfill.py` | **New** 20 no-DB unit tests (classification, guards, CLI, report, human format). |
| `app/tests/unit/tools/test_phase4_provenance_ci.py` | **New** 11 no-DB CI-wiring/offline tests. |
| `app/tests/integration/phase4/test_phase4_provenance_backfill.py` | **New** 3 real-Postgres tests (lifecycle/gate, fresh no-op, cutover override). |
| `inventory-data-model/phase4/provenance.md` | This §11 + status note on §10.10; decisions/window proposal/evidence/residual. |
| `inventory-data-model/phase4/residuals.md` | P4-3b residual closure note + §6 evidence/decisions/residual. |

**Not touched by this task:** `tools/provenance_checks.py`, `tools/sdk_smoke.py` (CLIs/behaviour unchanged),
`tools/phase3_checks.py` and the other `p4-partition` files, `app/**` runtime code, `app/migrations/**` (no new
migration), `app/contracts/**`, `contracts/**`, `deployment/runtime.openapi.json`, `design/**`,
`inventory-data-model/verification/**`, `PHASE4-STATUS.md`, `RESIDUAL-REGISTER.md`, feature-set manifests
(lead/other owners).

### 11.8 Contract / count impact

* **Contracts/runtime:** no route, request/response DTO, scope or schema change; `app/contracts/**`,
  `contracts/**` and `deployment/runtime.openapi.json` untouched. Contract == runtime remains **988 paths /
  1,266 operations** as recorded in §10.7 (not re-measured by task-56; no contract suite re-run required or
  claimed — lead/p4-residual own final regen).
* **Schema/catalog:** no migration, table, column, FK, CHECK or index added/removed by task-56; registry remains
  **35** active-seeded codes (one test temporarily retires `INVENTORY_DISTRIBUTION` only inside its disposable
  DB); `oracle`/`baseline`/model counts are **unchanged by task-56**. The concurrent `p4-partition` P4-4a migration
  `0043_partition_defaults` (43 revisions at final evidence) changes catalog/baseline counts outside this task's
  scope; `p4-partition`/lead own those rebases. `phase3_checks.py` gates remain 22 (not modified here).
* **Model:** no entity/relationship/FK-appendix change from task-56 (`52` entities / `69` relationships /
  `151` edges / `135` pairs as recorded in §10.7); `validate_model`/`build_model` not run/claimed by task-56.

### 11.9 Residual after task-56

1. **Legacy columns not removed:** `inventory_transaction.source_doc_type`/`source_doc_id`, their API
   filters/DTOs and `QUALITY_HOLD:<status>` remain retained. Removal is a **dated proposal pending sign-off**
   (§11.3; earliest 2027-07-01 and only when all preconditions hold); no migration is scheduled/authorised.
2. **Backfill not auto-executed:** the script is available but CI runs **dry-run only**. A dirty-DB repair needs
   owner approval, verified backup, R-01/R-03 baseline, `--apply`, then `provenance_checks.py`; ambiguous rows
   (`existing_edge_value_mismatch`, conflicting edges, inactive/unregistered/untyped labels, missing reversal
   originals, link-only/conflicting quality holds) stay **reported for owner review**, not auto-resolved. The tool
   does not repair post-cutover gaps (writer/gate-owned).
3. **`QUALITY_HOLD:<status>` retained:** legacy format/target unchanged; position-dimension normalization remains
   a future cleanup requiring dual-read/write + quality sign-off (§11.4.1); no DB CHECK added.
4. **Decisions pending owner/lead sign-off/registration:** dated removal window (§11.3), formal retain/quality
   sign-off, deferred per-tenant registry (re-open trigger in §11.4.2) and gate-only FK decision (§11.4.3);
   `PHASE4-STATUS.md`/`RESIDUAL-REGISTER.md` rebase remains lead-owned.
5. **CI wiring validated offline only:** no GitHub Actions run (no commit/push); YAML, referenced tools and
   offline CLIs were tested; CI's TypeScript leg reports `skipped_unavailable` while `web/node_modules` is
   untracked (Python subset + spec validation still gate). `pip install` in CI remains the existing convention.
6. **No DB validated-link/FK enforcement** (decided, §11.4.3); no per-tenant registry codes (deferred, §11.4.2);
   cutover default `2026-12-27` unchanged; legacy unregistered labels remain report-only.
7. **P4-4a / P4-5a / D-13 / Phase 1 backlog / release conditions** remain with their owners; no Phase 4
   completion or release claim is made here.
