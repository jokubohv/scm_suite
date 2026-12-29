# Phase 2 Slice 2 — remaining one-to-one posted-link uniqueness (0034)

**Status:** implemented and verified on a disposable Postgres 17 database (not committed; no production
DB/credentials touched; no writer/data repair). **Pending independent review.** This is the remaining
posted-link uniqueness workstream (I-02 / C-11); it does not close Phase 2.

**Base:** `main` @ `8058075` + uncommitted Phase 0/1/2 slice-1 working tree.
**Migration:** `0034_posted_link_headers`, revises `0033_posted_link_uniqueness` (now the single head).
**Note on the revision id:** the first name tried, `0034_posted_link_uniqueness_headers` (35 chars), failed
when Alembic updated `public.alembic_version.version_num` (`varchar(32)` →
`StringDataRightTruncationError`). The final id `0034_posted_link_headers` is 24 chars; the chain test now
asserts `len(HEAD_REVISION) <= 32`.

## 1. Scope and files changed

| Path | Change |
|---|---|
| `app/migrations/versions/0034_posted_link_headers.py` | **New** guarded/idempotent migration + preflight over 8 tables |
| `app/modules/procurement/tables.py` | 6 new partial unique posted-link indexes (`item_receipt`, `vendor_bill`, `vendor_bill_variance`, `vendor_credit`, `vendor_return_authorization`, `special_order_link`); comment on excluded variance/other columns |
| `app/modules/manufacturing/tables.py` | 2 new partial unique posted-link indexes (`assembly_build`, `assembly_unbuild`); exclusion comment on `assembly_unbuild_component.posted_transaction_id` |
| `app/modules/costing/tables.py` | **comment only** on `cogs_adjustment_line.posted_transaction_id` (excluded; no DDL/metadata behavior change) |
| `app/tests/migrations/test_0034_posted_link_headers.py` | **New**: metadata/chain tests + fresh + catalog-rewind dirty integration tests |
| `app/tests/migrations/test_0033_posted_link_uniqueness.py` | Re-scoped the 0033 runtime tests from `upgrade head` to `upgrade 0033_posted_link_uniqueness` (0034 is now head); chain test no longer assumes 0033 is the final head; no assertion weakened |
| `app/tests/migrations/test_0001_0002_0003.py`, `app/tests/integration/platform_data/test_platform_schema_live.py` | Expected-head sets include `0034_posted_link_headers` |
| `app/tests/unit/tools/test_inventory_baseline.py` | Real-head prefix `0033_` → `0034_` |
| `design/DATA-MODEL.md` | **M18** row for `0034_posted_link_headers` in §21.1 |
| `design/feature-sets.json` | FS-00 migration list appends `alembic:0034_posted_link_headers` |
| `design/parallel-plan.json` | `PAR-00.migration_revisions` appends `0034_posted_link_headers` |
| `app/migrations/__init__.py` | Package docstring head range → `0034_posted_link_headers` (lead-approved) |
| `deployment/HEADLESS-READINESS.md` | 34 migrations / head `0034_posted_link_headers` |
| `inventory-data-model/README.md` | Head reference → 34 / `0034_posted_link_headers` after slices 1–2 |
| `inventory-data-model/PHASE0-1-STATUS.md` | Two historical-notes head references updated to include slices 1–2 / 34 / 0034 |
| `inventory-data-model/phase0/BASELINE.md` | Historical-snapshot note now mentions 0033 and 0034; baseline rows stay at 0032 (`audit.before.json` untouched) |
| `inventory-data-model/phase2/PHASE2-STATUS.md` | Slice 2 status + remaining list updated (pending review) |
| `inventory-data-model/phase2/SLICE-2.md` | This handoff |

`inventory-data-model/INVENTORY-DATA-MODEL.md` stays at its `8058075` / 32-revision baseline wording (not a
current-head reference). No other design/doc/contracts/module/writer edits.

## 2. Include / exclude decision (writer evidence)

Included **8** — each has **one posted transaction per row**:

