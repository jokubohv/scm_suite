# 12 — Independent review of Phase 3B: imports (R-01/R-08/M-21/D-10/C-12) + baseline/model refresh (0038)

**Reviewer:** `p3-reviewer` (task-32; independent of `p3-ledger` / `p3-counts`, author of reviews 11/11a)
**Date:** 2026-12-24 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Scope:** independent, adversarial review of the Phase 3B slice: imports (task-30 / `p3-ledger`,
[`../phase3/imports.md`](../phase3/imports.md)), migration `0038_import_batch_links`, baseline/model refresh +
CNT-03/CNT-04 probe re-scope (task-31 / `p3-counts`, [`../phase3/baseline.md`](../phase3/baseline.md)), the lead's
contract regeneration, and the Phase 3 exit status (BLOCKER-1).
**Write scope:** I wrote only this file. I did not fix anything; no commit/push, no production DB, `inv-s0-gate`
untouched. Disposable container `inv-p3b-rev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55462`, DB
`inventory_test`) was created and removed afterwards.

---

## 0. Verdict

**Phase 3B slice: PASS WITH MINOR — 0 BLOCKER / 0 MAJOR / 5 MINOR (new).**
Imports no longer fake POSTED: each valid row creates + posts a real T-07 adjustment, all row/adjustment/batch/
transaction links are written and enforced, replay/retry is idempotent, per-row failures roll back atomically,
invalid rows cannot be promoted, unsupported/legacy types are rejected, and legacy fake-POSTED rows are reset and
re-posted for real. The baseline tool/model targets are current at head 0038 and the CNT-03/CNT-04 probes are
correctly re-scoped. Prior review-11 MINOR-1 (baseline stale) and MINOR-2 (CNT probes) are resolved; the five
review-11 MAJORs remain resolved. No contract drift, no weakened tests, no new test failures.

**Phase 3 exit: STILL NOT MET — 1 BLOCKER remains open**, now *without* the imports part: fiscal period
(M-23/C-20), serial projections (M-18/C-08), C-02b/C-04/C-05/C-17, legacy repair/rebuild + full-copy evidence, and
posted-immutability (deferred by plan) are unchanged. The Phase 3 exit condition
(`DECISIONS.md:89`: "no POSTED row without a real transaction, no orphan/unowned projection") is still not
satisfied — the imports half is now genuinely fixed, the rest is not.

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0 in the 3B slice; 1 remaining for Phase 3 exit** | Imports R-01/R-08/D-10/C-12 ✔ fixed. Remaining: M-23/C-20 fiscal, M-18/C-08 serial, C-02b/C-04/C-05/C-17, repair/rebuild/full-copy, posted-immutability. |
| MAJOR | **0** | — |
| MINOR | **5 new** (+ known residuals) | **N1** `validate` on a PARTIAL batch with a FAILED row resets it to VALID → `PARTIAL` with `error_count=0`, which the repo's own `_assert_c12` helper rejects; **N2** the preflight/reset "linked" test only checks txn exists + same batch, so a same-batch txn that is *not* the row's T-07 adjustment survives as POSTED (edge; C-12 fails); **N3** a replay POST emits a duplicate `import.posted` and bumps batch `version`; **N4** `baseline.md` residual 2's FK accounting is wrong (declared metadata = 260, 0 unlisted; real residual is the frozen per-edge appendix + `build_model.py`); **N5** status docs are stale after 3B (`PHASE3-STATUS.md` still head 0037 / imports open / baseline 86/294; `counts.md` residual 3 still says CNT probes mis-scoped). |

All checks were independent: fresh disposable Postgres, my own import probes (not just the committed tests), my own
dirty-upgrade/downgrade probe, the real baseline CLI + strict mode, oracle, contract checks and full suites.

---

## 1. Imports (R-01/R-08/M-21/D-10/C-12) — verified

### 1.1 Implemented behaviour (code reviewed)

- **Types (D-10):** only `ADJUSTMENT` and `OPENING_BALANCE` are executed
  (`documents.py:47-50`, `import_type_error` `:53-67`, `_import_type_or_raise` `:2832-2837`). `COUNT`/`ITEM`/`PRICE`/
  `OPENING_SERIAL`/unknown are rejected at create with `422 VALIDATION_FAILED` + `details.supported_import_types`;
  legacy batches of an unsupported type are rejected by `validate_import`/`post_import`/`/retry` **before** any
  state reset (`:3153-3159`, `:3202-3214`). `ck_import_type` still allows the six historical DB values (documented
  residual — no enum shrink, no data rewrite).
