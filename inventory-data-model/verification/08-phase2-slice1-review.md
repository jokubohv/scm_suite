# 08 — Independent review of Phase 2 slice 1: posted-transaction-link uniqueness (0033)

**Reviewer:** `phase2-reviewer` (task-16; independent of the coder)
**Date:** 2026-12-23 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted working tree (Phase 0/1 + Phase 2 slice 1)
**Scope:** adversarial, evidence-based review of migration `0033_posted_link_uniqueness`, the nine metadata changes, the
new/edited tests, and the design-manifest edits, against `GAP-REMEDIATION-PLAN.md` Phase 2 (G-01 / G-05 / I-02 / C-11),
review 06/07 and the coder handoff `inventory-data-model/phase2/SLICE-1.md`.
**Write scope:** I wrote only this file. I did not fix anything; no commit, no production DB/credentials.

---

## 0. Verdict

**PASS WITH MINOR** — **0 BLOCKER, 0 MAJOR, 2 MINOR**.

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | — |
| MAJOR | **0** | — |
| MINOR | **2** | (1) migration register / docstring drift for 0033; (2) the "dirty" path is a catalog-rewind simulation, not a restored 0032 data copy |

The slice does exactly what the plan asks for this workstream: the four over-unique `UNIQUE NULLS NOT DISTINCT`
posted-link constraints are removed and replaced by partial unique indexes, the five ledger documents get the same
partial unique guard, the preflight runs before any DDL and leaves version/catalog/data untouched on failure, the
downgrade is guarded and honest about its rollback caveat, metadata matches installed DDL, and the 43 migration-only
FKs / 261 local FKs are preserved. All claims in the coder's handoff that I could test independently reproduced.
**No mandatory code fix.** The two MINORs are bookkeeping/documentation and a test-scope caveat, not defects in the
migration's behaviour. Phase 2's exit gate is **not** met by this slice (it is one workstream — see §5).

---

## 1. Findings

### MINOR-1 — Migration register/documentation not updated for 0033 (disclosed by coder)

**Evidence.**
- `design/DATA-MODEL.md:966` says revision ids are "pre-allocated in `design/DATA-MODEL.md` §21.1"; the migration
  table ends at M16 / `0032_currency_global_writes` (`design/DATA-MODEL.md:985-986`). There is no M17/0033 row.