| Schema.table | Index | Writer evidence (current tree) |
|---|---|---|
| `procurement.item_receipt` | `uq_item_receipt_posted_txn` | `post_receipt` (`procurement/service.py:2405`) posts one T-01 txn and `UPDATE ... posted_transaction_id` at `:2455` |
| `procurement.vendor_bill` | `uq_vendor_bill_posted_txn` | `post_bill` (`:3484`) creates at most one T-04 `post_vendor_bill` txn and sets the bill at `:3572` |
| `procurement.vendor_bill_variance` | `uq_vendor_bill_variance_posted_txn` | `post_bill` loops variance rows; each calls `post_variance` with idempotency key `bill-variance:{variance_id}` (`:3548-3552`) and stamps **that row** with its own T-06 txn (`:3555`); no writer shares one txn across variance rows. **Included per lead decision**; this depends on the current per-row variance writer. |
| `procurement.vendor_credit` | `uq_vendor_credit_posted_txn` | `post_credit` (`:3802`) creates at most one T-05 txn and sets the credit at `:3842` |
| `procurement.vendor_return_authorization` | `uq_vendor_return_authorization_posted_txn` | `ship_return` (`:3981`) creates one T-03 txn and sets the return header at `:4056` |
| `procurement.special_order_link` | `uq_special_order_link_posted_txn` | `fulfil_dropship` (`:4228`) is a top-level link (no child lines), requires `status='OPEN'`, posts one T-28 txn and sets the link at `:4266` |
| `manufacturing.assembly_build` | `uq_assembly_build_posted_txn` | `post_build` (`manufacturing/service.py:1961`) posts one T-15 txn and sets the header at `:1997-1999` |
| `manufacturing.assembly_unbuild` | `uq_assembly_unbuild_posted_txn` | `post_unbuild` (`:2176`) posts one T-16 txn and sets the header at `:2229-2231` |

Excluded **2** — multi-row child tables; **no unique index added** (the parent header is guarded):

* `manufacturing.assembly_unbuild_component` — child of `assembly_unbuild`. No writer sets its
  `posted_transaction_id` today: the component insert at `manufacturing/service.py:2133` omits the column
  and nothing updates it. When a writer does, several component rows of one unbuild may legitimately carry
  the parent T-16 transaction, so a unique index would be misleading/premature. It keeps its existing
  **non-unique** `ix_assembly_unbuild_component_posted`.
* `costing.cogs_adjustment_line` — child of `cogs_adjustment`. No writer sets its `posted_transaction_id`
  today (`costing/repository.py:559` inserts lines without it; COGS post at `costing/service.py:814`
  currently sets only the header link to `None`). Several lines of one COGS adjustment may legitimately
  share the adjustment's eventual T-25 transaction; the parent header is guarded since 0033.

WMS's five plain (non-`NULLS NOT DISTINCT`) unique constraints are not over-unique and were not touched.
0033's nine tables are untouched and are **not** in 0034's preflight or target list (unit test asserts the
two target sets are disjoint and cover all 10 remaining tables exactly once).

## 3. Migration 0034 behaviour

* **Upgrade preflight (before any DDL):** scans only the 8 included tables for duplicate non-null
  `(tenant_id, posted_transaction_id)` groups; raises
  `Posted-link preflight failed (0034 header tables): ...` naming each affected table, duplicate-group
  count and up to 5 tenant/txn/row-count examples, with the same "repoint or void/reverse; do not delete;
  re-run `alembic upgrade head`" guidance and "no DDL was executed". `alembic_version` stays 0033 and the
  catalog is unchanged on failure (verified).
* **Guarded/idempotent:** fresh DBs already get the 8 indexes from 0017/0020 compiling current metadata
  (0034 is a `CREATE UNIQUE INDEX IF NOT EXISTS` no-op); an existing 0033 DB gets all 8 created.
* **Downgrade:** drops the 8 indexes with `DROP INDEX IF EXISTS` only. No constraint existed before 0034
  and none is restored, so there is **no downgrade data guard/preflight**: rollback cannot fail on data and
  deletes no rows. Verified with multiple unposted rows present and row counts unchanged.
* **No deletes / no data change.** Duplicate non-null links are an R-03 data finding; preflight stops and
  names them.

Index definition for all 8: `UNIQUE (tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT
NULL` (btree, standalone index, not constraint-owned), matching the metadata `Index(..., unique=True,
postgresql_where=text("posted_transaction_id IS NOT NULL"))` definitions.

## 4. Tests and results

New: `app/tests/migrations/test_0034_posted_link_headers.py` — 21 no-DB tests + 2 disposable-Postgres
`integration` tests.

