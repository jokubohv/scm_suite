# 09 — Independent review of Phase 2 slice 2: remaining posted-link headers (0034)

**Reviewer:** `phase2-reviewer` (task-18; independent of the coder)
**Date:** 2026-12-23 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted working tree (Phase 0/1 +
Phase 2 slices 1–2)
**Scope:** adversarial, evidence-based review of migration `0034_posted_link_headers` (revises `0033_posted_link_uniqueness`),
the metadata edits in `procurement`/`manufacturing`/`costing`, the new/edited tests, and the design-manifest / M18 /
head-doc changes, against `GAP-REMEDIATION-PLAN.md` Phase 2 (I-02 / C-11), review 06/07, and the coder handoff
`inventory-data-model/phase2/SLICE-2.md`.
**Write scope:** I wrote only this file. I did not fix anything; no commit, no production DB/credentials.

---

## 0. Verdict

**PASS WITH MINOR** — **0 BLOCKER, 0 MAJOR, 2 MINOR**.

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | — |
| MAJOR | **0** | — |
| MINOR | **2** | (1) "dirty 0033" is a catalog-rewind simulation; real 0033-copy duplicate prevalence for the 8 new tables is unmeasured (pre-deployment task); (2) the 32-char revision-id limit is asserted only in the 0034 test, not enforced by `chain_guard` |

The eight header/variance partial unique indexes are correct, guarded and idempotent; the two excluded multi-row child
tables are justified by current writer evidence and header semantics; the preflight is limited to these eight and
disjoint from 0033; downgrade only drops the eight indexes and has no data guard to fail on; 0033's nine + counts 0031
are intact; 43 migration-only / 261 local FKs are preserved; metadata matches the installed catalog; manifests, M18 and
head docs are updated; and the re-scoped 0033 tests were only moved to their own revision, with no assertion removed.
All test counts and baseline numbers in the handoff reproduced independently. **No mandatory code fix.** Phase 2's exit
gate is **not** met by this slice (see §6).

---

## 1. Findings

### MINOR-1 — "Dirty 0033 → 0034" is a catalog rewind on a fresh build, not an upgrade from a restored 0033 data copy; duplicate prevalence for the 8 new tables is unmeasured

**Evidence.**
- `app/tests/migrations/test_0034_posted_link_headers.py:567-575` (`_simulate_legacy_0033_catalog`) drops the eight
  target indexes from a **fresh 0033 build**; the dirty test uses it at `:862-872`. No restored 0033 schema+data copy
  exists.
- The handoff states this honestly: `SLICE-2.md:178-179` ("a faithful catalog rewind on a fresh 0033 build … not an
  upgrade from a restored real 0033 data copy — same caveat as slice 1") and `:153-155` ("no real data was inspected
  or changed here").
- Plan test gate / exit: `GAP-REMEDIATION-PLAN.md:261` ("fresh upgrade + dirty upgrade from `0032`"),
  `:264-266` ("migrations apply to fresh + copy"); review 06:462 lists installed constraints/orphans/row prevalence as
  assumptions, not verified facts.

**Why it matters.** The rewind faithfully exercises the *catalog* transition (I confirmed it: 0033's nine stay, only
the eight are removed, the component non-unique index stays, `cogs_adjustment_line` has no posted index) and rows in
other tables cannot affect this migration. What remains unverified is **real-data duplicate prevalence** for the
eight new `(tenant_id, posted_transaction_id)` links — in particular for `vendor_bill_variance`, whose inclusion
depends on the current per-row writer and could meet legacy rows sharing one transaction. A real copy may legitimately
make 0034 stop at preflight; that is an R-03 data finding, not a migration defect.

**Fix (pre-deployment, not a code change).** On a restored 0033 copy (or with the same read-only `GROUP BY tenant_id,
posted_transaction_id … HAVING count(*) > 1` query), measure duplicate non-null links for the eight tables, record
counts, route any duplicate groups to R-03 reconciliation (repoint / void / reverse — never delete), then rehearse
`alembic upgrade head` on that copy. Same class as the accepted slice-1 MINOR-2 (`08-phase2-slice1-review.md:47-63`).

### MINOR-2 — The 32-char revision-id limit is only a test-local assertion; `chain_guard` does not enforce it

**Evidence.**
- `SLICE-2.md:9-12` records that the first revision id (`0034_posted_link_uniqueness_headers`, 35 chars) failed at
  `UPDATE public.alembic_version` (`StringDataRightTruncationError`); `alembic_version.version_num` is
  `varchar(32)` (verified on my fresh DB).
- The only guard added is `app/tests/migrations/test_0034_posted_link_headers.py:337-338`
  (`assert len(HEAD_REVISION) <= 32`). `app/migrations/chain_guard.py` has no length rule (it validates only the
  `^\d{4}_[a-z0-9_]+$` shape — `chain_guard.py:44` and `read_revision_file`), and `test_0001_0002_0003.py`'s
  chain test does not check length either. `app/migrations/__init__.py:4` says ids are "pre-allocated in
  `design/DATA-MODEL.md` §21.1", so the central guard is the right place for the limit.

**Why it matters.** Current 0034 is safe (24 chars; `alembic heads` shows one head, and `upgrade head` writes it).
But any future revision ≥33 chars would again pass `chain_guard` / `feature_sets` / `check_parallel_plan`, pass design
review, and fail only at migration runtime (possibly after earlier revisions in the same run have already committed
because Alembic is per-migration transactional). This is a process-hardening gap exposed by this slice, not a defect in
0034 itself.

**Fix (small, non-blocking).** Add a `len(revision) <= 32` check to `chain_guard.collect_revisions` (with a message
referencing `alembic_version.version_num varchar(32)`), and optionally a matching assertion in
`test_0001_0002_0003.py`; the local 0034 assertion can stay.

### Non-counted observations (no severity)

- **`vendor_bill_variance` inclusion is writer-shape dependent (documented).** It is one-to-one only while
  `post_bill` calls `post_variance` once per variance row with key `bill-variance:{variance_id}`
  (`app/modules/procurement/service.py:3548-3556`); a future batched variance writer sharing one T-06 would trip the
  index. `SLICE-2.md:167-170` and `PHASE2-STATUS.md:30` already say to revisit if that happens. Accepted as an
  explicit, lead-approved assumption.
- **`inventory-data-model/README.md:30`** still describes `PHASE2-STATUS.md` as "accepted slice 1 … and remaining
  structural work"; update that one-line description when slice 2 is accepted (the head reference at README:7 is
  already correct: 34 / `0034_posted_link_headers`). Doc nit only.