- **Creation:** `create_import` (`:3101-3152`) requires `Idempotency-Key`, replays the existing batch for the same
  tenant+key (`replayed: true`, no extra rows), validates type/rows, writes an `UPLOADED` batch with `row_count`
  and PENDING rows (`uq_import_idem` backs the key).
- **Validation:** `_validate_import_row` (`:2894-3023`) checks required fields, UUIDs, qty non-zero/finite,
  OPENING_BALANCE qty > 0, ownership, numeric cost/value, ISO date, serial length/UUIDs, item/location/status/
  reason-code existence and default AVAILABLE status. `validate_import` (`:3153-3201`) only touches non-POSTED
  rows, sets VALID/INVALID + error fields, recomputes the batch (POSTED only if every row is POSTED, VALIDATED,
  FAILED, or PARTIAL) and never clobbers POSTED rows.
- **Posting:** `post_import` (`:3202-3300`) locks the batch `FOR UPDATE`, resets unlinked POSTED rows
  (`_reset_unlinked_posted_rows`, `:2867-2893`), validates PENDING rows on the fly, and for each VALID/FAILED row
  runs `_post_import_row` (`:3024-3089`) inside `session.begin_nested()` (`:3237-3247`): reuse-or-create one
  adjustment with `adjustment_source='IMPORT'`, `import_batch_id`/`import_batch_row_id`, deterministic
  `IMP-<batch8>-<row4d>`; post through `post_adjustment` → `LedgerService.post` T-07 with
  `source_doc_type='INVENTORY_ADJUSTMENT'`, `source_doc_id=adjustment.id`, **`import_batch_id` set at INSERT**
  (`post_adjustment` `:1103-1182`, `service.py:255-257`, `:433-444`); verify the txn belongs to this batch and is
  this adjustment's posting; then mark the row POSTED with `inventory_transaction_id`, `entity_type/entity_id`.
  Any exception rolls back adjustment + txn + links in the savepoint, then marks the row FAILED
  (`_mark_import_row_failed`, `:3090-3100`).
- **Batch invariants:** recomputed from rows (`_import_status_counts`, `:2855-2866`): POSTED iff `row_count>0` and
  every row POSTED; PARTIAL iff some posted; FAILED iff none posted. `success_count`=POSTED rows,
  `error_count`=INVALID+FAILED, `row_count`=all rows; `started_at`/`finished_at` set. Events
  `import.posted`/`import.partial`/`import.failed`. `replayed` only when a POSTED batch had no work and no reset.
- **Per-row identity / idempotency:** `uq_inventory_adjustment_import_row` (partial unique on
  `(tenant, import_batch_row_id)`), FKs `fk_inventory_adjustment_import_batch_id`,
  `fk_inventory_adjustment_import_batch_row_id`, `ck_inventory_adjustment_ck_adj_import_batch`,
  `ck_inventory_adjustment_ck_adj_import_link` (IMPORT ⇔ both links; non-IMPORT ⇒ neither); row txn FK
  `fk_import_batch_row_inventory_transaction_id`; txn batch FK `fk_inventory_transaction_import_batch_id`; partial
  index `ix_txn_import_batch`; `ix_adj_import_batch`; ledger txn idempotency key `import:<batch>:<row_number>`;
  row-level `entity_type/entity_id`; `create_adjustment` reuses the row's existing adjustment (`:974-1060`).
  `post_adjustment` refuses an IMPORT adjustment missing its links (`:1125-1128`) and replays when
  `posted_transaction_id` is set.

### 1.2 Independent probes (my own throw-away scripts, real Postgres, not the committed tests)

