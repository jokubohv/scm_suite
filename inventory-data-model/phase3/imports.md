# Phase 3B — imports (BLOCKER-1 / R-01 / R-08 / M-21 / D-10 / C-12), task-30

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.

**Status:** implemented + tested on a disposable Postgres 17; no commit, no production DB.
**Date:** 2026-12-24 · **Base:** `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Head:** **`0038_import_batch_links`** (38 revisions, 23 chars; no new table).
**Authority:** [`DECISIONS.md`](DECISIONS.md) D-10, GAP Rev 2 M-21 / R-01 / R-08 / C-12, review 11 BLOCKER-1.

Imports no longer mark anything POSTED without a real ledger transaction. `post_import` creates and
posts one real T-07 adjustment transaction per valid row (through the existing adjustment/ledger
posting path), links row → adjustment → transaction → batch, and only labels the batch POSTED when
every row is POSTED with a real, batch-linked transaction.

---

## 1. Import types (D-10)

| `import_type` | Behaviour |
|---|---|
| `ADJUSTMENT` | **Supported.** One real T-07 adjustment per valid row; `qty` is a signed non-zero delta. |
| `OPENING_BALANCE` | **Supported.** One real T-07 adjustment per valid row; `qty` must be **> 0**. |
| `COUNT` | **Rejected** at create: `422 VALIDATION_FAILED` — "counts are posted through the count workflow (D-05/D-12), not inventory adjustments". |
| `ITEM` | **Rejected** — item-master imports belong to the item-master domain, not the ledger. |
| `PRICE` | **Rejected** — price imports belong to the pricing domain, not the ledger. |
| `OPENING_SERIAL` | **Rejected** — serial opening balances belong to the numbered-inventory import, not a generic adjustment. |
| anything else | **Rejected** — "not a supported import type. Supported types: ADJUSTMENT, OPENING_BALANCE". |

The rejection is explicit and carries `details.supported_import_types`. No row is ever silently
turned into a generic adjustment. `ck_import_type` still allows the six historical DB values (no data
rewrite / enum shrink); a **legacy** batch of an unsupported type is rejected by `validate_import`,
`post_import` and `/retry` with the same clear `422 VALIDATION_FAILED`, and is never marked POSTED
(its status/rows are left untouched).

Row fields mapped onto the adjustment line: `item_id`, `location_id`, `qty` (alias `qty_delta`,
signed, non-zero), `inventory_status_id` (defaults to the tenant's default `AVAILABLE` status),
`unit_cost`, `value_delta`, `ownership` (OWNED/CONSIGNED), `bin_id`, `lot_id`, `serial_id` /
`serial_ids` (expanded by the existing adjustment path, length = |qty|), `uom_id`, `reason_code_id`,
`transaction_date`, `memo`. Batch-level defaults: `options.transaction_date`, `options.memo` (also
accepts top-level `memo`), row date/memo win. Adjustment document number is deterministic:
`IMP-<batch8>-<row 4d>`.

---

## 2. Flow and invariants

### 2.1 `POST /api/v1/imports` (create)
* `Idempotency-Key` is **required** (`400 IDEMPOTENCY_KEY_REQUIRED` if absent).
* Same tenant + same key **replays the existing batch** (returns it with `replayed: true`, no rows
  added). `ImportBatchOut` gained `replayed`.
* Type is validated (above), rows must be a non-empty list of objects. Batch starts `UPLOADED` with
  `row_count = len(rows)`, PENDING rows, `success_count = error_count = 0`.
* `filename`/`file_name`, `storage_key`, `options`, `memo` stored (`memo` inside `options`).

### 2.2 `POST /api/v1/imports/{id}/validate`
* Validates **non-POSTED** rows only (a POSTED row is never clobbered; a POSTED batch with all rows
  POSTED and linked is returned unchanged as `POSTED`).
* Structural + reference checks: required `item_id`/`location_id` (`MISSING_FIELD`), UUID validity
  (`INVALID_FIELD`), `qty` present/non-zero/finite (`MISSING_FIELD`/`INVALID_QTY`), OPENING_BALANCE
  qty > 0, ownership, numeric `unit_cost`/`value_delta`, ISO `transaction_date`, `serial_ids`
  length = |qty| and UUIDs (`INVALID_SERIALS`); item/location/status(if given)/reason-code existence
  (`UNKNOWN_REFERENCE`), default AVAILABLE status exists.
* Sets rows `VALID`/`INVALID` (+ `error_code`, `error_detail`) and recomputes the batch:
  all valid → `VALIDATED`; all invalid → `FAILED`; mix → `PARTIAL`; already some POSTED →
  `PARTIAL` (or `POSTED` if all POSTED). `success_count` = POSTED rows, `error_count` = INVALID +
  FAILED rows. Returns `status, valid_count, error_count, invalid_count, posted_count, row_count,
  reset_unlinked_rows` (`ImportValidationOut` fields added).

### 2.3 `POST /api/v1/imports/{id}/post` and `/retry` (same `post_import`)
1. Lock the batch `FOR UPDATE`; reject unsupported legacy types.
2. **R-01 reset:** rows labelled POSTED that have no real transaction linked to this batch
   (`inventory_transaction_id IS NULL`, or txn missing/`import_batch_id` different) are reset to
   `FAILED` with `error_code='UNLINKED_TRANSACTION'` and `inventory_transaction_id=NULL`. No
   transaction is fabricated; no old draft is auto-linked. They are re-posted for real below.
3. Rows left `PENDING` are validated on the fly (VALID/INVALID).
4. For each row in `status IN ('VALID','FAILED')`, in row order, **inside its own savepoint**
   (`session.begin_nested()`):
   * reuse the row's linked adjustment when `entity_type='INVENTORY_ADJUSTMENT'`/`entity_id` is set
     (and it belongs to this batch/row), otherwise create one via `create_adjustment` with
     `adjustment_source='IMPORT'`, `import_batch_id`, `import_batch_row_id`, deterministic number;
   * post it through `post_adjustment` (T-07; idempotency key `import:<batch_id>:<row_number>`; the
     ledger transaction is inserted with `inventory_transaction.import_batch_id` from the adjustment
     header — the transaction table is append-only so the link is written at INSERT);
   * verify the transaction exists, belongs to this batch (`import_batch_id`) and is the posting of
     this adjustment (`source_doc_type='INVENTORY_ADJUSTMENT'`, `source_doc_id=adjustment.id`);
   * update the row to `status='POSTED'`, `inventory_transaction_id`, `entity_type`,
     `entity_id`, clearing error fields.
   * On **any** exception the savepoint rolls back the adjustment, the ledger transaction and the
     row links together; only then is the row marked `FAILED` (`error_code='POSTING_FAILED'`,
     `error_detail`, `inventory_transaction_id=NULL`) and the loop continues. A failed row can never
     leave a POSTED adjustment or a fake transaction link.
5. Batch is recomputed from the rows: **`POSTED` iff `row_count > 0`, every row is POSTED with a real
   linked transaction and `success_count == row_count`**; **`PARTIAL` iff `0 < success_count <
   row_count`** (mix of POSTED and INVALID/FAILED); **`FAILED` iff `success_count == 0`**.
   `success_count = count(POSTED rows)`, `error_count = count(INVALID/FAILED rows)`,
   `row_count = count(all rows)`; `started_at = COALESCE(started_at, now())`, `finished_at = now()`.
6. Emits `import.posted` (POSTED), `import.partial` (PARTIAL) or `import.failed` (FAILED) with
   posted/failed-this-call, success/error/row counts and status.
7. Returns `status, posted_count, failed_count, success_count, error_count, row_count, replayed,
   reset_unlinked_rows` (`ImportPostResultOut` fields added). `posted_count`/`failed_count` are
   this-call counts; `success_count`/`error_count` are the recomputed totals.

**Retry-safe / replay-safe:** POSTED rows are never re-posted; only VALID/FAILED rows are attempted;
counts are recomputed from rows (never overwritten with a this-call count); calling post/retry on a
POSTED batch is a no-op (`posted_count=0`, `replayed=true`, same transactions); a retry after a
failure keeps already-posted rows and their transactions and only posts the previously failed row.
Per-row idempotency is persisted as: one adjustment per import row
(`uq_inventory_adjustment_import_row`), row `entity_type/entity_id`, row
`inventory_transaction_id`, transaction `import_batch_id` and idempotency key
`import:<batch>:<row_number>`, and the deterministic adjustment document number. A duplicate
`create_adjustment` for the same import row returns the existing adjustment; `post_adjustment` on an
already-POSTED adjustment returns the existing transaction (`replayed`).

### 2.4 C-12 statements (asserted in `test_imports_posting.py::_assert_c12`)
* Every `POSTED` row has a non-null `inventory_transaction_id` resolving to a `T-07` transaction with
  `import_batch_id = row.import_batch_id`, `source_doc_type='INVENTORY_ADJUSTMENT'`, `source_doc_id =
  row.entity_id`, and that adjustment is `POSTED`, `adjustment_source='IMPORT'`,
  `posted_transaction_id = row.inventory_transaction_id`, `import_batch_id`/`import_batch_row_id`
  matching the row.
* Non-POSTED rows never carry `inventory_transaction_id`.
* No unlinked/orphan IMPORT adjustment; one adjustment per import row.
* No orphan `inventory_transaction.import_batch_id`; number of transactions for a batch equals the
  number of POSTED rows.
* `import_batch.row_count` = row count; `success_count` = POSTED rows; `error_count` =
  INVALID+FAILED rows. `POSTED ⇒ all rows POSTED, success_count == row_count, error_count == 0`;
  `PARTIAL ⇒ 0 < success_count < row_count` and a mix; `FAILED ⇒ success_count == 0`.
* INVALID rows can never be under a POSTED batch (a batch with any INVALID/FAILED row is PARTIAL or
  FAILED, never POSTED).

---

## 3. Migration `0038_import_batch_links`

Guarded/idempotent like Phase 2; read-only preflight before any DDL; no rows deleted/changed.
Down: `0037_transfer_stage_links`.

**Schema**
* `inventory_ledger.inventory_adjustment`: `import_batch_id UUID NULL`, `import_batch_row_id UUID NULL`;
  CHECK `ck_inventory_adjustment_ck_adj_import_batch` (`row_id ⇒ batch_id`);
  CHECK `ck_inventory_adjustment_ck_adj_import_link` (`IMPORT ⇔ both links set`, non-IMPORT ⇒ neither);
  partial unique index `uq_inventory_adjustment_import_row (tenant_id, import_batch_row_id) WHERE
  import_batch_row_id IS NOT NULL`; index `ix_adj_import_batch (tenant_id, import_batch_id)`;
  FKs `fk_inventory_adjustment_import_batch_id` → `import_batch`,
  `fk_inventory_adjustment_import_batch_row_id` → `import_batch_row`.
* `inventory_ledger.inventory_transaction.import_batch_id` (column existed since 0008): FK
  `fk_inventory_transaction_import_batch_id` → `import_batch`; partial index `ix_txn_import_batch
  (tenant_id, import_batch_id) WHERE import_batch_id IS NOT NULL`.
* `inventory_ledger.import_batch_row.inventory_transaction_id`: FK
  `fk_import_batch_row_inventory_transaction_id` → `inventory_transaction` (metadata + 0008 fresh
  build; added by 0038 on existing DBs) — a non-null row→transaction link must resolve to a real
  transaction.
* The three adjustment/transaction FKs are `use_alter` in metadata so 0008's compiled `CreateTable`
  does not reference the later-created `import_batch`/`import_batch_row`; 0038 installs them. The
  row→transaction FK is inline in 0008 (target created earlier).
* **RLS gap fix (baseline refresh):** 0037 created `transfer_order_stage_link` without RLS. 0038 now
  enables RLS on it and installs the same ledger policies/grants as 0008:
  `tenant_isolation` (`USING (tenant_id = current_setting('app.tenant_id', true)::uuid) WITH CHECK
  (same)`), `system_tenant_read` (`FOR SELECT USING (tenant_id = '0000…'::uuid)`), and the guarded
  `platform_app` block (`GRANT USAGE ON SCHEMA inventory_ledger`; `GRANT SELECT, INSERT, UPDATE,
  DELETE ON inventory_ledger.transfer_order_stage_link`; no-op when the role does not exist, exactly
  like 0008). Downgrade drops the policies/grants and disables RLS (0037 shape). Verified:
  `pg_policies` on the stage link = `{tenant_isolation, system_tenant_read}`, `relrowsecurity = true`
  (fresh + dirty + re-upgrade); baseline `core_parents_without_rls` expected 0 (p3-counts re-runs).

**Preflight (upgrade)** — any finding raises `RuntimeError` naming rows, **no DDL**, no deletion:
(a) `import_batch_row.inventory_transaction_id` non-null that does not resolve to a transaction with
the same `import_batch_id`; (b) `inventory_transaction.import_batch_id` orphan; (c)
`adjustment_source='IMPORT'` rows without both links (legacy shape); (d) when the columns already
exist: orphan/duplicate adjustment import links. Legacy fake-POSTED rows (link NULL) are **not**
blocked: `post_import` resets and re-posts them for real; legacy IMPORT adjustments / orphan links
need an explicit operator reset (message says so) or a fresh rebuild.

**Downgrade preflight** refuses (no DDL) while any import link exists (IMPORT-linked adjustments,
rows with `inventory_transaction_id`, or transactions with `import_batch_id`) because dropping the
columns would lose the row↔adjustment↔batch identity; otherwise drops indexes, checks, FKs and
columns (and the stage-link RLS from this revision). Re-upgrade restores everything.

**Head / expected artifacts updated:** `0038_import_batch_links`; `design/DATA-MODEL.md` new
`inventory_adjustment` row + **M22**; `design/feature-sets.json` + `design/parallel-plan.json`;
`tools/phase2_oracle.py` `EXPECTED_HEAD` + regenerated
`inventory-data-model/phase2/expected-head-catalog.json` (**288 tables, 868 FKs, 830 unique/PK, 563
checks, 1265 indexes**, 48 costing + 3 default partitions); expected-head sets in
`test_0001_0002_0003.py`, `test_platform_schema_live.py`, `test_0035` (`FINAL_HEAD`, core FK count
299→303), `test_0033`/`test_0034` (284→285: the inline `import_batch_row→inventory_transaction` FK is
compiled by 0008), `test_0036`/`test_0037` chain positions, `test_0033` adjustment index snapshot,
`test_phase2_exit_gates` (head 0038; 868 FKs / 824 metadata FKs / 830 unique-PK; 0038 checks, FK names
and stage-link RLS asserted), `app/migrations/__init__.py` docstring. Baseline targets/model
(87 core tables / 57 partitions / 43 migration-only / 260 metadata / 303 installed FKs,
`real_head` prefix `0038_`) are owned by `p3-counts` (task-31) and were aligned to 0038; I did not
edit `tools/inventory_baseline.py`, `inventory-data-model/inventory-data-model.json` or
`app/tests/unit/tools/**`.

---

## 4. Files

**New**
* `app/migrations/versions/0038_import_batch_links.py`
* `app/tests/migrations/test_0038_import_batch_links.py` (static 2 + fresh-head + dirty 0037↔0038 +
  transaction-orphan preflight = 5 tests)
* `app/tests/integration/inventory_ledger/test_imports_posting.py` (5 tests + C-12 gate helper)
* `inventory-data-model/phase3/imports.md` (this report)

**Modified**
* `app/modules/inventory_ledger/documents.py`: import type constants/rejection; `create_adjustment`
  import identity (+ reuse existing row adjustment); `post_adjustment` passes `import_batch_id` at
  INSERT and guards missing IMPORT links; new import helpers (`_import_rows_for_batch`,
  `_import_type_or_raise`, `_locked_import_batch`, `_import_status_counts`,
  `_reset_unlinked_posted_rows`, `_validate_import_row`, `_import_adjustment_payload`,
  `_post_import_row`, `_mark_import_row_failed`); rewritten `create_import`, `validate_import`,
  `post_import`.
* `app/modules/inventory_ledger/service.py`: `import_batch_id` coerced to UUID in `validate_command`.
* `app/modules/inventory_ledger/tables.py`: adjustment import columns/checks/FKs/indexes; transaction
  import-batch FK/index; import-row→transaction FK.
* `app/api/schemas/inventory.py`: `AdjustmentOut`/`AdjustmentSummaryOut` `import_batch_id`/
  `import_batch_row_id`; `ImportBatchOut.replayed`; `ImportValidationOut` (+invalid_count,
  posted_count, row_count, reset_unlinked_rows); `ImportPostResultOut` (+success_count, error_count,
  row_count, replayed, reset_unlinked_rows).
* tests/head/docs listed in §3.

---

## 5. Tests / evidence (disposable Postgres 17)

Container **`p3-ledger-pg`** (port **55451** → 5432, DB `inventory_test`, plus fresh DB
`inv_p3_fresh`), removed after the runs. Temp DBs `inv_p3_0038_fresh_*`, `inv_p3_0038_dirty_*`,
`inv_p3_0038_txnorphan_*`, `inv_p3_0037_*`, `inv_p2_*` created/dropped by the fixtures on that server.
No production DB; `inv-s0-gate` untouched.

| Command (`TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@localhost:55451/inventory_test`, `-o addopts=''`) | Result |
|---|---|
| `pytest app/tests/integration/inventory_ledger/test_imports_posting.py -q` | **5 passed** |
| `pytest app/tests/unit/inventory_ledger app/tests/integration/inventory_ledger app/tests/invariants app/tests/unit/core_services/jobs app/tests/integration/platform_data/test_platform_schema_live.py app/tests/contracts/test_fs04_provider_contract.py -q` | **244 passed, 1 skipped** |
| `pytest app/tests/migrations -q` | **85 passed** (chain 3, 0033 23, 0034 24, 0035 21, 0036 3, 0037 4, **0038 5**, exit gates 2) |
| `pytest app/tests/unit -q` | **882 passed, 5 skipped** (includes p3-counts baseline refresh at 0038) |
| `pytest app/tests/integration -q` | **502 passed, 7 failed, 4 skipped** — the 7 are the same pre-existing unrelated class as Phase 2 (outbox partition boundaries / 400-vs-422 in platform_admin, platform_artifacts, platform_boundary, reporting); none touch ledger/imports |
| `python tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` on fresh head 0038 | **ORACLE MATCH** (288 tables, 868 FKs, 830 unique/PK, 563 checks, 1265 indexes, 48 costing + 3 default partitions) |
| `python -m app.migrations.chain_guard --json` | ok=true, 38 revisions, tail `0037_transfer_stage_links`, `0038_import_batch_links` |
| `python tools/feature_sets.py validate` / `python tools/check_parallel_plan.py` | OK (migrations=38) |
| `ruff check` on changed files | All checks passed |
| `INVENTORY_BASELINE_TEST_DSN=…inv_p3_fresh pytest app/tests/unit/tools/test_inventory_baseline_integration.py -q` (p3-counts' refreshed baseline, run against fresh head 0038) | **1 passed** — `core_parents_without_rls == 0`; RLS evidence: stage link `relrowsecurity=true`, `pg_policies` = `system_tenant_read` (SELECT, SYSTEM tenant) + `tenant_isolation` (ALL, `current_setting('app.tenant_id', true)` USING/WITH CHECK) |

New tests cover: OPENING_BALANCE 2 rows → real T-07 txns, links, on-hand, replay of post/retry +
same-key create replay; ADJUSTMENT with a post-time failure (negative inventory) → row 1 POSTED, row 2
FAILED with savepoint rollback (no adjustment/txn left), retry preserves counts (no double-post),
restock → retry posts row 2 → batch POSTED; invalid rows (missing qty / unknown item / zero qty /
non-numeric qty) → INVALID, batch PARTIAL never POSTED, re-validate doesn't clobber POSTED row,
un-validated batch validates on post; unsupported types rejected 422 (create/validate/post/retry,
legacy COUNT batch stays UPLOADED/PENDING), empty rows 422, missing Idempotency-Key 400; legacy fake
POSTED row (txn NULL) → reset + re-posted for real with new linked IMPORT adjustment, old orphan
DRAFT adjustment left DRAFT/MANUAL (not auto-linked), replay no-op.

---

## 6. Residual / notes for lead

1. **Contract/OpenAPI regeneration (lead, not done per instruction):** `app/contracts/inventory_ledger/
   openapi.fragment.json` is stale (additive schema fields above + 0037's stage-link route/fields)
   and `deployment/runtime.openapi.json` is stale; `inventory_balances`/`item_master` fragments are
   current. No new route was added in 0038; only additive response fields.
2. **Legacy data repair (R-01):** old fake-POSTED rows are reset + re-posted for real by
   `post_import`/retry; old orphan DRAFT adjustments are **not** auto-linked (left for review — no
   ambiguous matching). Legacy rows whose `inventory_transaction_id` resolves to a missing/wrong-batch
   transaction, orphan `inventory_transaction.import_batch_id`, or `adjustment_source='IMPORT'`
   without links block 0038 preflight with a clear reset instruction. No full-copy `audit.after` was
   produced (disposable fixture evidence only; no legacy import rows existed in the disposable DB).
3. **`ck_import_type` still lists the six historical values** (`COUNT/ITEM/PRICE/OPENING_SERIAL` are
   rejected in the service/API, not removed from the DB enum); shrinking it would need a data
   decision/migration and was not done.
4. `post_import(..., idempotency_key)` / `/retry` idempotency relies on persisted row state +
   per-row adjustment/txn identity + per-row ledger idempotency keys rather than a separate
   per-call key table; the `idempotency_key` argument is not persisted on the batch for post calls.
   Replays are no-ops by construction (POSTED rows skipped, counts recomputed).
5. `import_batch.started_at` is set on first post attempt, `finished_at` on every post attempt;
   `VALIDATING`/`POSTING` statuses remain unused (single transaction per call).
6. New event `import.partial` (PARTIAL result) in addition to existing `import.posted`/`import.failed`;
   no consumer in-tree.
7. Posting freeze/kill-switch behaviour (`imports.post` HTTP + `ledger.import.process` job guard) is
   unchanged from Phase 0; service-level `post_import` calls are not separately gated.
8. `inventory_adjustment.import_batch_id/import_batch_row_id` are nullable for non-import rows; DB
   CHECKs enforce IMPORT ⇔ both links and row⇒batch; the service also rejects misuse.