- **The coder's FK assertion covers the baseline's six core schemas** (`_assert_fk_preservation`,
  `test_0034…py:535-549`), while the eight new tables live in `procurement`/`manufacturing` (outside that six-schema
  scope). No gap in practice: the dirty test's `_unrelated_catalog_signature` (`:552-564`) covers all constraints and
  all non-target indexes across schemas, and my independent full-schema dump/FK count confirms nothing else changed.
- **Committed tests do not assert cross-tenant allowance, excluded-child multi-row acceptance, downgrade re-permitting
  duplicates, or preflight isolation from 0033 duplicates**; I verified all four independently (§3). Not required,
  since the catalog tests pin the columns/predicate and the metadata tests pin target disjointness.
- **Revision-id pre-allocation text** in `design/DATA-MODEL.md:966` still names `0004…0031`; this is the original
  delta paragraph, not a current-head claim. Fine.
- **Handoff wording nit (`SLICE-2.md:63-65`):** "COGS post at `costing/service.py:814` currently sets only the header
  link to `None`" is imprecise. `transition_cogs_adjustment` puts `posted_transaction_id: None` in the event payload
  and updates only `status`/`document_number` (`costing/service.py:797-816`); the header row's link is left unchanged
  (NULL), and no line link is written. The conclusion (no writer stamps the child column) is correct.

---

## 2. Include / exclude decision (writer evidence and semantic soundness)

I re-read the actual writers rather than trusting the handoff line numbers; all cited lines are accurate.

### 2.1 Included eight — one posted transaction per row

| Table | Index (new, partial unique on `(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL`) | Current writer evidence (independently checked) |
|---|---|---|
| `procurement.item_receipt` | `uq_item_receipt_posted_txn` | `post_receipt` (`procurement/service.py:2405`) posts one T-01 and stamps the receipt at `:2455`; only `DRAFT`/`PENDING_POSTING`. `reverse_receipt` (`:2519+`) writes `reversal_transaction_id` and leaves `posted_transaction_id` untouched. |
| `procurement.vendor_bill` | `uq_vendor_bill_posted_txn` | `post_bill` (`:3484`) creates at most one T-04 (`:3512-3518`) and sets the bill at `:3572` (`NULL` when no movements); reversal sets status VOID and keeps the original link (`:3242-3297`). |
| `procurement.vendor_bill_variance` | `uq_vendor_bill_variance_posted_txn` | `post_bill` loops rows with `posted_transaction_id IS NULL` (`:3520-3525`); per row it calls `post_variance` with `idempotency_key=f"bill-variance:{variance['id']}"` (`:3547-3553`) and stamps **that row** (`:3555`). `PostingPort.post_variance` → `_typed("T-06")` → `post()` (`inventory_ledger/service.py:353-369`) returns the existing txn only for the *same* idempotency key; variance ids are unique, so distinct rows get distinct T-06 txns. No other writer updates the column (`procurement/service.py` grep: only `:3555`; `match_bill` deletes only unposted rows at `:2966`, insert at `:3104` omits the column). |
| `procurement.vendor_credit` | `uq_vendor_credit_posted_txn` | `post_credit` (`:3802`) posts at most one T-05 (`:3833-3840`) and stamps the credit at `:3842`; `DRAFT`/`APPROVED` only. |
| `procurement.vendor_return_authorization` | `uq_vendor_return_authorization_posted_txn` | `ship_return` (`:3981`) posts one T-03 (`:4034-4041`) and stamps the header at `:4056`; only `APPROVED` → `SHIPPED`, so one shipment per header. |
| `procurement.special_order_link` | `uq_special_order_link_posted_txn` | `fulfil_dropship` (`:4228`) requires `OPEN`, posts one T-28 (`:4247-4256`) and stamps the link at `:4266`; it is a top-level link (no child lines). |
| `manufacturing.assembly_build` | `uq_assembly_build_posted_txn` | `post_build` (`manufacturing/service.py:1961`) posts one T-15 and updates header `POSTED` + link at `:1997-1999`; reverse keeps the link (reads at `:2021`). |
| `manufacturing.assembly_unbuild` | `uq_assembly_unbuild_posted_txn` | `post_unbuild` (`:2176`) posts one T-16 and updates header `POSTED` + link at `:2229-2231`; reverse keeps the link (reads at `:2241`). |