| Probe | Result |
|---|---|
| **A — ADJUSTMENT end-to-end + create replay + post/retry replay + revalidate** (pre-stock 10; rows +5, −2) | Create 201 `UPLOADED` (2 rows); same-key create replay returns same batch with 2 rows; validate `VALIDATED` 2/2; post `POSTED`, posted 2, success 2, error 0; **two T-07 txns** with `import_batch_id=batch`, `source_doc_type=INVENTORY_ADJUSTMENT`, keys `import:<batch>:1/:2`; **two POSTED IMPORT adjustments** `IMP-<batch8>-0001/-0002`, both links + `posted_transaction_id`; on-hand `13`; post/retry replay → `POSTED`, `posted_count 0`, `replayed true`, success 2/error 0, still 2 txns; re-validate a POSTED batch → `POSTED`, same txn ids; my C-12 checks 0 violations. |
| **B — failure savepoint isolation + retry** (rows +4 @A, −9 @empty B) | Validate `VALIDATED`; post `PARTIAL`, posted 1 / failed 1; row 1 POSTED; row 2 FAILED `POSTING_FAILED`, txn NULL, entity NULL, **no adjustment for row 2** (1 IMPORT adj total), **1 txn**, on-hand A 5 / B 0, **no negative balance row**; retry while insufficient → `PARTIAL` 1/1, posted_count 0, row 1 txn unchanged, 1 txn; restock B 12 → retry `POSTED`, posted 1 / failed 0, success 2/error 0, row 2 linked, 2 txns, A 5 / B 3. |
| **C — invalid rows never POSTED + validate no clobber + OPENING_BALANCE** (good +2; missing qty; unknown item; zero qty) | Validate `PARTIAL` valid 1 / invalid 3 / error 3; post `PARTIAL` posted 1 / failed 0 / success 1 / error 3; good row POSTED, rows 2–4 INVALID with `txn NULL`, `entity NULL`, error codes; 1 txn; retry posted 0; revalidate stays `PARTIAL` and row 1's txn unchanged; **unvalidated** batch posts on the fly → `PARTIAL` (good posted, bad INVALID); `OPENING_BALANCE` rows +3 / −1 → valid 1 / invalid 1, post `PARTIAL`, only good row posted. |
| **D — unsupported/legacy types** | `COUNT`/`ITEM`/`PRICE`/`OPENING_SERIAL`/`BOGUS` create → 422 `VALIDATION_FAILED`; **no batch rows created**; empty rows → 422; legacy DB `COUNT` batch → validate/post/retry all 422 with `COUNT` in message; batch stays `UPLOADED`, row `PENDING`, txn NULL, 0 txns. |
| **E — legacy fake-POSTED reset/re-post** (legacy POSTED row, txn NULL + old DRAFT MANUAL adjustment) | Post 200: `reset_unlinked_rows 1`, `POSTED`, posted 1/failed 0, success 1/error 0; row linked to a **new** IMPORT adjustment (not the old draft); txn T-07 `import_batch_id=batch`, `source_doc_id=row.entity_id`; new adjustment POSTED/IMPORT/links; **old draft stays DRAFT/MANUAL with no row link**; on-hand 6; C-12 0 violations; replay `replayed true`, posted 0, on-hand 6. |
| **Dirty 0037→0038→downgrade→re-upgrade probe** (my own temp DBs) | 0037 shape cols 0 / RLS (False,0); legacy `IMPORT` adjustment without links → upgrade rc 1, `Phase 3B import preflight failed (0038`, head stays 0037, no DDL; orphan `import_batch_row.inventory_transaction_id` → blocks, no DDL; orphan `inventory_transaction.import_batch_id` → blocks in separate DB, row preserved; legacy fake POSTED row (txn NULL) **not** blocked, preserved after upgrade; upgrade rc 0 → head 0038, 2 columns, RLS (True,2) both policies; downgrade with one import-linked adjustment → rc 1, `downgrade preflight failed (0038)`, no DDL; delete the link → downgrade rc 0 to 0037, cols 0, RLS (False,0); re-upgrade → 0038, cols 2, RLS (True,2); fake row survived; re-apply head is a no-op. |

### 1.3 Findings from adversarial import probing

