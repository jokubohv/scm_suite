# Phase 3 — baseline tool/model refresh + CNT-03/CNT-04 probe re-scope (review 11 MINOR-1/MINOR-2; head 0038 → 0039 follow-up)

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.

**Date:** 2026-12-24 · **Task:** task-31 (`p3-counts`) · **Base:** main @ `8058075` + uncommitted Phase 0/1/2/3 tree.
**Scope:** `tools/inventory_baseline.py` targets/literals + CNT probes, `inventory-data-model/inventory-data-model.json`
counts/coverage, `inventory-data-model/validate_model.py` minimal consistency, `app/tests/unit/tools` tests,
`phase0/BASELINE.md` current-head note, this report. No `inventory_ledger`/`counts` runtime code edits, no
migrations (0038 RLS fix authored by p3-ledger; 0039 head follow-up below), no commit/push, no production DB,
`inv-s0-gate` untouched.

## Result

| Requirement | Status | Evidence |
|---|---|---|
| Baseline targets/model at current head | **Done — head `0039_serial_projection_writers`** (counts unchanged from 0038) | Table below: **87** core tables, **57** partitions, **43** migration-only FKs, **260** metadata/other FKs, **303** installed core FKs. Measured on a fresh disposable DB at 0038 and re-measured at 0039 (same counts); baseline output `core_tables=87/87 core_partitions=57/57 migration_fks=43/43 installed_fks=303/303`, `alembic=match`; `--strict` exit 0 at 0039. |
| `tools/inventory_baseline.py` TARGETS + stale literals | **Done** | `TARGETS = {core_tables: 87, core_partitions: 57, migration_only_fks: 43, metadata_fks: 260, installed_fks: 303}`; docstring/limitations/expected-model/diff notes updated (no 86/251/294 literals remain). |
| `inventory-data-model.json` counts/coverage | **Done** | `meta.counts` physical/mapped 87; `physical_table_coverage` + `TransferOrder.source_tables` include `inventory_ledger.transfer_order_stage_link`; `foreign_key_appendix.meta` `metadata_fk_total_all_targets=260`, `installed_fk_total_expected=303`, `core_table_count=87`, `migration_only_fk_total=43`; `meta.current_head` + refresh notes added; scope/notes updated to 87; runtime source now 984 paths / 1,262 ops. |
| `validate_model.py` consistent | **Done — 51/51 PASS** | Expected core table count 87 (from 86), coverage text 87/87, runtime path baseline 984 (Phase 3 stage-links route). `python inventory-data-model/validate_model.py` → `PASS — 51 / 51 checks passed`, `Coverage: 87 / 87 physical core tables mapped exactly once`; ERD checks, README token checks unchanged/pass. |
| CNT-03 re-scoped to ON_HAND semantics (D-15/M-17) | **Done** | Now flags a non-cancelled count line with a **non-zero snapshot** only when its position has non-zero `qty_class='IN_TRANSIT'` stock **and no `qty_class='ON_HAND'` balance row at all**. A line at a position that also holds ON_HAND stock is not flagged (the old probe over-reported those). `test_cnt03_does_not_flag_on_hand_line_with_separate_in_transit_balance`, `test_cnt03_flags_line_at_in_transit_only_position` (DB); `test_cnt03_probe_scopes_in_transit_to_positions_without_on_hand_balance` (unit). |
| CNT-04 re-scoped for D-15 T-23 | **Done** | POSTED count flagged only when: (a) OWNED non-zero variance exists and `posted_transaction_id` is not a `T-20`, or (b) CONSIGNED non-zero variance exists and no `T-23` is linked as `posted_transaction_id` (consigned-only) or by `source_doc_type='INVENTORY_COUNT'` + `source_doc_id=count.id` (mixed; T-20 primary). Zero-variance POSTED NULL-txn counts are never flagged; consigned-only T-23 counts are valid. `test_cnt04_valid_posted_shapes_not_flagged`, `test_cnt04_flags_missing_required_transactions` (DB); `test_cnt04_probe_requires_t20_for_owned_and_allows_t23_for_consigned` (unit). |
| Baseline run on clean head: 0 flagged, no false positives | **Met** | 38/38 probes `ok`, `0 unavailable`, `0 error`, `0 with rows` (`rows_flagged_total=0`); seeded DB tests show ON_HAND+IN_TRANSIT same-position line = 0 flagged, consigned T-23 / mixed T-20+T-23 / zero-variance NULL-txn = 0 flagged; missing/incorrect links still flagged (1/4). |
| Baseline unit/integration tests | **98 passed** with `INVENTORY_BASELINE_TEST_DSN` (93 pure unit, 1 CLI integration, 4 DB probe regression); **93 passed / 5 skipped** without DSN. | see Tests below |
| RLS gap surfaced by refresh | **Fixed by p3-ledger in 0038; verified** | 0037's `transfer_order_stage_link` had no RLS (`core_parents_without_rls=1` at interim 0038). p3-ledger added `_stage_link_rls_and_grants()` to 0038 (tenant_isolation + system_tenant_read + `platform_app` grants); fresh 0038 and 0039 runs: `core_parents_with_rls=87`, `without=0`, 174 core policies, 87/87 relations with RLS. Not my edit. |
| Oracle unaffected | **ORACLE MATCH** | `python tools/phase2_oracle.py --dsn … --check inventory-data-model/phase2/expected-head-catalog.json` → `ORACLE MATCH: 288 tables, 868 FKs, 830 unique/PK, 563 checks, 1265 indexes, 48 costing partitions, 3 default partitions` (on fresh 0039; catalog refrozen for 0039 by p3-ledger; earlier 0038 also matched). |
| Historical `audit.before.json` untouched; BASELINE note added | **Done** | `phase0/audit.before.json` not modified. `phase0/BASELINE.md` gained a `§0 Current-head refresh — head 0039` note; historical 0032 body kept. |