Cross-check: for each target, catalog shows exactly one posted index (the expected name), no unique constraint on
`posted_transaction_id`, and metadata defines the same `Index(..., unique=True, postgresql_where=text(...))`
(`procurement/tables.py:567-576,671-680,734-743,793-802,848-857,922-931`;
`manufacturing/tables.py:773-782,839-848`).

### 2.2 Excluded two — rationale is sound

| Table | Column state today | Why no unique index |
|---|---|---|
| `manufacturing.assembly_unbuild_component` | No writer sets `posted_transaction_id`: unbuild creation inserts a fixed key set at `manufacturing/service.py:2132-2158` that omits it; `get_unbuild` only SELECTs (`:2165-2169`); no repository/other-module write found. Existing **non-unique** `ix_assembly_unbuild_component_posted` (`manufacturing/tables.py:915`) is untouched. | Child of `assembly_unbuild`; one T-16 transaction posts the whole unbuild, so several component rows may legitimately carry the same parent txn. Parent header is guarded by `uq_assembly_unbuild_posted_txn`; a unique index on the child would encode the wrong semantics. |
| `costing.cogs_adjustment_line` | No writer sets it: `costing/repository.py:559` inserts `{cogs_adjustment_id, **line}` where `line` comes from `engine.cogs_adjustment_lines` (`engine.py:1663-1682`, fixed five keys); the API schema `CogsAdjustmentLineIn` (`contracts/costing/schemas.py:268-274`) has no posted field; COGS post emits payload `posted_transaction_id: None` and updates only status/document_number (`costing/service.py:797-816`), leaving the header link NULL too. No posted index at all in catalog. | Child of `cogs_adjustment`; several lines may share the adjustment's eventual T-25 transaction. Parent header is guarded since 0033 (`uq_cogs_adjustment_posted`). |

I independently verified "no false unique on children" in the live DB: two `assembly_unbuild_component` rows with
different line numbers sharing one non-null `posted_transaction_id` were accepted, and two `cogs_adjustment_line` rows
(sharing one non-null txn, distinct items) were accepted. Excluding both is the conservative and semantically correct
choice given no writer stamps them; revisit only if a writer later defines their link grain (`PHASE2-STATUS.md:30`).

### 2.3 Coverage of the remaining posted-link tables

All 26 tables carrying `posted_transaction_id` classify exactly once: 9 from 0033 + counts 0031 + `manufacturing.wip_transaction` +
5 WMS plain uniques (not over-unique; untouched) + 8 new here + 2 excluded children. After head, **24/26** carrying
tables have a unique guard; the two without are exactly the excluded children. `TARGET_TABLES` is disjoint from
0033's `LINK_TABLES` (unit test `test_migration_targets_match_metadata_and_do_not_overlap_0033`,
`test_0034…py:297-325`; verified independently: total target set union excluded = 10, matching the 10 previously
unguarded tables).

---

## 3. Correctness vs plan and migration mechanics

### 3.1 Preflight runs before any DDL, scans exactly these eight, fails clearly without deleting data

- `TARGET_TABLES` = the 8 (`0034…py:65-78`); `_preflight_no_duplicate_links()` is the first call in `upgrade()`
  (`:134-140`) and only SELECTs (`:81-131`). The query groups `posted_transaction_id IS NOT NULL` rows by
  `(tenant_id, posted_transaction_id)` and reports up to 5 samples per table.
- Message: `Posted-link preflight failed (0034 header tables): … no DDL was executed`, per-table
  `N duplicate link(s)` + sample `has n rows`, and the same "do not delete documents; repoint or void/reverse"
  guidance (`:123-131`).