* **Metadata:** for each of the 8 targets — exactly one partial unique index on the posted link with the
  expected name, columns and predicate, no `UNIQUE` constraint on `posted_transaction_id`, and exact
  existing unique-constraint/index-name sets preserved. Excluded tables asserted to have **no** unique
  posted index, keep their existing indexes (component's non-unique `ix_assembly_unbuild_component_posted`),
  and preserve exact unique/constraint/index sets. 0033's nine metadata indexes remain. Migration
  `TARGET_TABLES` equals the expected 8, is disjoint from 0033's `LINK_TABLES`, and
  targets ∪ excluded = the 10 previously unguarded tables.
* **Chain/design:** 0034 revises 0033; head length ≤ 32; `chain_guard` OK (34 revisions); 0034 is in
  `feature-sets.json`, `parallel-plan.json` and the `M18` row of `design/DATA-MODEL.md`.
* **Fresh integration:** upgrade `0033_posted_link_uniqueness` (fresh build already has the 8 target
  indexes from current metadata), then upgrade head → catalog assertions (8 target indexes unique/valid/
  btree/right columns+predicate/not constraint-owned; 0033's 9 indexes + counts 0031 index intact; excluded
  tables have no unique posted index; no unique constraint on target posted columns; 43 migration-only FKs
  matched by definition, 261 total), then behavior — 2 unposted (NULL) rows allowed in **each** of the 8
  tables and duplicate non-null links rejected with `UniqueViolationError` in each.
* **Dirty integration:** upgrade 0033, rewind the throwaway catalog to a pre-0034 0033 shape (drop the 8
  indexes; 0033's 9 stay); insert duplicate non-null links in all 8 targets; upgrade head **fails preflight**
  naming all 8 with `1 duplicate link(s)`/`has 2 rows`, says no DDL, and the output does not name any 0033
  table/schema; `alembic_version` stays 0033; catalog and full unrelated-constraint/index signature
  unchanged; delete duplicate rows (setup/vendor rows untouched) → upgrade succeeds; behavior checks; then
  downgrade to 0033 succeeds **with multiple unposted rows present**, row counts unchanged, 0033's 9 + counts
  index intact, FKs preserved; re-upgrade head succeeds, row counts unchanged, catalog restored.

Commands / results (disposable Postgres 17; `TEST_DB_PROFILE=url`):

| Command | Result |
|---|---|
| `pytest app/tests/migrations/test_0034_posted_link_headers.py -o addopts='' -q` | **23 passed** (21 unit + 2 integration) |
| `pytest app/tests/migrations/test_0033_posted_link_uniqueness.py -o addopts='' -q` | **23 passed** (re-scoped to 0033) |
| `pytest app/tests/migrations/test_0001_0002_0003.py -o addopts='' -q` | **3 passed** (fresh upgrade head (0034) → downgrade base → re-upgrade) |
| `pytest app/tests/unit/tools/test_inventory_baseline.py -o addopts='' -q` | **90 passed** |
| `pytest app/tests/unit/tools/test_inventory_baseline_integration.py app/tests/integration/platform_data/test_platform_schema_live.py -o addopts='' -q` (baseline DB) | **5 passed** |
| `pytest app/tests/unit/{procurement,manufacturing} -o addopts='' -q` | **15 passed** |
| `pytest app/tests/integration/{procurement,manufacturing} -o addopts='' -q` | **50 passed** |
| `pytest app/tests/unit/{costing,consigned,inventory_ledger,counts} -o addopts='' -q` | **53 passed** |
| `pytest app/tests/integration/{costing,inventory_ledger,counts,consigned} -o addopts='' -q` | **82 passed** |
| `python -m app.migrations.chain_guard --json` | `ok=true`, 34 revisions, tail `0033_posted_link_uniqueness`, `0034_posted_link_headers` |
| `python tools/feature_sets.py validate` / `python tools/check_parallel_plan.py` | OK, 0 warnings / OK `migrations=34` |
| `ruff check` on migration, changed metadata modules, new/edited tests | All checks passed |

### Disposable database evidence

* Container `inv-p2-slice2-pg-be16ebe0` (`postgres:17-alpine`), unique name and host port `127.0.0.1:55434`,
  created and removed for this run; `inv-s0-gate`/other stacks not touched.
* `tools/inventory_baseline.py` against `inv_p2_slice2_baseline` at head (raw report `/tmp/p2_slice2_baseline_head.json`,
  not committed): alembic installed `0034_posted_link_headers` == repo head (`match`); core tables **86/86**;
  partitions **54/54**; migration-only FKs **43/43** (0 missing, 0 definition mismatches); FK totals
  **261/261**; probes 36 ok / 2 unavailable (`CNT-01`, `CNT-02` — snapshot columns are later Phase 2 work) /
  0 errors; 0 invalid indexes; 701 total / 390 unique indexes in the baseline's six-schema scope (the 8 new
  indexes are in `procurement`/`manufacturing`, outside that baseline's six "core" schemas; they are
  asserted directly in the 0034 catalog test).
* 0034 catalog test independently checked the 8 new indexes plus the 9 from 0033, counts 0031, excluded
  tables and the full unrelated constraint/index signature before/after failed upgrade, upgrade, downgrade
  and re-upgrade.

## 5. What remains in Phase 2

1. Pre-deployment measurement on a restored 0033 data copy for duplicate non-null links across the 8 new
   tables (same grouped query), R-03 reconciliation and rehearsal of 0034 on that copy (analogous to
   slice-1 MINOR-2). No real data was inspected or changed here.
2. Allocation PK/active-source rule after writer design; other unguarded families outside posted links.
3. One DDL source/installed oracle and metadata↔migration drift; C-01/C-02a/C-14/C-16 fixture gates.
4. Fields/constraints: line non-zero check with value-only exception, snapshot `uom_id`/`qty_class`,
   worksheet UoM/ownership, doc numbers/source links, status CHECKs, count tautology, immutability triggers
   after repair.
5. Partitions/default partitions/maintenance for the three partitioned parents.
6. No Phase 3 writer/data repair, no `posted_transaction_id` FK, no replay of revaluation/COGS/landed
   posting, no M-14 transfer stage links, no target freeze — all still gated.

## 6. Assumptions / limitations

* **`vendor_bill_variance` inclusion is writer-shape dependent:** it is one-to-one only because the current
  `post_bill` writer calls `post_variance` once per variance row. If Phase 3 changes to a batched variance
  posting sharing one txn across rows, this index must be revisited (and such a writer would fail on the
  index — intentional signal, not silent corruption).
* **Excluded child columns** (`assembly_unbuild_component`, `cogs_adjustment_line`) remain unguarded by
  design; if writers later stamp them, decide then whether rows may share the parent txn (most likely) or
  are one-to-one.
* Preflight performs a grouped scan of the 8 tables before DDL (read-only; schedule in a maintenance window
  on large production tables). As with 0033, preflight visibility and DDL require the migration/owner role;
  a concurrent duplicate insert between preflight and index creation would fail `CREATE UNIQUE INDEX`
  transactionally.
* The dirty test is a faithful **catalog rewind** on a fresh 0033 build (fresh metadata already carries the
  8 indexes), not an upgrade from a restored real 0033 data copy — same caveat as slice 1.
* Behavior tests need a throwaway DB where the role can `CREATE DATABASE` and owns/creates the tables; they
  skip gracefully when Postgres is unavailable. Test DBs are dropped in `finally`.
* No production DB/credentials, commit, push, writer, or Phase 3 work.


---

## 7. Lead integration — independent review 09

Independent reviewer `phase2-reviewer` (report: [../verification/09-phase2-slice2-review.md](../verification/09-phase2-slice2-review.md)) returned **PASS WITH MINOR — 0 BLOCKER / 0 MAJOR / 2 MINOR**.

- Include/exclude decision accepted: 8 document headers guarded; `assembly_unbuild_component` and `cogs_adjustment_line` are multi-row children with no writer stamping the column, so no misleading unique index was added (parent T-16/T-25 headers are guarded). `vendor_bill_variance` inclusion is documented as current-writer dependent (per-row `post_variance`).
- Reviewer independently verified every included writer, fresh/dirty catalog behavior, preflight isolation (0033 duplicates do not block 0034), downgrade/re-upgrade, metadata↔catalog, 43 migration-only/261 total FKs, re-scoped 0033 tests not weakened, and hygiene.
- **MINOR-1 (pre-deployment, not code):** duplicate prevalence on a restored real 0033 data copy is still unmeasured; run the read-only measurement, R-03 reconciliation and rehearsal there before deploying.
- **MINOR-2 fixed by lead:** `app/migrations/chain_guard.py` now rejects revision ids longer than 32 chars (with a unit test), not just the local 0034 assertion; docstring updated.
- Full unit+contracts with DB 1017 passed/1 skipped; full integration 437 passed/7 failed (same pre-existing unrelated set: 400-vs-422 expectations, outbox partition bounds; none touch these tables).
