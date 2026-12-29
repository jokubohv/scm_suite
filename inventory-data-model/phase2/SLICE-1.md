# Phase 2 Slice 1 — posted-transaction link uniqueness (G-01 / G-05 / I-02 / C-11)

**Status:** implemented and verified on a disposable Postgres 17 database (not committed; no production
DB/credentials touched). This slice is the **posted-link uniqueness blocker only** — see "What remains
in Phase 2" for the rest of the phase.

**Base:** `main` @ `8058075` with Phase 0/1 working-tree changes left untouched.
**Migration:** `0033_posted_link_uniqueness`, revises `0032_currency_global_writes` (now the single head).

## 1. Scope and files changed

| Path | Change |
|---|---|
| `app/migrations/versions/0033_posted_link_uniqueness.py` | **New** guarded/idempotent migration + preflight |
| `app/modules/costing/tables.py` | 3 `UNIQUE NULLS NOT DISTINCT` constraints replaced by partial unique `Index` definitions (`cogs_adjustment`, `landed_cost`, `cost_revaluation`) |
| `app/modules/consigned/tables.py` | 1 constraint replaced by partial unique index (`consignment_ownership_transfer`) |
| `app/modules/inventory_ledger/tables.py` | 5 new partial unique posted-link indexes (`inventory_transfer`, `transfer_order`, `inventory_adjustment`, `inventory_worksheet`, `inventory_distribution`) |
| `app/tests/migrations/test_0033_posted_link_uniqueness.py` | **New** metadata/chain tests + disposable-Postgres integration tests |
| `app/tests/migrations/test_0001_0002_0003.py` | Expected-head sets include `0033_posted_link_uniqueness` |
| `app/tests/integration/platform_data/test_platform_schema_live.py` | Expected-head set includes `0033_posted_link_uniqueness` |
| `app/tests/unit/tools/test_inventory_baseline.py` | Repo-head assertion updated `0032_` → `0033_` (the Phase 0 baseline test otherwise fails once head moves) |
| `design/feature-sets.json` | Lead-approved: append `alembic:0033_posted_link_uniqueness` to FS-00's migration list |
| `design/parallel-plan.json` | Lead-approved: append `0033_posted_link_uniqueness` to `PAR-00.migration_revisions` |
| `inventory-data-model/phase2/SLICE-1.md` | This handoff |

No writer/data-repair code, no other modules/contracts, no Phase 0/1 files, no commit/push.

## 2. Migration 0033 content

### 2.1 Index names and definitions

All nine indexes are `UNIQUE ... (tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL`.

| Schema.table | Old constraint dropped | Partial unique index |
|---|---|---|
| `costing.cogs_adjustment` | `uq_cogs_adjustment_posted` | `uq_cogs_adjustment_posted` |
| `costing.landed_cost` | `uq_landed_posted` | `uq_landed_posted` |
| `costing.cost_revaluation` | `uq_revaluation_posted` | `uq_revaluation_posted` |
| `consigned.consignment_ownership_transfer` | `uq_consignment_transfer_posted` | `uq_consignment_transfer_posted` |
| `inventory_ledger.inventory_transfer` | — (none existed) | `uq_inventory_transfer_posted_txn` |
| `inventory_ledger.transfer_order` | — | `uq_transfer_order_posted_txn` |
| `inventory_ledger.inventory_adjustment` | — | `uq_inventory_adjustment_posted_txn` |
| `inventory_ledger.inventory_worksheet` | — | `uq_inventory_worksheet_posted_txn` |
| `inventory_ledger.inventory_distribution` | — | `uq_inventory_distribution_posted_txn` |

The four replacement indexes reuse the old constraint names (PostgreSQL frees a constraint-owned index
name when the constraint is dropped); no schema-wide name collision exists. The counts
`uq_inventory_count_posted_txn` partial unique index from 0031 is untouched and asserted in metadata and
catalog tests.

### 2.2 Preflight (before any DDL)

`upgrade()` first scans **all nine** tables in one query each for
`GROUP BY tenant_id, posted_transaction_id HAVING count(*) > 1` where
`posted_transaction_id IS NOT NULL`. If any group exists it raises `RuntimeError` **before any DDL**, with:

* a per-table line `- schema.table: N duplicate link(s); e.g. tenant <id>, posted_transaction_id <id> has <n> rows`
  (up to 5 sample groups per table), and
* remediation guidance: reconcile the duplicate (repoint, or void/reverse the extra document with audit
  history) — **do not delete documents** — then re-run `alembic upgrade head`.