**N1 (MINOR) — `validate` after a PARTIAL batch with a FAILED row yields `PARTIAL` + `error_count=0`; the repo's own `_assert_c12` helper rejects that state.**
Sequence: 2-row ADJUSTMENT import; row 1 posts (+4), row 2 fails at post (`−9` at an empty location → negative
inventory). Batch is `PARTIAL` success 1 / error 1, row 2 `FAILED`. Calling `POST /validate` validates the non-POSTED
row (raw is valid) and sets it `VALID`: batch stays **`PARTIAL` with `success_count=1, error_count=0, row_count=2`**
(`validate_import` `:3179-3186`: `errors = invalid + FAILED`). That is consistent with the handoff's
"error_count = INVALID + FAILED", but `test_imports_posting.py::_assert_c12` asserts for PARTIAL
`error_count == errors == total - posted` → **fails `assert 0 == (2 - 1)`** on this sequence. A following retry still
behaves correctly (`PARTIAL`, 1/1, then posts when stock returns). This is a state/definition/test-helper
inconsistency, not fake data. **Suggested:** either make `validate_import` skip `FAILED` rows (only re-validate
PENDING/VALID/INVALID), or make the C-12 helper compute `errors` from row statuses and allow a PARTIAL
POSTED+VALID mix with `error_count=0`; add a regression test for validate-after-failure.