## 0040 closure refresh (2026-12-25, task-38)

The Phase 3 decision closure (see [OPEN-DECISIONS.md](OPEN-DECISIONS.md)) moves the head to
`0040_phase3_closure` and retires four unowned columns plus two indexes/one check (see OPEN-DECISIONS W1/W4):
`inventory_balance_lot.qty_committed`/`expiry_date`, `serial_number.customer_ref`/`specific_cost` (+ history
`customer_ref`), `transfer_order.posted_transaction_id`, `transfer_order_line.qty_committed`. Counts otherwise
unchanged: **87 core tables, 57 partitions, 43 migration-only FKs, 260 metadata / 303 installed FKs, RLS 87/87**;
oracle at 0040 = **288 tables / 868 FKs / 830 unique-PK / 561 checks / 1263 indexes / 48 + 3 partitions**;
baseline probes **35 total, 35 ok, 0 unavailable, 0 error, 0 with rows** (PRJ-04/PRJ-05/TO-02 retired with the
retired columns; PRJ-03 now describes the owned balance value); `--strict` exit 0; `validate_model.py` 51/51.
`expected-head-catalog.json`, `inventory-data-model.json` `current_head`, baseline/head literals and the
0033/0034/0035–0039 migration tests are refreshed to 0040. Residual 2 below is corrected: declared metadata FKs = 260
and installed − metadata = exactly the 43 listed migration-only rows (0 unlisted); the real residual is the frozen
Phase-2 appendix / `build_model.py` generator (residual 1, accepted as dev-tool follow-up). Residual 7 (counts.md
residual 3) is marked resolved.

## Measured target counts (fresh disposable Postgres, head 0038; 0039 follow-up unchanged)