- Independent run with duplicates in all 8: exit non-zero; all 8 named with `1 duplicate link(s)` / `has 2 rows`;
  output did **not** name `inventory_ledger.` / `costing.` / `consigned.` tables; `alembic_version` stayed
  `0033_posted_link_uniqueness`; full `pg_dump --schema-only` byte-identical (after normalising pg_dump's random
  `\restrict` token); row counts unchanged; 0033's shape unchanged.
- **Exactly eight, not the 0033 tables:** independent run created a duplicate non-null pair in
  `costing.landed_cost` after dropping its 0033 index, stamped 0033 and upgraded head → 0034 preflight did not fire,
  upgrade succeeded, the duplicate rows remained and the dropped 0033 index remained absent. This confirms the
  preflight/target scope is disjoint from 0033 (0034 is not a repair or re-check of 0033).

### 3.2 Guarded fresh / dirty, idempotency

- **Fresh:** 0017 (procurement billing, `REVISION_0017_TABLES`) and 0020 (manufacturing execution,
  `EXECUTION_TABLES`) compile the *current* metadata, so a fresh DB already has the eight indexes from 0033 onward;
  0034's `CREATE UNIQUE INDEX IF NOT EXISTS` is a no-op. Verified: fresh `upgrade head` → eight valid partial uniques;
  fresh `upgrade 0033` already has them; `_assert_catalog` at 0033 and 0034 passes.
- **Legacy 0033:** catalog rewind drops exactly the 8; upgrade creates them after preflight. Row counts and FKs
  preserved; only the eight index objects change.
- **Idempotency:** after head, `stamp 0033` → `upgrade head` succeeded with an identical schema dump. (Also works if
  some indexes pre-exist: `IF NOT EXISTS`.)

### 3.3 Downgrade