- `app/migrations/__init__.py:4` still documents the chain as `0001_platform_core` … `0032_currency_global_writes`.
- The handoff discloses this: `inventory-data-model/phase2/SLICE-1.md:160-161` ("`design/DATA-MODEL.md` §21.1 migration
  table was **not** edited … a bookkeeping row for M17/0033 can be added by the lead if desired").
- The `main @ 8058075` baseline/status docs also say "32 revisions / head 0032" (`inventory-data-model/README.md:7`,
  `API-REVIEW.md:15`, `PHASE0-1-STATUS.md:22`, `phase0/BASELINE.md:47,215`, `INVENTORY-DATA-MODEL.md:12`,
  `DATA-FLOWS.md:4`, `GAP-REMEDIATION-PLAN.md:4`). Those describe the committed baseline and are not wrong as
  historical snapshots; `phase0/audit.before.json` must not be rewritten.

**Why it matters.** No gate or test reads §21.1 (I verified `chain_guard --require-complete`, `feature_sets.py
validate` and `check_parallel_plan.py` all pass), so this is not a functional drift. It is traceability: after 0033
merges, the documented "recommended migration order" no longer lists the real head, and the package docstring is
stale. The manifest (`design/feature-sets.json`) remains authoritative and is correct.

**Fix (non-blocking).** Add an `M17 | 0033_posted_link_uniqueness | FS-00 | …` row to `design/DATA-MODEL.md` §21.1 and
extend the `app/migrations/__init__.py:4` docstring to `…0033_posted_link_uniqueness` (or let the lead add it in the
same merge pass, as the handoff offers). Do not rewrite `inventory-data-model/phase0/audit.before.json`; mark the other
`main @ 8058075` baseline docs as snapshots if they are not refreshed at merge.

### MINOR-2 — "Dirty 0032 → head" is a faithful catalog rewind on a fresh DB, not an upgrade from a restored 0032 data copy

**Evidence.**
- `app/tests/migrations/test_0033_posted_link_uniqueness.py:476-491` (`_simulate_legacy_0032_catalog`) drops the nine
  new indexes and re-adds the four old `NULLS NOT DISTINCT` constraints on a **fresh 0032 build**; the dirty test
  uses it at `:699-710`. There is no pre-existing 0032 schema+data copy.
- Handoff states this honestly: `inventory-data-model/phase2/SLICE-1.md:108-117` ("the dirty test's rewind is how the
  pre-fix installed catalog is faithfully simulated") and `:152-154` ("No data was inspected or changed here").
- Plan test gate / exit: `GAP-REMEDIATION-PLAN.md:261` ("fresh upgrade + dirty upgrade from `0032`") and `:264-266`
  ("migrations apply to fresh + copy"). Review 06:462 explicitly lists row prevalence/installed constraints as
  assumptions, not verified facts.

**Why it matters.** The rewind is sound for the *catalog* transition (I confirmed the legacy shape is exactly
constraint-owned non-partial unique indexes vs. the new partial indexes), and data in the other tables cannot affect
this migration. What remains unverified is real-data **row prevalence** for duplicate `(tenant_id,
posted_transaction_id)` links and preflight runtime on production-sized tables. That is an R-03 data question, not a
migration-code defect; a real copy may legitimately make the migration stop at preflight.

**Fix (pre-deployment, not a code change).** On a restored 0032 copy (or via the same read-only query used by the
preflight), measure duplicate groups across all nine tables before scheduling the upgrade, record the counts, and
route any groups to R-03 reconciliation (repoint / void / reverse — never delete). Then rehearse `alembic upgrade head`
on that copy. This closes the plan's "fresh + copy" wording; the synthetic rewind covers the migration mechanics.

### Non-counted observations (no severity)

- **Committed tests inject duplicates only in the five ledger docs.** That is the only place duplicates can exist under
  a real legacy catalog (the four old constraints forbid them); the header-table branches of the preflight are still
  real code (I exercised them independently — §3.4, all nine named). No action.
- **Preflight visibility assumes the migration role owns the tables (RLS bypass).** In the repo/dev DB the migration
  role (`inventory`) owns all nine tables and `relforcerowsecurity = false`; the preflight sees every row. If a
  deployment used a non-owner, RLS-subject role, the `GROUP BY` could be tenant-filtered while `CREATE UNIQUE INDEX`
  sees all rows, so the failure would surface as a duplicate-key error instead of the clear preflight message (still
  transactional and safe). Keep `ALEMBIC_DATABASE_URL` on the DDL/owner role, as the existing chain already assumes.
- **Concurrency window.** There is no lock between the read-only preflight and index creation; a concurrent insert of
  a duplicate would make `CREATE UNIQUE INDEX` fail and roll back the migration. The handoff already recommends a
  maintenance window (`SLICE-1.md:167-168`); quiesce writers during upgrade.
- **`transfer_order` index vs. C-11 wording.** `GAP-REMEDIATION-PLAN.md:126` says "TO excluded until M-14"; I read
  that as excluding TO from *link-value validation* (its `posted_transaction_id` is never written), while
  `:94,:168-169,:253-254` explicitly ask for partial uniques on the **five** ledger docs (which include
  `transfer_order`). The index on a currently-always-NULL column is harmless and prevents a future shared txn; no
  writer/FK was touched (M-14 remains Phase 3).

---

## 2. Correctness against the plan

### 2.1 G-01 — four over-unique constraints replaced (exactly)

`0033_posted_link_uniqueness.py:46-56` defines the four replacements; `:161-181` drop only if the old constraint
exists (by name + `conrelid`) and `CREATE UNIQUE INDEX IF NOT EXISTS`. Metadata matches (same names, partial predicate):
`app/modules/costing/tables.py:389-397,457-464,808-815`, `app/modules/consigned/tables.py:160-167`.

| Table | Old constraint (gone) | Replacement index (verified in PG catalog) |
|---|---|---|
| `costing.cogs_adjustment` | `uq_cogs_adjustment_posted` `UNIQUE NULLS NOT DISTINCT` | `uq_cogs_adjustment_posted` partial unique `(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL` |
| `costing.landed_cost` | `uq_landed_posted` | `uq_landed_posted` (same shape) |
| `costing.cost_revaluation` | `uq_revaluation_posted` | `uq_revaluation_posted` (same shape) |
| `consigned.consignment_ownership_transfer` | `uq_consignment_transfer_posted` | `uq_consignment_transfer_posted` (same shape) |

Legacy-shape reproduction proved the bug existed and the fix removes it: at the rewound 0032 catalog a second
unposted `cogs_adjustment` row is rejected (`UniqueViolationError`) and a duplicate non-null `inventory_transfer` link
is accepted; at head both are inverted (multiple NULL docs allowed, duplicate non-null rejected).

### 2.2 I-02 — five ledger documents get partial uniques

`0033_posted_link_uniqueness.py:59-65`; metadata in `app/modules/inventory_ledger/tables.py:336-343,387-394,463-470,
510-519,557-565`.

| Table | Added partial unique index |
|---|---|
| `inventory_ledger.inventory_transfer` | `uq_inventory_transfer_posted_txn` |
| `inventory_ledger.transfer_order` | `uq_transfer_order_posted_txn` |
| `inventory_ledger.inventory_adjustment` | `uq_inventory_adjustment_posted_txn` |
| `inventory_ledger.inventory_worksheet` | `uq_inventory_worksheet_posted_txn` |
| `inventory_ledger.inventory_distribution` | `uq_inventory_distribution_posted_txn` |

All nine are `UNIQUE`, valid, btree, `(tenant_id, posted_transaction_id)`, `WHERE posted_transaction_id IS NOT NULL`,
not constraint-owned (fresh catalog query). No misnamed/missing/extra index; no existing posted-link index on these
tables was duplicated. `counts.inventory_count.uq_inventory_count_posted_txn` (0031) is unchanged in metadata and
catalog, before and after upgrade/downgrade/re-upgrade. The 10 remaining posted-carrying tables without any unique
guard are exactly the plan's "other unguarded families": `procurement` 6 (item_receipt, special_order_link,
vendor_bill, vendor_bill_variance, vendor_credit, vendor_return_authorization), `manufacturing` 3 (assembly_build,
assembly_unbuild, assembly_unbuild_component), `costing.cogs_adjustment_line` 1. (WMS's five plain unique indexes do
not use `NULLS NOT DISTINCT`, so they do not have the over-unique bug.)

### 2.3 No collateral index/constraint change

- Legacy 0032 → head schema diff (pg_dump, only the nine target objects differ): **constraints 2786 → 2782 (−4)**,
  **indexes 1686 → 1691 (+5: +9 created −4 constraint-owned indexes removed)**. Every changed line is one of the four
  removed old constraints or one of the nine new partial indexes; FKs untouched.
- Independent metadata check: for all nine tables, explicit Index names == installed non-constraint index names;
  unique-constraint names == installed `u` constraints; no `UniqueConstraint` on `posted_transaction_id` remains; no
  duplicate index names in metadata per schema or in the installed catalog. The coder's
  `test_metadata_leaves_existing_constraints_and_indexes_untouched` `EXPECTED_*` sets are complete (not narrowed).
- The coder's own `_unrelated_catalog_signature` comparison (`test_0033…py:458-473`) passed before/after failed
  preflight, after upgrade, after failed downgrade and after downgrade/re-upgrade.

### 2.4 Preflight

- **Before any DDL:** `_preflight_no_duplicate_links()` is the first statement of `upgrade()`
  (`0033…py:206-212`); it only SELECTs. `LINK_TABLES` is the 4 + 5 = 9 tables (`:68-70`); the query groups all rows
  with `posted_transaction_id IS NOT NULL` by `(tenant_id, posted_transaction_id)` (`:73-101`).
- **Clear failure, no deletion:** raises `RuntimeError` with `Posted-link preflight failed`, per-table
  `N duplicate link(s)` and up to 5 sample groups `tenant …, posted_transaction_id … has n rows`, plus
  "no DDL was executed" and explicit "without deleting documents" guidance (`:104-125`).
- **Failure leaves state untouched:** independently, with duplicates in all five ledger docs, `alembic upgrade head`
  exited non-zero, `alembic_version` stayed `0032_currency_global_writes`, the legacy constraints/indexes were
  unchanged, the full `pg_dump --schema-only` was byte-identical (after normalising pg_dump's random `\restrict`
  token), row counts were unchanged, and a retry after repointing the extra rows (UPDATE, not DELETE) succeeded.
- **All nine tables:** independent run dropped all nine target indexes at head, inserted one duplicate group in every
  table, stamped 0032 and ran upgrade. The error named **all nine** tables with `1 duplicate link(s)` / `has 2 rows`;
  **zero** target indexes had been recreated; version remained 0032; row counts unchanged.
- **Caveat/limitation:** inside `test_dirty…` the header-table branches are not forcibly triggered (legacy constraints
  make them impossible); §3.4 covers that gap independently.

### 2.5 Fresh vs dirty, idempotency

- **Fresh build (current metadata):** 0011/0027 compile the *current* metadata, so a fresh DB already has the nine
  partial indexes and none of the four old constraints at 0032; 0033's drops/creates are guarded no-ops
  (`:161-181,206-212`). Verified: `alembic upgrade 0032` fresh → nine partial indexes, no old constraints; then
  `upgrade head` → `23 passed`; and `test_0001_0002_0003.py` fresh `upgrade head → downgrade base → upgrade head`
  → 3 passed.
- **Legacy 0032:** catalog rewind produces the exact old shape; after duplicate resolution, upgrade drops the four
  constraints and creates nine indexes, preserves all rows and FKs (see §3.3).
- **Idempotent re-apply:** after head, `alembic stamp 0032_currency_global_writes` then `upgrade head` succeeded with
  an identical schema dump and identical target index set (constraints absent, `IF NOT EXISTS` no-ops). A re-run after
  an interrupted downgrade also cannot drop a constraint-owned index (`_restore_old_constraint`, `:184-203`).

### 2.6 Downgrade semantics (honest rollback)

- Preflight first (`:215-216`, `_preflight_downgrade_no_multiple_unposted` `:128-158`), scanning the four header
  tables for tenants with >1 unposted row. With two NULL rows per header table present, `alembic downgrade 0032`
  failed with `Posted-link downgrade preflight failed` naming all four tables, "No DDL was executed", version stayed
  0033, schema dump identical and row counts unchanged.
- After reducing to ≤1 unposted row per tenant, downgrade succeeded: four `UNIQUE NULLS NOT DISTINCT` constraints
  restored (constraint-owned non-partial indexes), five ledger indexes dropped, 0031 retained, no rows deleted, FKs
  intact; legacy behaviour (duplicate ledger links allowed; second unposted header row rejected) demonstrably
  returned. Re-upgrade then succeeded and restored the head catalog.
- The handoff's rollback caveat (`SLICE-1.md:79-86`) is accurate: restoring the old constraints can fail once the fix
  has allowed multiple unposted documents; the migration refuses and does not delete. No rollback lies found.

### 2.7 Metadata ↔ installed DDL

- Fresh DB catalog vs metadata: **0 discrepancies** across the nine tables (index name, uniqueness, predicate,
  columns, schema, validity, not constraint-owned). Old four constraint names absent from metadata and catalog.
  Import correctness: `Index`/`text` imported in all three table modules; `mk()` attaches the `Index` objects and
  0011/0027 compile them via `CreateIndex`; ruff passes.
- 0031 counts index is defined once in metadata and present in the catalog (and survives downgrade/re-upgrade).

### 2.8 FK preservation

- Independent catalog count: 393 FK constraints including inherited partition copies → **261 local FKs**
  (`conparentid = 0`) in the six core schemas. Expected model: 86 core tables, 43 migration-only FKs, 218 metadata +
  43 = 261 expected. **43/43** migration-only FKs present with matching child/target/columns/on-delete; **261/261**
  total. `tools/inventory_baseline.py` against the fresh head and against the dirty-path head both report
  `migration_only_fks: match 43`, `fk_totals: match 261`, `core_tables: 86/86`, `core_partitions: 54/54`,
  `alembic_version: match 0033`, probes 36 ok / 2 unavailable (`CNT-01`, `CNT-02`, snapshot columns still absent) /
  0 errors, indexes 701 total / 390 unique / 0 invalid. No FK on the nine tables changed.

### 2.9 Test quality

- The 21 no-DB tests are real: they assert metadata contents from the actual metadata objects (not from the migration
  constants), exact existing constraint/index sets, the 0031 index, migration-target equality, chain head and manifest
  registration. The two integration tests use the real catalog, the real baseline model, and real inserts/attempts;
  they are not tautological.
- The catalog rewind helper (`:476-491`) is sound: it removes exactly the nine new indexes and restores the four old
  `NULLS NOT DISTINCT` constraints; `_assert_legacy_catalog` then verifies the legacy shape (old constraints owned,
  non-partial; five ledger indexes absent; 0031 present). The dirty test then asserts the old shape before/after the
  failed preflight and that "unrelated" constraints/indexes are unchanged.
- With a disposable DB, both integration tests executed (`23 passed`); without one, the 2 integration tests skip with
  an explicit message (`21 passed, 2 skipped`). No silent skips when a DB is available. The integration cleanup drops
  its temporary DB (`inv_p2_0033_*`) in `finally`.
- Coverage gaps (not defects): committed tests do not assert cross-tenant allowance and do not inject duplicates in
  the four header tables; I verified both independently (§3.2, §3.4). They also do not test concurrent writes
  (maintenance-window caveat above).

### 2.10 Manifest / expected-head edits (minimal, no guard weakening)

- `design/feature-sets.json:51-52`: only appends `alembic:0033_posted_link_uniqueness` to FS-00's migration list.
- `design/parallel-plan.json:609-610`: only appends `0033_posted_link_uniqueness` to `PAR-00.migration_revisions`.
- `app/tests/migrations/test_0001_0002_0003.py:169,182`: only adds 0033 to the two expected-head sets.
- `app/tests/integration/platform_data/test_platform_schema_live.py:42`: only adds 0033 to the allowed-head set.
- `app/tests/unit/tools/test_inventory_baseline.py:877`: only updates `real_head.startswith("0032_")` → `"0033_"`.
- No assertion was relaxed or removed; no feature-set gate/dependency changed. `chain_guard --require-complete`
  (`OK`, 33 revisions, 0 errors/warnings), `tools/feature_sets.py validate` (OK, 16 sets, 0 warnings) and
  `tools/check_parallel_plan.py` (OK, `migrations=33`) all pass.

### 2.11 Hygiene

- `HEAD` is still `8058075`; index empty; no commit/push; no branch change. Actual slice changes are exactly the
  handoff list: 7 tracked files modified + 3 new files (`0033…py`, `test_0033…py`, `SLICE-1.md`) + the untracked
  baseline tool/test under Phase 0. File mtimes cluster at 15:59–16:04; no other files share that window.
- No writer/service/data-repair change from this slice: the slice-window code diffs are only the `Index`
  replacements and the new migration/tests. `inventory_ledger/documents.py` / `service.py` etc. carry earlier
  Phase 0/1 edits (mtimes 12:26–12:36), not edits in the 15:59–16:04 slice window. No Phase 3 activity.
- Only a disposable Postgres 17.12 container (`inv-p2rev-pg-8c1d`, 127.0.0.1:61411) was used; the coder's container
  was already removed; `inv-s0-gate` and other stacks were not touched; no production DB/credentials.
- Broad check for regressions from the new constraints: all unit + contract tests with a migrated DB → 1017 passed,
  1 skipped; full integration → 437 passed, 7 failed for unrelated pre-existing reasons (details §3.6). No failing
  test touches the nine tables or posted-link uniqueness.

---

## 3. Independent verification evidence

### 3.1 Environment (disposable only)

- `docker run -d --name inv-p2rev-pg-8c1d -e POSTGRES_USER=inventory -e POSTGRES_PASSWORD=… -e POSTGRES_DB=inventory -p 127.0.0.1:61411:5432 postgres:17-alpine`
  → PostgreSQL **17.12** (`postgres:17-alpine`). Role `inventory` owns the schema.
- Throwaway databases created and dropped by me: `inv_p2rev_fresh` (fresh head + behaviour), `inv_p2rev_dirty`
  (legacy rewind / preflight / downgrade / re-upgrade), `inv_p2rev_all9` (all-nine preflight), `inv_p2rev_delta`
  (legacy→head catalog diff), `inv_p2rev_itest` / `inv_p2rev_full` / `inv_p2rev_int_all` (test runs). Test helper
  DBs (`inv_p2_0033_*`, `inv_mig_*`) were dropped by their `finally` blocks.
- Commands used the required env: `TEST_DB_PROFILE=url`,
  `TEST_DATABASE_URL=postgresql+asyncpg://inventory:***@127.0.0.1:61411/<db>`, `ENV=test`; pytest always with
  `-o addopts=''`. Alembic used `DATABASE_URL`/`ALEMBIC_DATABASE_URL` pointing only at the throwaway DB.
- Container and all databases were removed on exit.

### 3.2 Fresh head (`alembic upgrade head` from empty DB)

- Catalog: `alembic_version = 0033_posted_link_uniqueness`; the four old `uq_*` constraints absent; exactly the nine
  expected partial unique indexes present (`indisunique=t, indisvalid=t, am=btree, conname=NULL, cols=tenant_id,
  posted_transaction_id, pred=(posted_transaction_id IS NOT NULL)`); `counts.uq_inventory_count_posted_txn` present;
  no other posted-link unique constraint on any of the nine; 10 remaining posted-carrying tables unguarded (expected).
- No duplicate index name across non-system schemas; metadata explicit index/unique-constraint sets equal catalog.
- Behaviour on every table (asyncpg, tenant A = SYSTEM + a new tenant B): two NULL docs per tenant allowed and a
  third unposted row not needed; duplicate non-null `(tenant, posted_transaction_id)` rejected with
  `UniqueViolationError` on all nine; the same transaction id accepted for tenant B on all nine (tenant-scoped).
  Result: `FAILURES: 0`, 6 rows per table preserved.
- `tools/inventory_baseline.py --no-row-counts` on this DB: `alembic match`; core tables 86/86; partitions 54/54;
  migration-only FKs 43/43 (0 missing, 0 definition mismatch); FK totals 261/261; probes 36 ok, 2 unavailable
  (`CNT-01`, `CNT-02`), 0 errors; indexes 701 total / 390 unique / 0 invalid. (For contrast, a full-schema read-only
  probe on the synthetic dirty-head DB flags one `FISC-05` row — `costing.landed_cost.fiscal_period_id IS NULL` on the
  landed-cost fixture row I inserted; that is fixture noise from M-23/Phase 3, not a 0033 effect or the clean
  baseline.)

### 3.3 Dirty 0032 scenario (independent script, not the coder's helpers)

1. Fresh 0032 build; rewind: drop 9 target indexes, add 4 old `UNIQUE NULLS NOT DISTINCT` constraints → legacy shape
   verified (4 constraints, 4 constraint-owned non-partial indexes, 5 ledger indexes absent, 0031 present).
   Reproduced the legacy bug: second unposted `cogs_adjustment` rejected; duplicate non-null `inventory_transfer`
   accepted.
2. Seeded one posted duplicate pair in each of the five ledger docs, and one unposted header doc per header table.
3. `alembic upgrade head` failed (`Posted-link preflight failed`); message named all five `inventory_ledger.*` tables
   with `1 duplicate link(s)` / `has 2 rows`, said no DDL was executed and not to delete documents.
   Version **stayed 0032**; old constraints and index set unchanged; **full schema dump identical**; row counts
   unchanged.
4. Repointed the extra duplicate rows with `UPDATE` (no rows deleted); `upgrade head` succeeded → version 0033, 9
   partial unique indexes, 4 old constraints gone, 0031 present, all row counts preserved, all 43/261 FKs preserved.
5. Added a second unposted row per header table → `downgrade 0032` failed with
   `Posted-link downgrade preflight failed` naming all four header tables, no DDL, version stayed 0033, schema dump
   identical, counts unchanged.
6. Removed the extra unposted header rows to one/tenant → downgrade succeeded: version 0032, 4 `NULLS NOT DISTINCT`
   constraints restored, five ledger indexes removed, 0031 retained, no rows deleted, legacy behaviour returned
   (duplicate ledger link accepted; second unposted `landed_cost` rejected).
7. `upgrade head` succeeded again → head catalog restored. Then `stamp 0032` → `upgrade head` re-applied 0033 on an
   already-head catalog with **identical schema dump** (idempotent).
- Extra check: legacy 0032 → head schema diff has only the nine target objects (constraints −4, indexes +5); no FK or
  other constraint/index changed.

### 3.4 All-nine preflight (independent)

Fresh head DB → drop all nine target indexes → insert one duplicate non-null group in **each** of the nine tables →
`alembic stamp 0032` → `upgrade head`. Result: exit non-zero, `Posted-link preflight failed`, **all nine** tables named
with `1 duplicate link(s)` and 9 sample `has 2 rows` lines; version stayed 0032; **0** of the nine indexes recreated;
row counts unchanged. This covers the four header tables' preflight branch that the committed tests cannot reach.

### 3.5 Metadata / FK / baseline independent checks

- Metadata-vs-catalog script: 0 problems (posted indexes, no posted unique constraints, 0031 metadata, full index and
  unique-constraint name equality, no duplicate names).
- Independent FK SQL: 261 local FKs (`conparentid=0`; 393 including inherited partition copies) in the six core
  schemas; all 43 migration-only FK names installed with matching target/columns/on-delete; 16 local FKs on the nine
  target tables unchanged.

### 3.6 Test and validator runs (with disposable DB unless stated)

| Command (pytest always `-o addopts=''`) | Result |
|---|---|
| `python -m pytest app/tests/migrations/test_0033_posted_link_uniqueness.py -q` (no DB env) | **21 passed, 2 skipped** (integration skipped with explicit message) |
| same with `TEST_DB_PROFILE=url … ENV=test` (DB) | **23 passed** in 21.70 s (both integration tests executed) |
| `python -m pytest app/tests/migrations/test_0001_0002_0003.py -q` (DB) | **3 passed** in 17.33 s (fresh head → downgrade base → re-upgrade) |
| `python -m pytest app/tests/unit/tools/test_inventory_baseline.py -q` | **90 passed** |
| `app/tests/unit/tools/test_inventory_baseline_integration.py` + `app/tests/integration/platform_data/test_platform_schema_live.py` (DB) | **5 passed** |
| `app/tests/unit/{costing,consigned,inventory_ledger,counts}` | **53 passed** |
| `app/tests/integration/{costing,consigned,inventory_ledger,counts}` (DB) | **82 passed** in 30.80 s |
| `app/tests/unit app/tests/contracts` (with migrated DB; 1630-test collection overall) | **1017 passed, 1 skipped** in 135.13 s |
| `app/tests/integration` (fresh migrated DB) | **437 passed, 7 failed** in 345.17 s — see below |
| `python -m app.migrations.chain_guard --require-complete` | **OK**, 33 revisions, 0 errors/warnings |
| `python tools/feature_sets.py validate` | **VALIDATE OK**, 16 feature sets, 0 warnings |
| `python tools/check_parallel_plan.py` | **OK**, `migrations=33` |
| `ruff check` on migration, 3 metadata modules, new test, edited tests | **All checks passed** |

- The first no-DB attempt of the full `unit+contracts` run had 39 failures because these "unit" tests need a live DB
  (`relation "platform.tenant" does not exist` on the localhost default); rerun with a migrated throwaway DB was
  **1017 passed, 1 skipped** — not a slice regression.
- Full-integration 7 failures are **unrelated to 0033**: `platform_admin/test_platform_admin_api.py:190` and
  `platform_artifacts/test_attachments_api.py:184` and `platform_boundary/test_finance_reference.py:182,206` and
  `platform_boundary/test_outbox_jobs.py:116,201` are `assert 400 == 422` error-code expectation mismatches;
  `reporting/test_available_to_build_passthrough.py::test_v21_projects_latest_fs09_atb_event` fails with
  `no partition of relation "outbox_event" found for row` for `occurred_at = 2026-10-22`. None involves the nine
  tables, posted-link indexes, or any slice-changed file. They were reproducible on rerun against the same DB.
- Handoff numbers reproduced: 23 / 3 / 90 / 5 / 53 / 82; chain 33 revisions; baseline 43/43, 261/261, 701/390/0;
  probes 36 ok / 2 unavailable. Handoff claims are accurate.

### 3.7 What I did not verify (limits of this review)

No restored real 0032 data copy, no production data/prevalence, no non-owner/RLS-subject migration role, no concurrent
writer race, no autogenerate `alembic check` across the rest of the schema (metadata↔installed drift outside the nine
tables is Phase 2 remaining work), no C-01/C-02a/C-14/C-16 fixture checks, no other uniqueness families, no runtime
writer flows beyond the affected test suites. Static/source inspection covered migration, metadata, tests and
manifests; `design/feature-sets.json`/`parallel-plan.json` were validated by their tools.

---

## 4. Coverage table

| Area | Checked? | Evidence / note |
|---|---|---|
| 4 over-unique constraints removed and replaced (names, columns, predicate) | **Yes** | §3.2/§3.3 catalog; migration `:46-56,206-212`; metadata lines §2.1 |
| 5 ledger docs partial uniques; no missing/extra | **Yes** | §3.2 catalog; metadata §2.2; only the expected 9 posted indexes |
| 0031 counts partial unique retained | **Yes** | metadata test, fresh/downgrade/re-upgrade catalog |
| Other constraints/indexes untouched; no index-name collisions | **Yes** | exact metadata sets; legacy→head dump diff; catalog duplicate-name query; coder's unrelated-signature test |
| Preflight before any DDL; all 9 tables; clear failure; no data deletion | **Yes** | code order `:206-212`; independent 5-ledger + all-9 runs; pg_dump identity; row counts |
| Failure leaves Alembic version and catalog untouched | **Yes** | version 0032; schema dump identical; legacy shape asserted |
| Fresh upgrade from base to head | **Yes** | fresh DB + `test_0001_0002_0003.py` (3 passed) |
| 0032 → head upgrade (legacy catalog) | **Yes (simulated catalog)** | rewind + dirty script; **real data copy: No** → MINOR-2 |
| Idempotent upgrade re-apply; interrupted-downgrade guard | **Yes** | `stamp 0032`→upgrade identical dump; `_restore_old_constraint` logic + downgrade re-run reasoning |
| Downgrade: preflight on multiple NULL docs; restores 4 NULLS NOT DISTINCT; drops 9; no delete; re-upgrade works | **Yes** | §3.3 steps 5–7; version/catalog/data checks |
| Metadata matches installed DDL; imports correct; schema names | **Yes** | metadata-vs-catalog 0 problems; fresh migration compile; ruff |
| 43 migration-only FKs / 261 total preserved | **Yes** | independent SQL + baseline tool fresh & dirty head; coder's assertions at legacy/head/downgrade |
| New tests are real; not silently skipped | **Yes** | 23 passed with DB; 21+2 skipped without; read of helpers/rewind |
| Manifest/expected-head edits only; guards intact | **Yes** | §2.10; validators pass |
| Hygiene: no unrelated/Phase-3 writer changes; no commit; no prod DB | **Yes** | diff/mtimes; HEAD 8058075; only disposable container |
| Real 0032 data copy / duplicate prevalence / R-03 dirty data | **No** | no copy/credentials; MINOR-2 / Phase 3 R-03 |
| Other posted-link uniqueness families (6 procurement, 3 manufacturing, costing line) | **No (out of slice)** | 10 unguarded tables listed §2.2; Phase 2 remaining |
| Metadata↔installed drift outside the 9 tables; expected-schema/oracle gate | **No (out of slice)** | Phase 2 remaining |
| C-01, C-02a, C-14 orphan, C-16 partition-bound fixtures | **No (out of slice)** | Phase 2 exit items |
| Snapshot fields, line check, status CHECKs, doc numbers, source links, partitions, immutability triggers | **No (out of slice)** | Phase 2 remaining; immutability only after Phase 3 repair |
| Posted-link FKs; transfer/writer link values; M-14 stage links; revaluation/COGS/landed posting | **No (out of slice)** | no `posted_transaction_id` FK added; no writer changed; Phase 3 |
| Non-owner/RLS-subject migration role; concurrent-writer race | **No** | assumptions noted §1; owner role + maintenance window |

---

## 5. Phase 2 remaining and continuation recommendation

**This slice is complete for its workstream, but it does not close Phase 2.** The plan's exit
(`GAP-REMEDIATION-PLAN.md:264-267`) also requires: installed expected schema/FKs match (partly shown for this
migration only), C-01, C-02a, C-14 orphans and C-16 partition bounds on fixtures, schema/metadata tests green, plus
Phase 2 steps 1, 2, 4, 5 (one DDL source/installed oracle and drift fixes; data-cleanup mechanics; fields/constraints;
partitions) and all other unguarded uniqueness families. The coder's "What remains" list
(`SLICE-1.md:146-161`) is honest and matches what I found; the only things it could be clearer about are MINOR-1
(the register/docstring) and MINOR-2 (real-copy prevalence).

**Recommendation: accept slice 1 (PASS WITH MINOR), then continue Phase 2 in this order:**

1. **Pre-deployment data check (blocks only production use, not merge):** run the read-only duplicate-link measurement
   on a restored 0032 copy for all nine tables (same `GROUP BY tenant_id, posted_transaction_id … HAVING count(*) >
   1`), record counts and route any duplicate groups to R-03 reconciliation (repoint or void/reverse with audit
   history; never delete). Rehearse `alembic upgrade head` on that copy. This turns the plan's "fresh + copy" exit
   wording into evidence and covers MINOR-2.
2. **Other uniqueness families (Phase 2 step 3 remainder):** 10 unguarded posted-carrying tables — 6 procurement
   (`item_receipt`, `special_order_link`, `vendor_bill`, `vendor_bill_variance`, `vendor_credit`,
   `vendor_return_authorization`), 3 manufacturing (`assembly_build`, `assembly_unbuild`,
   `assembly_unbuild_component`), 1 `costing.cogs_adjustment_line` — plus the allocation PK/active-source rule after
   the writer shape decision. Measure duplicates first; use the same guarded partial-unique pattern where the link
   should be unique. WMS's five plain uniques are not over-unique and need no replacement.
3. **Installed oracle/snapshot gate and metadata drift** beyond these nine tables (Phase 2 step 1/6); then the
   fixture gates C-01, C-02a, C-14 and C-16 and the existing invariant tests audit (G-16).
4. **Fields/constraints (Phase 2 step 4):** snapshot `uom_id`/`qty_class` target columns, worksheet UoM/ownership, doc
   numbers/source links, line check (value-only exception), status CHECKs, count tautology; immutability triggers
   only after Phase 3 status/link repairs; default partitions + maintenance for the three partitioned parents
   (step 5).
5. **Deferrals stay deferred:** no posted-link FK until writers/source links are repaired (M-04/R-03); no M-14
   transfer-order stage-link work here; revaluation/COGS/landed posting remains Phase 3; dirty-data cleanup remains
   R-03 review, not part of this migration.
6. **Bookkeeping (MINOR-1):** add the M17/0033 row to `design/DATA-MODEL.md` §21.1 and update the package docstring;
   leave historical Phase 0 baselines untouched.

**Bottom line:** migration 0033, the nine metadata definitions and the accompanying tests are correct and safe to
merge as Phase 2 slice 1. No mandatory fixes; 0 BLOCKER / 0 MAJOR / 2 MINOR. Do not claim Phase 2 exit or C-11
"posted links valid" from this slice alone — only the uniqueness/structural piece is done; link-value validation,
dirty data, FKs and the remaining Phase 2/3 work are still open.