No rows are deleted or rewritten. The failure leaves `alembic_version` at 0032 and the catalog unchanged
(verified in the dirty-path integration test; Alembic's transaction rolls back).

### 2.3 Guarded / idempotent upgrade and downgrade

* **Fresh DB from current metadata:** migrations 0011/0013/0027 compile the *current* `tables.py`, so a
  fresh build already has the nine partial indexes and never creates the four old constraints. 0033
  checks `pg_constraint` (by name + `conrelid`), finds nothing to drop, and `CREATE UNIQUE INDEX IF NOT
  EXISTS` is a no-op.
* **Existing 0032 DB:** the four old constraints exist and are `ALTER TABLE ... DROP CONSTRAINT`'d after
  the `pg_constraint` check; then all nine indexes are created (or left in place if already present).
* **Downgrade:** preflights the four header tables; restores the four
  `UNIQUE NULLS NOT DISTINCT (tenant_id, posted_transaction_id)` constraints via `pg_constraint`-guarded
  `ADD CONSTRAINT`; drops the nine indexes with `DROP INDEX IF EXISTS`. The old constraint is only added
  when absent, and the index is only dropped when the constraint is absent, so a re-run does not try to
  drop a constraint-owned index.

### 2.4 Rollback caveat

Restoring the four old `NULLS NOT DISTINCT` constraints requires **at most one unposted (NULL) row per
tenant** in each of the four header tables. That is the exact state the bug fix permits, so rollback can
fail after documents were created. **Same caveat as 0031**, with a clearer guard: `downgrade()` preflights
per-tenant NULL counts in the four header tables and raises `Posted-link downgrade preflight failed` with
table/tenant counts **before any DDL**. It never deletes documents; reconcile (void/cancel with audit
history) and retry, or stay at 0033. The five ledger indexes can always be dropped safely.

### 2.5 Metadata

`app/modules/{costing,consigned,inventory_ledger}/tables.py` now define the nine partial unique
`Index(..., unique=True, postgresql_where=text("posted_transaction_id IS NOT NULL"))` objects and carry no
`UniqueConstraint` on `posted_transaction_id`. Existing unique constraints, checks, FKs, and indexes on
those tables are unchanged (exact sets asserted in `test_metadata_leaves_existing_constraints_and_indexes_untouched`).

## 3. Tests and results

New tests: `app/tests/migrations/test_0033_posted_link_uniqueness.py` (21 no-DB tests + 2 `integration` tests).

* **Metadata:** for each of the 9 tables — exactly one partial unique index on the posted link, correct
  columns/predicate, `unique=True`, no `UNIQUE` constraint on `posted_transaction_id`, and exact existing
  unique-constraint/index-name sets preserved; counts 0031 index still present; migration constants match
  metadata; 0033 revises 0032 and is registered in the chain/manifest.
* **Fresh integration (`test_fresh_0032_to_head_upgrade_catalog_fks_and_behavior`):** upgrade 0032 (fresh
  build already has the new metadata shape), upgrade head; catalog assertions (old 4 constraints gone, 9
  indexes unique/valid/btree with correct columns + predicate, counts 0031 index intact, 43 migration-only
  FKs matched by name/definition and 261 total via the Phase 0 baseline model); behavior — two unposted
  (NULL) rows allowed in **each** of the 9 tables, duplicate non-null posted link rejected in each.
* **Dirty integration (`test_dirty_0032_upgrade_preflight_downgrade_and_reupgrade`):** upgrade 0032 then
  rewind the throwaway catalog to a genuine pre-fix 0032 shape (drop 9 indexes, add the 4 old
  `NULLS NOT DISTINCT` constraints); insert duplicate non-null links in all 5 ledger docs; upgrade head
  **fails preflight** naming all 5 tables/counts with no DDL, no version bump and unchanged unrelated
  catalog; delete the duplicate rows, upgrade succeeds; behavior checks; downgrade **fails the rollback
  preflight** while two unposted rows exist in the 4 header tables (no DDL, still 0033); remove the extra
  unposted rows, downgrade restores the old constraints/index state and 43 FKs; re-upgrade succeeds.

Because a fresh 0032 build compiles current metadata (already new shape), the dirty test's rewind is how
the pre-fix installed catalog is faithfully simulated.

Commands and results (disposable Postgres 17; `TEST_DB_PROFILE=url`):

| Command | Result |
|---|---|
| `pytest app/tests/migrations/test_0033_posted_link_uniqueness.py -o addopts='' -q` | **23 passed** (21 unit + 2 integration) |
| `pytest app/tests/migrations/test_0001_0002_0003.py -o addopts='' -q` | **3 passed** (fresh `upgrade head` → `downgrade base` → re-upgrade) |
| `pytest app/tests/unit/tools/test_inventory_baseline.py -o addopts='' -q` | **90 passed** |
| `pytest app/tests/unit/tools/test_inventory_baseline_integration.py app/tests/integration/platform_data/test_platform_schema_live.py -o addopts='' -q` (baseline DB) | **5 passed** |
| `pytest app/tests/unit/{costing,consigned,inventory_ledger,counts} -o addopts='' -q` | **53 passed** |
| `pytest app/tests/integration/{costing,inventory_ledger,counts,consigned} -o addopts='' -q` (disposable migrated DB) | **82 passed** |
| `python -m app.migrations.chain_guard --json` | `ok=true`, 33 revisions, tail `0032_currency_global_writes`, `0033_posted_link_uniqueness`, 0 errors |
| `python tools/feature_sets.py validate` | OK: 16 feature sets, 0 warnings |
| `python tools/check_parallel_plan.py` | OK, `migrations=33` |
| `ruff check` on migration, 3 metadata modules, new test, edited tests | All checks passed |

### Disposable database evidence

* Container `inv-p2-slice1-pg-787acadc` (`postgres:17-alpine`), unique name/port `127.0.0.1:55433`,
  created and removed for this run; `inv-s0-gate` and other project stacks were not touched.
* `tools/inventory_baseline.py` against `inv_p2_slice1_baseline` upgraded to head (before cleanup):
  * alembic installed `0033_posted_link_uniqueness` == repo head → `match`
  * core tables 86/86; core partitions 54/54 (`match`)
  * migration-only FKs **43/43 match** (0 missing, 0 definition mismatches); FK totals **261/261**
  * probes: 36 ok, 2 unavailable (`CNT-01`, `CNT-02` — snapshot columns are Phase 2/3 work), 0 errors;
    installed indexes: 701 total / 390 unique / 0 invalid.
  * Raw report was written to `/tmp/p2_slice1_baseline_head.json` for this run; not committed.

## 4. What remains in Phase 2 (not this slice)

* Other unguarded uniqueness families (procurement, manufacturing, costing lines, allocation
  PK/active-source rule) and any allocation/writer-shape decisions.
* Metadata↔installed drift beyond this migration, installed-catalog oracle/snapshot gate, and the
  expected-schema test gates (C-01, C-02a, C-14, C-16) on fixtures.
* Dirty-data cleanup: if real data contains duplicate non-null posted links, 0033 preflight will name
  them; those rows need R-03 review/reconciliation (repoint or void/reverse) before the migration can
  run. No data was inspected or changed here.
* Fields/constraints: snapshot `uom_id`/`qty_class`, worksheet UoM/ownership, doc numbers/source links,
  line check with value-only exception, status CHECKs, count tautology, immutability triggers after repair.
* Partitions: default partitions + maintenance for the three partitioned parents.
* No `posted_transaction_id` FK was added, and no posted-link writers were changed. `transfer_order`
  still never writes `posted_transaction_id` (M-14 — excluded until transfer stage links are designed).
* `design/DATA-MODEL.md` §21.1 migration table was **not** edited (no chain/test requires it under the
  lead's instruction); a bookkeeping row for M17/0033 can be added by the lead if desired.

## 5. Blockers / limitations

* None blocking this slice. Manifest/chain registration was approved by the lead and done only in
  `design/feature-sets.json` + `design/parallel-plan.json`.
* The preflight does a grouped scan of the nine tables before DDL; on large production tables schedule it
  in a maintenance window. It is read-only and makes no changes on failure.
* Behavior integration tests need a throwaway DB where the test role can `CREATE DATABASE` and is table
  owner/superuser (RLS bypass on the fresh throwaway DB); they skip gracefully when Postgres is missing.
* No production DB, credentials, commit, push, or Phase 3 writer/data repair.

---

## 5. Lead integration — independent review 08

Independent reviewer `phase2-reviewer` (report: [../verification/08-phase2-slice1-review.md](../verification/08-phase2-slice1-review.md)) returned **PASS WITH MINOR — 0 BLOCKER / 0 MAJOR / 2 MINOR**. It independently reproduced the catalog changes, behavior on all nine tables, preflight fail-before-DDL, downgrade/re-upgrade, 43/43 migration-only + 261/261 local FKs, and the test results on its own disposable Postgres.

- **MINOR-1 fixed by lead:** added M17/`0033_posted_link_uniqueness` row to `design/DATA-MODEL.md` §21.1 and updated `app/migrations/__init__.py` docstring; current-head references in README/INVENTORY/HEADLESS-READINESS/PHASE0-1-STATUS updated; `phase0/BASELINE.md` now marked as the historical 0032 snapshot. `phase0/audit.before.json` was not rewritten.
- **MINOR-2 (pre-deployment, not code):** the dirty path is a faithful **catalog rewind on a fresh 0032 build**, not an upgrade from a restored 0032 data copy. Before deploying on real data: run the read-only duplicate-link measurement on a restored 0032 copy across all nine tables, route any duplicate groups to R-03 reconciliation (repoint/void/reverse — never delete), record counts, then rehearse `alembic upgrade head` on that copy. Real duplicate prevalence remains unverified (no target DB access).
- **Observation (not severity):** the preflight assumes the migration role owns the nine tables (RLS bypass), as the existing chain does; keep `ALEMBIC_DATABASE_URL` on the DDL/owner role.

**Accepted as Phase 2 slice 1 with 0 mandatory fixes.** Phase 2 exit is NOT met: remaining work is listed in [PHASE2-STATUS.md](PHASE2-STATUS.md).