`downgrade()` (`:143-147`) only runs `DROP INDEX IF EXISTS` for the eight — no constraint is restored, no preflight.
Independent dirty check: with **two unposted NULL rows per target table** present (plus posted rows), downgrade to
0033 succeeded; the eight indexes were gone; 0033's nine + counts 0031 remained; row counts unchanged; the schema dump
was byte-identical to the original legacy 0033 dump; duplicate non-null links were accepted again (no unique guard);
re-upgrade succeeded and restored the first head dump; row counts unchanged. There is no rollback caveat (unlike
0033's `NULLS NOT DISTINCT` restore) and the handoff states this correctly (`SLICE-2.md:81-83`).

### 3.4 No collateral catalog change

- Legacy 0033 → head diff: **exactly 8 `CREATE UNIQUE INDEX … WHERE (posted_transaction_id IS NOT NULL)` statements
  and their 8 psql comment lines added; nothing removed**. Total indexes +8; constraint count unchanged; all-schema FK
  constraint count unchanged.
- 0033's nine indexes, the four removed old constraints remaining absent, counts 0031 index, `wip_transaction` index,
  WMS uniques, and the component's non-unique `ix_assembly_unbuild_component_posted` all intact at head.
- No duplicate index name in metadata per schema or in the installed catalog; target names do not collide with
  existing objects.

### 3.5 Metadata ↔ installed DDL

- Independent comparison for the 8 targets + 2 excluded tables: explicit metadata `Index` names == installed
  non-constraint index names; metadata `UniqueConstraint` names == installed `u` constraints; no `UniqueConstraint`
  on `posted_transaction_id` in any of the 10; no unique posted index on either excluded child; all eight metadata
  `Index` objects have `unique=True`, columns `["tenant_id","posted_transaction_id"]`, and predicate
  `posted_transaction_id IS NOT NULL`. **0 discrepancies.**
- Metadata and catalog target names/predicates match the migration's `TARGET_TABLES` (`test_migration_targets…`).
- `run_clean`/ruff pass; imports of `Index`/`text` are present in both modules (fresh compile succeeds).

### 3.6 FK preservation

- Independent catalog count: 393 FK constraints in the six baseline schemas including inherited partition copies →
  **261 local FKs** (`conparentid = 0`); all **43/43** expected migration-only FK names installed, 0 definition
  mismatches in the baseline tool. No FK or constraint changed across 0033→0034 (dump diff and all-schema FK count).
- `tools/inventory_baseline.py` on the fresh head: `alembic match 0034`, core tables **86/86**, partitions **54/54**,
  migration-only FKs **43/43**, FK totals **261/261**, probes **36 ok / 2 unavailable** (`CNT-01`, `CNT-02`) /
  0 errors, indexes **701 total / 390 unique / 0 invalid** in its six-schema scope. (The eight new indexes are in
  `procurement`/`manufacturing`, outside that scope, so the 701/390 numbers correctly stay unchanged; my full-database
  count is +8 over legacy, and the coder's note `SLICE-2.md:143-146` is accurate.)

### 3.7 Tests are real; the re-scoped 0033 tests were not weakened

- New 0034 no-DB tests assert metadata from the actual table objects (not from migration constants): exact posted
  index names/columns/predicate, absence of posted unique constraints, exact existing unique-constraint/index-name
  sets for all 8 targets and both excluded children; 0033's nine metadata indexes remain; migration targets equal the
  expected 8 and are disjoint from 0033 (`test_0034…py:186-325`). Chain test checks 0034 revises 0033, head length,
  `chain_guard` OK, feature-sets/parallel-plan/DATA-MODEL M18 registration (`:331-355`).
- Integration fresh (`:831-858`): actual catalog for 8 targets (unique/valid/btree/columns/predicate/not
  constraint-owned, exactly one posted index per target), 0033's 9 + counts, excluded tables' shapes, no posted
  unique constraints; 43/261 FKs; behaviour — 2 NULL rows per target allowed, duplicate non-null rejected in every
  target.
- Integration dirty (`:862-942`): actual legacy shape; FK + unrelated catalog signature before/after; duplicates
  inserted in all 8; preflight failure assertions; version stays 0033; no DDL (catalog + signature unchanged);
  resolve; upgrade; catalog + FKs + signature; behaviour; downgrade with multiple NULL rows; row counts/schema;
  re-upgrade. Real assertions, not tautological.
- **0033 re-scope:** `test_0033_posted_link_uniqueness.py` now upgrades to `HEAD_REVISION = 0033_posted_link_uniqueness`
  (`:663,726,746,790`) and its chain test checks "0033 directly follows 0032 and is registered" instead of "last
  revision" (`:281-299`). I compared the helpers/assertions with my slice-1 review read: `_assert_head_catalog`,
  `_assert_fk_preservation`, `_assert_legacy_catalog`, `_assert_legacy_free_head_shape`, metadata tests and the dirty
  sequence are unchanged; nothing was relaxed or removed. Re-run with DB: **23 passed**; without DB: 21 passed, 2
  skipped (explicit skip messages) — no silent skips.
- `test_0001_0002_0003.py:169,182` only adds 0034 to the expected-head sets;
  `test_platform_schema_live.py:42` only adds 0034; `test_inventory_baseline.py:877` only moves `0032_`→`0034_`
  (the intermediate 0033 update was already in place). No guard weakened.

### 3.8 Design manifests / M18 / head docs

- `design/DATA-MODEL.md:988-989`: M17 (`0033_posted_link_uniqueness`, fixing slice-1 MINOR-1) and M18
  (`0034_posted_link_headers`, FS-00/FS-08/FS-09) rows present; M18 accurately describes the eight, preflight, two
  exclusions and "no data changes".
- `design/feature-sets.json:52-53` adds 0033 + 0034 to FS-00's migration list (registered 0033 was already required
  by slice 1; no other list/gate changed); `design/parallel-plan.json:610-611` adds both to `PAR-00.migration_revisions`.
  Both validators and `chain_guard --require-complete` pass; `--json` reports 34 revisions, 0 errors, 0 warnings.
- `app/migrations/__init__.py:4` ends at `0034_posted_link_headers`; `deployment/HEADLESS-READINESS.md:14` says
  34 migrations / head 0034 (its other hunks are earlier Phase 0/1 edits relative to `main`); `inventory-data-model/README.md:7`
  says "32 … at baseline, now 34/head `0034_posted_link_headers`"; `PHASE0-1-STATUS.md:22,74` and
  `phase0/BASELINE.md:5` keep the 0032 baseline rows and mark them historical (audit.before.json untouched,
  mtime 11:57); `phase2/PHASE2-STATUS.md` updates slice 2 (pending review) and remaining work honestly.
- No stale `0034_posted_link_uniqueness_headers` references; no old 0033-as-head assertions remain outside the
  re-scoped test's own name/local constants.

### 3.9 Hygiene

- `HEAD` is still `8058075`; nothing staged; no commit/push; no branch change. Slice-2 window files (mtimes 16:32–16:39)
  are exactly the handoff list plus the lead's slice-1 acceptance edits to `SLICE-1.md`/`INVENTORY-DATA-MODEL.md` at
  16:29; no other non-cache files changed.
- No writer/service/data-repair change: the only code diff in the slice window is the new migration, the eight
  metadata `Index` additions, two exclusion comments (`costing/tables.py:412-413`, `manufacturing/tables.py:880-881`)
  and tests. `procurement/service.py`, `manufacturing/service.py`, `costing/service.py`, `inventory_ledger/*` untouched
  in this window; no Phase 3 work; no `posted_transaction_id` FK added.
- Only a disposable Postgres 17.12 container (`inv-p2rev2-pg-5f3a`, 127.0.0.1:64134) was used; the coder's container
  was already gone; `inv-s0-gate` and other stacks were not touched; no production DB/credentials.

---

## 4. Independent verification evidence

### 4.1 Environment (disposable only)

- `docker run -d --name inv-p2rev2-pg-5f3a -e POSTGRES_USER=inventory -e POSTGRES_PASSWORD=… -e POSTGRES_DB=inventory -p 127.0.0.1:64134:5432 postgres:17-alpine`
  → PostgreSQL **17.12** (`postgres:17-alpine`); role `inventory` owns all eight target tables
  (`relrowsecurity=t`, `relforcerowsecurity=f`), so the migration role sees every row.
- Throwaway DBs created and dropped by me: `inv_p2rev2_fresh` (fresh head + behaviour), `inv_p2rev2_dirty`
  (legacy 0033 → head → downgrade → re-upgrade), `inv_p2rev2_only8` (isolation from 0033 duplicates),
  `inv_p2rev2_itest` / `inv_p2rev2_itest1` / `inv_p2rev2_full` / `inv_p2rev2_int_all` (test runs). Test helper DBs
  (`inv_p2_0034_*`, `inv_p2_0033_*`, `inv_mig_*`) were dropped by their `finally` blocks.
- Commands used `TEST_DB_PROFILE=url`,
  `TEST_DATABASE_URL=postgresql+asyncpg://inventory:***@127.0.0.1:64134/<db>`, `ENV=test`; pytest always with
  `-o addopts=''`. Alembic used `DATABASE_URL`/`ALEMBIC_DATABASE_URL` only on throwaway DBs.
- Container and all databases were removed on exit.

### 4.2 Fresh head (`alembic upgrade head` from empty DB)

- `alembic_version = 0034_posted_link_headers`; single head (`alembic heads`); `version_num` is varchar(32).
- Catalog: exactly the 8 target partial unique indexes (`indisunique=t, indisvalid=t, btree, predicate
  (posted_transaction_id IS NOT NULL), columns tenant_id,posted_transaction_id, constraint_name NULL`); 0033's nine
  present and not constraint-owned; the four old 0033 constraints absent; counts 0031 present; no posted unique
  constraint on any of the 10 relevant relations; `assembly_unbuild_component` keeps only non-unique
  `ix_assembly_unbuild_component_posted`; `cogs_adjustment_line` has no posted index; 24/26 carrying tables have a
  unique guard (the two excluded children are the only unguarded ones); no duplicate index names in any non-system
  schema; metadata-vs-catalog 0 discrepancies.
- Behaviour (asyncpg, tenant A = SYSTEM + a new tenant B), for each of the 8: two unposted NULL rows per tenant
  allowed; duplicate non-null `(tenant, posted_transaction_id)` rejected with `UniqueViolationError`; the same txn id
  accepted for tenant B (tenant-scoped). **0 failures.** Additionally two rows sharing a non-null posted txn were
  accepted in each excluded child (`assembly_unbuild_component`: 2, `cogs_adjustment_line`: 2), confirming no false
  unique.
- Baseline on this DB: `alembic match 0034`; core tables 86/86; partitions 54/54; migration-only FKs 43/43 (0 missing,
  0 definition mismatch); FK totals 261/261; probes 36 ok / 2 unavailable (`CNT-01`, `CNT-02`) / 0 errors / 0 flagged;
  indexes 701/390/0 invalid (six-schema scope).

### 4.3 Dirty 0033 → 0034, downgrade, re-upgrade (independent script, not the coder's helpers)

1. Fresh `upgrade 0033`; rewind: drop the eight target indexes only. Verified legacy shape: eight absent, 0033's
   nine present, component non-unique index present, cogs line none. Saved full schema dump/hash.
2. `_ensure_targets` + duplicate non-null pairs in all 8 targets → `upgrade head` fails with
   `Posted-link preflight failed (0034 header tables)`, all 8 `schema.table: 1 duplicate link(s)` / `has 2 rows`,
   "no DDL was executed", no slice-one schema names. Version stayed 0033; legacy shape unchanged; **full schema dump
   identical**; row counts unchanged.
3. Repointed the extra rows with `UPDATE` (no deletes) → upgrade succeeded: version 0034; 8 valid partial uniques;
   0033's 9 + counts intact; component index intact; row counts preserved; all-schema FK count unchanged.
   Legacy→head dump diff = exactly 8 `CREATE UNIQUE INDEX` statements + 8 psql comment lines added, **nothing
   removed**; total indexes +8; constraint count unchanged.
4. Added two NULL rows per target table (multiple unposted present) → `downgrade 0033` succeeded: version 0033; the
   eight dropped; 0033's nine + counts retained; rows unchanged; **downgraded dump equals the original legacy 0033
   dump**; duplicate non-null `item_receipt` links accepted again.
5. Removed the duplicate fixture rows, re-upgraded head with multiple unposted rows present → succeeded; dump equals
   first head dump; row counts unchanged; 8 indexes restored.
6. `stamp 0033` → `upgrade head` on an already-head catalog → succeeded with identical schema dump (idempotent).

### 4.4 Preflight isolation from 0033 duplicates

Fresh head → dropped `costing.uq_landed_posted`, inserted two `costing.landed_cost` rows with the same non-null txn
→ `stamp 0033` → `upgrade head` **succeeded** with no preflight error; both duplicate landed-cost rows remained, the
dropped 0033 index remained absent, and the 8 target indexes were present. Confirms 0034 neither rechecks nor
repairs 0033 tables.

### 4.5 Test and validator runs (pytest always with `-o addopts=''`; DB unless noted)

| Command | Result |
|---|---|
| `pytest app/tests/migrations/test_0034_posted_link_headers.py -q` (no DB env) | **21 passed, 2 skipped** (explicit skip messages) |
| `pytest app/tests/migrations/test_0034_posted_link_headers.py app/tests/migrations/test_0033_posted_link_uniqueness.py -q` (DB) | **46 passed** (23 + 23) in 43.32 s |
| `pytest app/tests/migrations/test_0001_0002_0003.py -q` (DB) | **3 passed** in 19.75 s (fresh head 0034 → downgrade base → re-upgrade) |
| `pytest app/tests/unit/tools/test_inventory_baseline.py -q` | **90 passed** |
| `app/tests/unit/tools/test_inventory_baseline_integration.py` + `app/tests/integration/platform_data/test_platform_schema_live.py` (DB) | **5 passed** |
| `pytest app/tests/unit/{procurement,manufacturing} -q` | **15 passed** |
| `pytest app/tests/unit/{costing,consigned,inventory_ledger,counts} -q` | **53 passed** |
| `pytest app/tests/integration/{procurement,manufacturing} -q` (fresh DB) | **50 passed** in 40.17 s |
| `pytest app/tests/integration/{costing,consigned,inventory_ledger,counts} -q` (fresh DB) | **82 passed** in 35.15 s |
| `pytest app/tests/unit app/tests/contracts -q` (migrated DB) | **1017 passed, 1 skipped** in 134.69 s |
| `pytest app/tests/integration -q` (fresh migrated DB) | **437 passed, 7 failed** in 347.20 s — same 7 as the slice-1 review, unrelated (below) |
| `python -m app.migrations.chain_guard --require-complete` | **OK**, 34 revisions; `--json` 0 errors/0 warnings |
| `python tools/feature_sets.py validate` | **VALIDATE OK**, 16 feature sets, 0 warnings |
| `python tools/check_parallel_plan.py` | **OK**, `migrations=34` |
| `ruff check` on migration, 3 metadata modules, new/edited tests | **All checks passed** |

- The seven full-integration failures are the same pre-existing/unrelated set as in
  `08-phase2-slice1-review.md`: six `assert 400 == 422` error-code expectations (`platform_admin`,
  `platform_artifacts`, `platform_boundary/test_finance_reference.py:182,206`,
  `platform_boundary/test_outbox_jobs.py:116,201`) and `reporting/test_available_to_build_passthrough.py` failing
  with `no partition of relation "outbox_event" found for row` (`occurred_at=2026-10-22`). None touches procurement/
  manufacturing posted links or any slice-changed file. Full unit+contracts and full integration match the slice-1
  baseline numbers exactly (1017/1; 437/7), i.e. no regression attributable to 0034.
- Handoff numbers reproduced: 23 / 23 / 3 / 90 / 5 / 15 / 50 / 53 / 82; chain 34; baseline 43/43, 261/261, 86/86,
  54/54, 701/390/0, probes 36/2/0. Handoff claims are accurate.

### 4.6 What I did not verify (limits)

No restored real 0033 data copy, no production data/prevalence, no non-owner/RLS-subject migration role, no
concurrent-writer race, no autogenerate `alembic check` across the rest of the schema, no C-01/C-02a/C-14/C-16 fixture
gates, no allocation PK/active-source rule, no snapshot fields/line-check/status CHECKs/partitions/immutability. No
writer/runtime flows beyond the test suites; no data repair or Phase 3 work.

---

## 5. Coverage table

| Area | Checked? | Evidence / note |
|---|---|---|
| Exactly the 8 intended partial unique indexes; names, columns, predicate | **Yes** | fresh catalog §4.2; metadata §3.5; `0034…py:65-78` |
| Header one-to-one semantics for all 8; `vendor_bill_variance` per-row writer | **Yes** | writer read §2.1; behavior §4.2 |
| Excluded 2 children: no writer; rows may share parent txn; no false unique | **Yes** | writer grep §2.2; live child multi-row acceptance §4.2 |
| Preflight before any DDL; only these 8; disjoint from 0033; clear failure | **Yes** | `0034…py:134-140`; independent dirty + isolation runs §4.3/§4.4 |
| Failure leaves version 0033, catalog, data untouched | **Yes** | schema dump identical; row counts; version; §4.3 |
| Fresh 0033→head; legacy 0033→head; idempotent re-apply | **Yes** | §4.2/§4.3 |
| Downgrade drops 8 only; multiple unposted allowed; no deletes; re-upgrade works | **Yes** | §4.3 step 4–6; test `:919-935` |
| 0033's 9 + counts 0031 + old constraints absent at head | **Yes** | catalog §4.2; dump diff §4.3 |
| No collateral constraint/index change; no index-name collisions | **Yes** | dump diff; metadata/cat; counts +8/−0 |
| Metadata ↔ installed DDL for 10 relations; imports/schema names | **Yes** | §3.5, 0 discrepancies |
| 43 migration-only FKs / 261 local FKs preserved (and all-schema FK count) | **Yes** | §3.6; dump diff; baseline |
| Manifest / M17+M18 / head docs / expected-head sets / 0033 rescope | **Yes** | §3.8, §3.7; validators pass |
| New tests real; not heavily skipped; no weakened guard | **Yes** | 21+2 no DB; 23/23 with DB; read of tests |
| Hygiene: no unrelated/Phase-3/writer edits; no commit; no prod DB | **Yes** | §3.9; HEAD 8058075; mtimes; disposable container |
| Real 0033 data copy / duplicate prevalence / R-03 for the 8 tables | **No** | MINOR-1; pre-deployment |
| Other posted-link families | **Complete for posted links** | 24/26 guarded; 2 child tables excluded by rationale |
| Allocation PK/active-source rule; other unguarded families outside posted links | **No (out of slice)** | Phase 2 remaining |
| Metadata↔installed drift outside the 17 posted-link indexes; oracle/snapshot gate | **No (out of slice)** | Phase 2 remaining |
| C-01/C-02a/C-14/C-16 fixtures | **No (out of slice)** | Phase 2 exit items |
| Snapshot fields, line check, status CHECKs, doc numbers, source links, partitions, immutability | **No (out of slice)** | Phase 2 remaining; immutability after Phase 3 |
| Posted-link FKs, writer link values, M-14 stage links, revaluation/COGS/landed posting | **No (out of slice)** | no FK/writer change; Phase 3 |
| Non-owner/RLS-subject migration role; concurrent-writer race | **No** | assumptions; owner role + maintenance window |

---

## 6. Phase 2 remaining and continuation recommendation

**This slice completes the posted-link uniqueness workstream, but Phase 2 is not complete.** The plan's exit
(`GAP-REMEDIATION-PLAN.md:264-267`) still requires the installed expected-schema/FK match beyond these indexes,
C-01/C-02a/C-14/C-16 on fixtures, schema/metadata tests green, and Phase 2 steps 1, 2, 4, 5 (one DDL source/installed
oracle + drift; data-cleanup mechanics; fields/constraints; partitions). The coder's remaining list
(`SLICE-2.md:151-163`, `PHASE2-STATUS.md:27-36`) is honest; the two additions I would make are the real-copy measurement
(MINOR-1) and the central revision-id length guard (MINOR-2).

**Recommendation: accept slice 2 (PASS WITH MINOR) and continue Phase 2:**

1. **Before any real-data deployment (not merge):** measure duplicate non-null links in the 8 new tables on a restored
   0033 copy (same grouped query), and also note the two excluded child columns; route any groups to R-03
   reconciliation (repoint / void / reverse; never delete), record counts, and rehearse 0034 on that copy. Rehearse the
   full 0033→0034 chain if possible. This closes MINOR-1 and the plan's "fresh + copy" wording.
2. **Hardening:** add the ≤32 revision-id check to `chain_guard` (MINOR-2), so the `alembic_version.version_num`
   trap cannot recur in 0035+.
3. **Remaining Phase 2 (steps 1, 2, 4, 5/6):** one DDL source/installed oracle and metadata↔migration drift beyond the
   posted links; allocation PK/active-source rule after writer design (and any other unguarded families outside posted
   links); C-01/C-02a/C-14/C-16 fixture gates; line non-zero check with value-only exception; snapshot `uom_id`/
   `qty_class`; worksheet UoM/ownership; doc numbers/source links; status CHECKs; count tautology; default
   partitions/maintenance for the three partitioned parents; immutability triggers only after Phase 3 repair.
4. **Revisit triggers (documented assumptions):** if variance posting becomes batched, revisit
   `vendor_bill_variance`; if a writer starts stamping `assembly_unbuild_component.posted_transaction_id` or
   `cogs_adjustment_line.posted_transaction_id`, decide their grain then (likely shared-parent-txn, so not unique).
5. **Stay deferred:** no `posted_transaction_id` FK, no revaluation/COGS/landed posting replay, no M-14 transfer-stage
   links, no writer/data repair, no target freeze — all Phase 3 / later gates.

**Bottom line:** migration 0034, the eight metadata definitions, the exclusions and the accompanying tests are
correct, guarded and safe to merge as Phase 2 slice 2. No mandatory fixes; 0 BLOCKER / 0 MAJOR / 2 MINOR. The two
MINORs are a pre-deployment data-copy measurement and a central revision-id length guard; neither changes the
migration's current behaviour.