| Target | Previous tool (Phase 2 head 0036) | Interim 0037 (measured) | **Final 0038 (measured)** |
|---|---|---|---|
| `core_tables` | 86 | 87 | **87** |
| `core_partitions` | 57 | 57 | **57** (54 month + 3 default) |
| `migration_only_fks` (listed appendix rows matched) | 43 | 43 | **43** |
| `metadata_fks` (`installed − migration_only`, baseline's "other installed") | 251 | 256 | **260** |
| `installed_fks` (local FKs on six core schemas, inherited excluded) | 294 | 299 | **303** |
| Alembic head | 0036 | 0037 | **`0038_import_batch_links`** |

What moved: 0037 adds `inventory_ledger.transfer_order_stage_link` (87th table) with 4 FKs on the table
(tenant, transfer_order, transfer_order_line, inventory_transaction) + the `inventory_in_transit.holder_location_id`
FK; 0038 adds 4 import-batch link FKs (import_batch_row→transaction, adjustment→batch, adjustment→batch_row,
transaction→batch; no new table) + the stage-link RLS/policies. The 43-row migration-only appendix list and the
114 cross-entity edge appendix are unchanged by this task (see residual 2).

### Head follow-up — `0039_serial_projection_writers` (2026-12-24)

p3-ledger added 0039 (replaces serial-projection trigger function bodies only; **no** table/column/FK/check/index
change; oracle catalog counts unchanged). Baseline real-head expectations were bumped: `test_inventory_baseline.py`
real-head prefix **`0039_`**; `tools/inventory_baseline.py` head notes `0039`;
`meta.current_head` + `foreign_key_appendix.meta.current_head` = `0039_serial_projection_writers` (source range
`0004-0039`, notes updated); `phase0/BASELINE.md §0` title/text updated. Re-measured on a **fresh** disposable DB
migrated to 0039 (same container/port, db `inventory_baseline`, removed afterwards):

* baseline `--strict` → **exit 0**, `alembic=match core_tables=87/87 core_partitions=57/57 migration_fks=43/43
  installed_fks=303/303`, probes **38 ok / 0 flagged**, RLS **87/87 with RLS, 0 without**, 174 core policies;
* `phase2_oracle.py --check` → **ORACLE MATCH** (288 tables / 868 FKs / 830 unique-PK / 563 checks / 1265 indexes);
  `chain_guard` OK, 39 revisions;
* baseline-owned tests (93 unit + 1 CLI integration + 4 DB probe) → **98 passed**.

Note: `app/tests/unit/tools/` also now contains another workstream's `test_phase3_checks.py` / `tools/phase3_checks.py`
(not owned by this task, mid-edit at the time of the 0039 run); baseline-owned files are the three
`test_inventory_baseline*.py` files. Their failures are outside this baseline/model refresh.

## Files changed (this task)

| File | Change |
|---|---|
| `tools/inventory_baseline.py` | `TARGETS` 87/57/43/260/303 + docstring/limitation/diff notes (head 0039); `CNT-03` and `CNT-04` ProbeSpecs rewritten (SQL, requires, description/interpretation); `_TXN` require cols for source doc. |
| `inventory-data-model/inventory-data-model.json` | coverage + `TransferOrder` source_tables/attribute for `transfer_order_stage_link`; `meta.counts` 87/87; `foreign_key_appendix.meta` totals 260/303/87; `meta.current_head`/notes + FK meta head = `0039_serial_projection_writers`; notes/scope/source counts (0004-0039); as-built note 87 tables. |
| `inventory-data-model/validate_model.py` | expected core tables 87; coverage report 87; runtime path baseline 984; import-sort lint fix. |
| `app/tests/unit/tools/test_inventory_baseline.py` | target/model/FK/summary literals 87/260/303; real-head prefix `0039_` (was `0038_` at task-31); 2 new pure tests for CNT-03/CNT-04 SQL scope (93 unit tests total). |
| `app/tests/unit/tools/test_inventory_baseline_integration.py` | 87 tables / 303 FKs; CNT-03/CNT-04 `ok` + count 0 on clean head. |
| `app/tests/unit/tools/test_inventory_baseline_probes_db.py` | **new**: 4 DB regression tests for CNT-03/CNT-04 seeding ON_HAND/IN_TRANSIT balances, T-20/T-23 transactions and consigned/mixed/zero-variance counts in a rolled-back transaction. |
| `inventory-data-model/phase0/BASELINE.md` | `§0` current-head refresh note (counts, probe re-scope, RLS fix, tests); historical body + audit untouched. |
| `inventory-data-model/phase3/baseline.md` | this report. |

No changes to `app/modules/inventory_ledger/**`, `app/modules/counts/**`, migrations, contracts, design, or
`audit.before.json`.

## Exact disposable environment (removed afterwards)

* Container **`p3-baseline-pg`** (`postgres:18.7-alpine`), host **`127.0.0.1:55443`** → 5432, user/password
  `inventory`/`inventory`. Database **`inventory_baseline`** created fresh inside that container and migrated
  with `DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55443/inventory_baseline alembic -c alembic.ini upgrade head`
  → **`0039_serial_projection_writers`** (39 revisions) for the final run; the task-31 0038 measurement used a
  fresh 0038 DB in an earlier container with the same name/port (removed). An interim `inventory_test` DB held the
  earlier 0037→0038 state and was not used for final numbers.
* Removed with `docker rm -f p3-baseline-pg`; `inv-s0-gate` and other agents' containers untouched. No production DB;
  no commit/push.

### Commands and observed output (final head 0039; 0038 values identical)

```bash
# baseline CLI (read-only, --strict) — full output file was ephemeral (/tmp/p3_baseline_0039_strict.json)
python tools/inventory_baseline.py \
  --dsn 'postgresql+asyncpg://inventory:inventory@127.0.0.1:55443/inventory_baseline' \
  --output /tmp/p3_baseline_0039_strict.json --label head-0039 --no-row-counts --strict
# inventory baseline: label=head-0039 database=inventory_baseline alembic=match core_tables=87/87
#   core_partitions=57/57 migration_fks=43/43 installed_fks=303/303 probes=38 total, 38 ok, 0 unavailable,
#   0 error, 0 with rows (rows_flagged_total=0)   → exit 0

python tools/phase2_oracle.py --dsn 'postgresql+asyncpg://inventory:inventory@127.0.0.1:55443/inventory_baseline' \
  --check inventory-data-model/phase2/expected-head-catalog.json
# ORACLE MATCH: 288 tables, 868 FKs, 830 unique/PK, 563 checks, 1265 indexes, 48 costing partitions, 3 default partitions

python inventory-data-model/validate_model.py
# Result: PASS — 51 / 51 checks passed; Coverage: 87 / 87 physical core tables mapped exactly once
```

Report facts from the baseline JSON: `expected_vs_installed.core_tables` = match (87/87, extra [], missing []);
`fk_totals` = match (expected 303 = 260 metadata + 43 migration-only, installed 303, delta 0);
`migration_only_fks` = match (43/43 matched, `other_installed_fks=260`); `core_partitions` = match 57/57;
`alembic_version` = match `0039_serial_projection_writers`; `installed.rls.summary`: 87 core parents with RLS, 0 without,
174 core policies, 87/87 core relations with RLS; probes 38 ok, 0 flagged.

| Test command | Result |
|---|---|
| `INVENTORY_BASELINE_TEST_DSN=postgresql+asyncpg://inventory:inventory@127.0.0.1:55443/inventory_baseline TEST_DB_PROFILE=url TEST_DATABASE_URL=… python -m pytest app/tests/unit/tools/test_inventory_baseline*.py -q` | **98 passed** at 0039 (and at 0038): 93 unit `test_inventory_baseline.py`, 1 CLI integration, 4 DB probe regression `test_inventory_baseline_probes_db.py` |
| `python -m pytest app/tests/unit/tools/test_inventory_baseline*.py -q` (no DSN) | **93 passed, 5 skipped** (integration + DB probe tests gracefully skip) |
| `python -m ruff check tools/inventory_baseline.py inventory-data-model/validate_model.py app/tests/unit/tools` | All checks passed |
| `python -m pytest app/tests/integration/counts app/tests/unit/counts app/tests/integration/consigned app/tests/unit/consigned -q` | not re-run in this task (no counts/consigned runtime code changed); probes exercise counts tables only |

## CNT probe semantics (old → new)

**CNT-03 — old:** any non-cancelled count line at a position with non-zero IN_TRANSIT stock → flagged. False
positive after M-17 because a position can legitimately hold ON_HAND + IN_TRANSIT and the line is snapshotted from
ON_HAND. **New:** flag only lines with `snapshot_qty <> 0` where a matching non-zero IN_TRANSIT balance exists **and
no ON_HAND balance row exists at all** for that position (`item/location/status/ownership/lot/serial`). This is the
shape left by reading IN_TRANSIT as ON_HAND; a separate IN_TRANSIT balance at an ON_HAND-counted position is ignored.
Requires now include `counts.inventory_count_line.snapshot_qty`.

**CNT-04 — old:** POSTED count with any non-zero variance must have `posted_transaction_id` → T-20 (not NULL, not
other) → valid consigned-only T-23 counts were flagged. **New:** `c.status='POSTED' AND (owned non-zero variance AND
posted_transaction_id is not a T-20) OR (consigned non-zero variance AND no T-23 with posted link or
source_doc_type='INVENTORY_COUNT'/source_doc_id=c.id)`. Requires now include
`counts.inventory_count_line.ownership` and `inventory_transaction.source_doc_type/source_doc_id`. Zero-variance
counts (NULL txn) satisfy neither branch; consigned-only counts with T-23 as the posted link pass; mixed counts with
T-20 primary + T-23 source link pass.

## Residual / risks (honest)

1. **Model pack is only partially regenerated (in place).** `inventory-data-model/inventory-data-model.json` +
   `validate_model.py` are consistent (51/51) for counts/coverage, but the generator and frozen appendix are not:
   `build_model.py` still encodes the old `ENTITIES`/86-table docstrings and (if re-run now) fails its own
   `validate()` because `TransferOrder.source_tables` there lacks the stage-link table; `verification/fk_edges.json`
   still has the frozen 114 cross-entity edges / 43 migration-only rows; broad docs (`README.md`,
   `ENTITY-CATALOGUE.md`, `physical-coverage.md`, `INVENTORY-DATA-MODEL.md`, `STATUS.md`, `VALIDATION.md`) still say
   86 tables / 114 edges. A full model-pack regeneration (build_model + fk_edges + docs) is a follow-up; not done
   because this task is a minimal count/coverage refresh and broad-doc edits were out of scope.
2. **`metadata_fk_total_all_targets = 260` is a direct declaration count (corrected at 0038/0039; still true at 0040).**
   Actual SQLAlchemy-declared core FK semantics = **260**; installed core FKs = **303**; listed migration-only
   appendix = **43**; installed-but-not-in-metadata = exactly the 43 listed migration-only rows (**0 unlisted**; the
   earlier "251 + 9 legacy" sentence was the 0036 declared count and is wrong). So `303 = 260 metadata + 43
   migration-only`. The appendix list (43) and `cross_entity_edges` (114) were **not** regenerated to include the
   0037/0038 metadata edges; `diff_migration_only_fks` still validates only the 43 listed rows and `fk_totals` checks
   the 303 installed total. A full FK-appendix refresh is the same follow-up as residual 1.
3. **CNT-03 assumption:** a legitimate snapshot line whose ON_HAND balance row was later **deleted** (not zeroed)
   while IN_TRANSIT remains at that position would be flagged. Ledger balances are normally retained at zero; treat
   such hits as review candidates, as the baseline disclaimer says.
4. **CNT-04 is a link/shape probe, not an amount reconciliation:** it does not compare T-20/T-23 line quantities to
   the count variance (C-13's arithmetic is covered by the counts tests), and a consigned-only count that wrongly
   puts a T-20 as `posted_transaction_id` while also having a valid T-23 source-doc link would not be flagged by this
   probe (it checks a T-23 exists, not that T-20 is absent). T-20 consigned ownership is separately guarded in
   `counts`/ledger code and `counts.md`.
5. **DB probe tests are opt-in** (`INVENTORY_BASELINE_TEST_DSN`); without it they skip (same convention as the
   existing CLI integration test). Clean-head CLI integration asserts CNT-03/04 `ok` and count 0.
6. **Head can move again.** TARGETS/model/test literals are pinned to `0040_phase3_closure` (closed at task-38);
   any further migration requires re-measuring (oracle `expected-head-catalog.json` is the current source for the
   installed catalog; it was regenerated at 0040).
7. **`counts.md` residual 3** (CNT probes mis-scoped) is **resolved** — it was fixed in this baseline refresh and the
   line in counts.md is marked resolved; the report records the fix.
8. **RLS gap (now fixed) was a real 0037 migration omission**, not just a probe issue: `inventory_ledger.transfer_order_stage_link`
   had no RLS between 0037 and 0038. p3-ledger added the RLS/policies/grants in 0038; measured 87/87 core parents
   with RLS and 0 without. The baseline integration RLS assertion (`core_parents_without_rls == 0`) passes on a fresh
   0038/0039 DB and is not weakened.