**N2 (MINOR) — "linked" in the R-01 reset / 0038 preflight is weaker than C-12: a same-batch transaction that is not the row's T-07 adjustment is accepted.**
`_reset_unlinked_posted_rows` (`:2867-2893`) and 0038 preflight arm (a) only require a transaction that exists with
`t.import_batch_id = r.import_batch_id`; they do not require `transaction_type='T-07'`,
`source_doc_type='INVENTORY_ADJUSTMENT'`, `source_doc_id = row.entity_id`, or the POSTED/IMPORT/linked adjustment
that `_assert_c12` requires. Probe: legacy row `status='POSTED'` linked to a same-batch T-07 whose
`source_doc_type='MANUAL'` and unrelated `source_doc_id` → `POST /post` returns 200 **`POSTED`, `replayed: true`,
posted 0, reset 0**; row stays POSTED with `entity_id NULL`; the C-12 helper fails ("POSTED import row without a real,
fully linked import transaction"). Old `post_import` never set links, so this is an edge/operator-repair shape rather
than a legacy state; the new writer never creates it. **Suggested:** tighten the reset/preflight predicate to the
C-12 definition (or route such rows to FAILED/operator review), and add a preflight arm for wrong-type links.

**N3 (MINOR) — a replay POST is not fully silent.**
Probe: post a 1-row batch twice; second call returns `replayed: true`, `posted_count 0` (stock/counts/txns are
correctly untouched, 1 T-12-equivalent T-07 only), but it bumps batch `version` 2→3 and emits a **second
`import.posted`** outbox event (`platform.outbox_event` count 1→2; `finished_at` unchanged in the probe because
`now()` is transaction time). No in-tree consumer of `import.posted` exists today, so impact is limited to external
consumers/idempotency assumptions. **Suggested:** skip the event (and the version bump) when `replayed`, or document
that POST replays re-emit the event.

### 1.4 0038 migration — verified (fresh + dirty + downgrade)

- `0038_import_batch_links` (revises 0037; 38 revisions; head). Adds `inventory_adjustment.import_batch_id/
  import_batch_row_id` + 2 CHECKs + 2 tenant FKs + partial unique `uq_inventory_adjustment_import_row` + `ix_adj_import_batch`;
  `inventory_transaction.import_batch_id` FK + partial `ix_txn_import_batch`; `import_batch_row.inventory_transaction_id` FK
  (`0038:60-110`, `:312-333`; metadata `tables.py:136,161-166,675-712,907-918`).
- **RLS gap fix:** `transfer_order_stage_link` (created in 0037 **without RLS** — a real 0037 omission surfaced by
  the baseline refresh) now gets `ENABLE ROW LEVEL SECURITY`, `tenant_isolation` (ALL, USING/WITH CHECK
  `tenant_id = current_setting('app.tenant_id', true)::uuid`), `system_tenant_read` (SELECT, system tenant) and the
  guarded `platform_app` grants (`0038:165-206`, `:332`). My fresh DB: `relrowsecurity=true`, exactly those two
  policies; `platform_app` role absent in the disposable DB (grant block no-op, same convention as 0008).
  Downgrade drops policies/grants and disables RLS (`:192-206`, `:373`); my probe confirmed (True,2) ↔ (False,0).
- **Preflight (upgrade, before DDL):** blocks orphan/foreign-batch `import_batch_row.inventory_transaction_id`,
  orphan `inventory_transaction.import_batch_id`, legacy `adjustment_source='IMPORT'` without both links; only when
  the columns already exist: orphan adjustment links and duplicate `import_batch_row_id` groups. Legacy fake-POSTED
  rows (link NULL) are deliberately allowed for `post_import` repair. Verified independently (see probe row above).
- **Downgrade preflight:** refuses while import-linked adjustments, linked rows or batch-linked transactions exist;
  otherwise drops indexes/checks/FKs/columns and the stage-link RLS. Verified.
- **Metadata↔catalog:** oracle **ORACLE MATCH: 288 tables, 868 FKs, 830 unique/PK, 563 checks, 1265 indexes, 48
  costing + 3 default partitions**; 57 partitions in `pg_inherits`; chain guard `ok` 38; feature-sets/parallel-plan
  both contain 0038; `design/DATA-MODEL.md` has the updated adjustment row + `M22`.

---

## 2. Baseline / model refresh — verified

- **Targets:** `tools/inventory_baseline.py` `TARGETS` = core_tables 87, core_partitions 57, migration_only_fks 43,
  metadata_fks 260, installed_fks 303 (`:80-86`); real-head prefix `0038_`. My read-only baseline run on fresh
  0038: `alembic=match core_tables=87/87 core_partitions=57/57 migration_fks=43/43 installed_fks=303/303;
  probes=38 total, 38 ok, 0 unavailable, 0 error, 0 with rows`; `--strict` exit **0**; report
  `expected_vs_installed`: core tables 87/87 extra/missing [], fk_totals 303 = 260 metadata + 43 migration-only
  (delta 0), migration-only 43/43 matched; RLS summary: **87 core parents with RLS, 0 without, 174 core policies,
  87/87 core relations with RLS**; `alembic_version` match.
- **Oracle** unchanged & matching: 288/868/830/563/1265; 57 partitions.
- **Independent FK accounting** (my own metadata union vs catalog on the six core schemas): declared metadata FKs
  **260**, installed core FKs **303**, installed-not-metadata **exactly the 43 listed migration-only rows**
  (0 unlisted), metadata-not-installed 0. So `260 + 43 = 303` is exact; see N4.
- **`validate_model.py`:** **PASS — 51 / 51 checks**, `Coverage: 87 / 87 physical core tables mapped exactly once`.
  `inventory-data-model.json`: meta counts physical/mapped 87, `foreign_key_appendix.meta` 260/43/303/87,
  `current_head=0038_import_batch_links`, `refresh_note` explains frozen appendix lists; coverage includes
  `inventory_ledger.transfer_order_stage_link`.
- **CNT-03 re-scope (M-17/D-15):** now flags only non-cancelled count lines with `snapshot_qty <> 0` whose position
  has a non-zero IN_TRANSIT balance and **no ON_HAND balance row at all** (`inventory_baseline.py:1408-1436`) — a
  line at a position that also holds ON_HAND stock is no longer flagged. DB probe tests seed both shapes and assert
  0 vs 1 flagged (id of the IN_TRANSIT-only line). Reasonable.
- **CNT-04 re-scope (D-15):** POSTED count flagged only when (a) OWNED non-zero variance exists and
  `posted_transaction_id` is not a T-20, or (b) CONSIGNED non-zero variance exists and no T-23 is linked either as
  `posted_transaction_id` or by `source_doc_type='INVENTORY_COUNT'`+`source_doc_id=count.id` (mixed) (`:1474-1514`).
  Zero-variance NULL-txn counts and consigned-only T-23 counts pass; owned-missing, unlinked-T-20, consigned-with-T-20
  and consigned-missing are flagged (DB probe asserts count 4 + exact ids). Reasonable; residual caveats match the
  handoff: it is a link/shape probe (no amount reconciliation; a consigned-only count posting T-20 as primary while
  also having a T-23 source link is not flagged; a deleted ON_HAND row would look like IN_TRANSIT-only).
- **Tests:** `app/tests/unit/tools` with `INVENTORY_BASELINE_TEST_DSN` → **98 passed** (93 pure + 1 CLI integration +
  4 DB probe regression); without DSN → 93 passed / 5 skipped. `test_inventory_baseline_integration.py` now asserts
  87/303, RLS 0 without, CNT-03/04 ok + 0 on a clean head. `audit.before.json` untouched (mtime 2026-12-23 11:57);
  `phase0/BASELINE.md` has a §0 current-head note.

### Findings from the baseline/model refresh

**N4 (MINOR — documentation accuracy + known model-pack residual) — `baseline.md` §Residual 2's FK accounting is wrong; the real residual is the frozen per-edge appendix/generator.**
`baseline.md:130-136` says "Actual SQLAlchemy-declared core FK semantics at 0038 = **251**; installed core FKs = 303;
listed migration-only = 43; installed-but-not-in-metadata-or-appendix = **9 legacy traceability** FKs". My direct
computation on the current tree is: **declared = 260** across the six core schemas, installed = 303,
installed-not-metadata = exactly the **43** listed migration-only rows, **0 unlisted** — no 9 legacy FKs. (The 251
was the 0036 declared count; the +9 between 0036 and 0038 are the 5 metadata FKs from 0037 and 4 from 0038.) The
baseline tool's `metadata_fks=260` is therefore a real declaration count, not a residual. The **actual** remaining
model-pack residual is what `baseline.md` residual 1 and the model `refresh_note` correctly describe:
`migration_only_fks` (43) and `cross_entity_edges` (114 / 101 pairs) are frozen Phase-2 appendix rows and do not
include the new 0037/0038 metadata edges; `build_model.py` still has 86-table literals and its `validate()` fails
today with `['core table not covered by an entity: inventory_ledger.transfer_order_stage_link']` (checked read-only);
broad docs (`README.md`, `STATUS.md`, `ENTITY-CATALOGUE.md`, `INVENTORY-DATA-MODEL.md`, `physical-coverage.md`) still
say 86 tables. **Suggested:** correct the residual-2 sentence; the generator/appendix/docs refresh stays a named
follow-up.

**N5 (MINOR — stale status docs after 3B).** `inventory-data-model/phase3/PHASE3-STATUS.md` is still the pre-3B
snapshot (head `0037`; "imports" listed under "Still needed"; baseline "86 tables/294 FKs"; CNT probes "mis-scoped";
line 23 oracle 864/561/1262). `inventory-data-model/phase3/counts.md:149-155` residual 3 still says the CNT-03/04
probes are mis-scoped. `README.md:30`/`STATUS.md` are pre-3B. The new `imports.md`/`baseline.md` are correct; only
the older status text was not re-pointed after 3B. **Suggested:** update PHASE3-STATUS to head 0038, imports fixed,
baseline 87/303, CNT probes fixed; mark the remaining Phase 3B items (fiscal/serial/gates/repair).

---

## 3. Contracts & lead integration — verified clean

- Runtime OpenAPI **984 paths / 1262 ops**; contract aggregate **994 paths / 1273 ops**; `export_runtime_openapi.py
  --check` current; `app.contracts.cli generate --check` exit 0, `written: []`; `lint` PASS errors=0 warnings=0
  (16 FS / 21 contracts / 1273 ops / 994 paths / 159 event schemas); `tools/contract_runtime_diff.py` `ok: true`,
  11 contract-first skeletons, 0 implemented-not-mounted, 0 mounted-not-declared; runtime/aggregate/diff artifact
  hashes unchanged by the checks.
- The lead's regeneration is complete for the additive import DTO fields: runtime `ImportBatchOut.replayed`,
  `ImportPostResultOut.{success_count,error_count,row_count,replayed,reset_unlinked_rows}`,
  `ImportValidationOut.{invalid_count,posted_count,row_count,reset_unlinked_rows}`, `AdjustmentOut.import_batch_id/
  import_batch_row_id`; the aggregate import endpoints carry the same fields. (Stale fragments named in
  `imports.md` §6.1 were regenerated by the lead; `--check` passes.)
- No schema/route drift: oracle 868/563/1265 at 0038; chain 38; feature sets/parallel plan contain 0038.

---

## 4. Test integrity

Changed/new tests were inspected and run; **no existing test was removed or weakened** (all edits are additive
assertions, required head/count updates, or fixture expansion).

| File | Change | Assessment |
|---|---|---|
| `app/tests/integration/inventory_ledger/test_imports_posting.py` (new, **5 tests**) | OPENING_BALANCE real txns + create/post/retry replay; failure isolation + retry; invalid rows never POSTED + validate no clobber + unvalidated on-the-fly; unsupported types + legacy COUNT + empty/missing key; legacy fake-POSTED reset/re-post + old DRAFT untouched; shared `_assert_c12` helper | **Strong**; asserts real DB rows/links/counts/events, not tautological. Two gaps found by my probes: N1 validate-after-failure state not covered, N2 same-batch wrong txn link not covered. |
| `app/tests/migrations/test_0038_import_batch_links.py` (new, 5 tests) | static/head; fresh-head columns/FKs/checks/indexes + constraint behaviour + stage-link RLS; dirty 0037 preflight (legacy IMPORT adj, orphan row link), fake row left for repair, downgrade preflight + downgrade/re-upgrade; orphan txn.import_batch_id preflight | **Strong**; RLS policies defined + asserted (and grants when role exists); exact defect arms. |
| `test_0033`/`test_0034` | installed FK at those revisions 284→**285** (inline import row→txn FK compiled by 0008) | Required head accounting; verified against oracle (868 = 824 metadata + 44 migration-only). |
| `test_0035` | `FINAL_HEAD=0038`, core FK count at head 299→**303**, in-transit fixture unchanged | Required; consistent with 868/303. |
| `test_0036`/`test_0037` | chain positions updated (`revisions[-4:]` / `[-3:]` end at 0038) | Required. |
| `test_phase2_exit_gates.py` | head 0038; 288 tables / **868** FKs / **824** metadata / 830 unique-PK; 0038 checks + FK names; stage-link RLS policies `{system_tenant_read, tenant_isolation}` | Strong; verified by oracle + my queries. |
| `test_0001_0002_0003.py`, `platform_data/test_platform_schema_live.py` | allowed head += 0038 | Required. |
| `app/tests/unit/tools/test_inventory_baseline.py` | targets/model/FKs 87/260/303; real-head `0038_`; 2 new pure CNT-03/04 scope tests; 93 unit tests total | Strong/additive; numbers verified. |
| `test_inventory_baseline_integration.py` | 87/303; CNT-03/04 `ok`+0; RLS 0 without; **98 passed with DSN** | Strong. |
| `test_inventory_baseline_probes_db.py` (new, 4 tests) | seeds ON_HAND+IN_TRANSIT / consigned T-23 / mixed / zero-variance / missing links and asserts exact probe ids/counts in a rolled-back transaction | **Strong** DB regression; covers MINOR-2 exactly. |
| `counts.md` / `imports.md` / `baseline.md` handoffs | see N4/N5; imports.md is accurate and now contract-regenerated | Mostly accurate; N4/N5 corrections. |

No existing contract/migration/unit assertion was relaxed; the full contract (158), migration (85), unit (882) and
integration (502) suites pass. The only new inconsistencies are the N1/N2 edge behaviours above (they do not
affect the committed fixtures).

---

## 5. BLOCKER-1 / Phase 3 exit — still NOT MET

The imports half of review-11 BLOCKER-1 is **resolved** (verified above). The rest is unchanged in the current tree:

- **Fiscal period (M-23/C-20):** no write of `fiscal_period_id`/`is_backdated`/`backdated_original_date`/
  `period_shifted` in the ledger/costing posting path (only the uncalled costing-variance helper parameter remains);
  no closed-period rejection, backdated/reversal fixture or C-20 gate.
- **Serial projections (M-18/C-08):** no writer for `serial_number.current_bin_id` / history `from_bin_id`/`to_bin_id`,
  no IN_TRANSIT/COMMITTED serial handling, no C-08 gate.
- **C-02b / C-04 / C-05 / C-17:** detail `value_base` still not allocated on costed receipts (`service.py:485-499`;
  report-only); no bin-conservation or lot-projection gates; no explicit C-17 legal-state gate.
- **Repair/rebuild:** no legacy full-copy repair/rebuild or `audit.after`; the legacy import repair implemented here
  is row-level reset-on-post (old orphan DRAFT adjustments stay for review; `inventory_transaction.import_batch_id`
  / orphan links block 0038 with a reset instruction, as documented). No full-copy evidence.
- **Posted-immutability** still deferred (plan: after Phase 3 repairs).
- Review-11 residuals unchanged: unowned `inventory_balance.value_base` / lot committed / serial projections,
  WIP zero-residual/CLOSE/T-19 limits, released_at conflation, C-09(c) holder interpretation, costing grain/
  effective-date limits, counts secondary T-23, baseline model-pack generator/appendix frozen (N4), etc.

**Verdict on the exit:** Phase 3B imports + baseline are **accepted** (PASS WITH MINOR); **Phase 3 exit remains
open** until fiscal, serial, the remaining C gates and repair/rebuild/full-copy evidence land and pass.

---

## 6. Independent evidence / suites / hygiene

Container `inv-p3b-rev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55462`, DB `inventory_test`, `inventory`/`inventory`);
env `ENV=test TEST_DB_PROFILE=url
TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55462/inventory_test`; removed afterwards.

| Check | Result |
|---|---|
| Fresh `alembic upgrade head` | exit 0 → **`0038_import_batch_links`** (38 revisions) |
| `tools/phase2_oracle.py --check` | **ORACLE MATCH** 288 tables / 868 FKs / 830 unique-PK / 563 checks / 1265 indexes / 48 costing + 3 default partitions |
| `tools/inventory_baseline.py` (fresh 0038, `--no-row-counts`, and `--strict`) | `alembic=match core_tables=87/87 core_partitions=57/57 migration_fks=43/43 installed_fks=303/303`; probes 38 ok / 0 rows; strict exit **0**; RLS 87 with / 0 without, 174 core policies |
| `inventory-data-model/validate_model.py` | **PASS 51/51**, coverage 87/87 |
| Migrations | **85 passed** (0038 5; 0037 4; 0036 3; 0035 21; 0034 24; 0033 23; chain 3; exit gates 2) |
| Contracts | **158 passed** |
| Unit (with DB) | **882 passed, 5 skipped** (5 baseline/DB-probe skips without DSN) |
| `unit/tools` with `INVENTORY_BASELINE_TEST_DSN` | **98 passed** (93 unit + 1 CLI integ + 4 DB probes) |
| Targeted ledger/invariants/jobs/unit-ledger | **235 passed, 1 skipped** |
| Full `app/tests/integration` | **502 passed, 7 failed, 4 skipped** — only the 7 known pre-existing unrelated failures (platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1); the 5 new import tests pass; no import/ledger/counts/costing/manufacturing failure (prior 11a run: 497/7/4 + 5 new tests) |
| Contract freshness | export current; generate `written: []`; lint 0 errors/0 warnings; runtime/aggregate diff `ok: true` (live 1262, aggregate 1273, 11 skeletons, 0 mismatches); runtime 984/1262, aggregate 994/1273; artifact hashes unchanged by checks |
| Chain / manifests | chain ok 38 (tail 0037, 0038); parallel plan tasks=22 / migrations=38; feature sets 16/21 / 0 warnings |
| `build_model.py` (read-only `validate()`) | `['core table not covered by an entity: inventory_ledger.transfer_order_stage_link']` (known residual; not run/written) |
| Independent probes | A–E imports, dirty 0037/0038 preflight/downgrade/re-upgrade, N1 validate-after-failure, N2 wrong-link, N3 replay events — all executed on the disposable DB (details §1.2/§1.3) |
| `audit.before.json` | untouched (2026-12-23 11:57) |

**Hygiene:** `git rev-parse HEAD` = `8058075`; `git status --short` = 166 entries (vs 163 at 11a; new 0038
migration/test/imports test/baseline probe test + edits; the model pack is untracked as a whole, so this file adds
no entry); no commit/push. Only this file was written by me (probes/scratch under `/tmp`); container removed; no
production DB or `inv-s0-gate` touched. No files outside the reviewed scope were changed by this verification.

**Bottom line:** imports and baseline refresh are correct, independently reproduced and strongly tested; the
imports half of BLOCKER-1 is closed. Phase 3 exit remains open for fiscal period, serial projections, the remaining
C gates and legacy repair/rebuild/full-copy evidence; five MINOR findings (N1–N5) need only small follow-ups.
