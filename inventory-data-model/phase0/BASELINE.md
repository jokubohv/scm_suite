# Phase 0 — installed schema baseline and `audit.before` tooling

**Status:** implemented and exercised on `main` @ `8058075` (working tree; no commit, no push, no production
database, no production credentials).
**Date:** 2026-12-23 (America/New_York). **Historical snapshot:** the demo/audit and this report were captured at Phase 0 head `0032_currency_global_writes`; Phase 2 slices 1–3 later add `0033_posted_link_uniqueness`, `0034_posted_link_headers`, `0035_fields_fks_identity` and `0036_default_partitions`. `audit.before.json` is intentionally not rewritten.
**Source:** [`../GAP-REMEDIATION-PLAN.md`](../GAP-REMEDIATION-PLAN.md) Revision 2, Phase 0 step 1 and the review-06
additions (M-22..M-24, C-19..C-21); [`../DATA-FLOWS.md`](../DATA-FLOWS.md) (F-01..F-22);
[`../verification/06-data-model-flow-review.md`](../verification/06-data-model-flow-review.md);
[`../verification/07-review06-post-fix-recheck.md`](../verification/07-review06-post-fix-recheck.md).

> **Observational baseline only.** The tool records installed catalog state and counts rows matching probe SQL at
> one point in time. A count of `0` means only that no rows matched that probe in that snapshot; it does **not**
> prove a flow, invariant, or reconciliation check is correct. It is not the full corrected C-01..C-21 suite.
>
> **The committed `audit.before.json` is a demo from a clean, freshly migrated disposable database — not
> production.** No production database was contacted. The production/target baseline is still to be run (see §9).

---

## 0a. Head 0040 closure refresh (2026-12-25, task-38)

The Phase 3 decision closure is head **`0040_phase3_closure`** (40 revisions; retires the W1 unowned columns and adds
posted-immutability triggers, see [../phase3/OPEN-DECISIONS.md](../phase3/OPEN-DECISIONS.md)). At 0040: oracle
**288 tables / 868 FKs / 830 unique-PK / 561 checks / 1263 indexes / 48 + 3 partitions**; baseline strict exit 0 —
87/87 core tables, 57/57 partitions, 43/43 migration-only FKs, 303/303 installed FKs, **35/35 probes ok** (PRJ-04/05
and TO-02 retired; PRJ-03 now describes the owned balance value); RLS 87 with / 0 without; `validate_model.py` 51/51.
`audit.before.json` remains the untouched historical 0032 capture.

## 0b. Head 0041 refresh — Phase 4 P4-1 / D-07 group-average consolidation (2026-12-25, task-43)

Phase 4 P4-1 (`0041_group_average_consolidation`, 41 revisions) removed the repo-only
`costing.group_average_balance` mirror and consolidated the group-average cost object into the canonical
`(item, location_costing_group)` `item_cost` row (`location_id IS NULL`); `GET /api/v1/group-average-balances`
remains a derived read (same DTO). Fresh rebuild: `0011_costing` no longer compiles the mirror and 0041's
`DROP TABLE IF EXISTS` is a guarded no-op; upgrading a 0040 database drops the table, its indexes, CHECKs,
FKs, touch trigger and RLS policies while leaving `item_cost`/`cost_ledger_entry` untouched. Measured on a
disposable PostgreSQL 17 DB (dirty 0040 → 0041 upgrade, empty operational tables):

| Target / metric | At 0040 (task-38) | At 0041 (measured) |
|---|---|---|
| oracle tables | 288 | **287** (−`costing.group_average_balance`) |
| oracle FKs | 868 | **865** (−3 metadata FKs of the mirror) |
| oracle unique/PK constraints | 830 | **827** (−pk, tenant-id UQ, `uq_group_balance`) |
| oracle CHECK constraints | 561 | **559** (−2 mirror CHECKs) |
| oracle indexes | 1263 | **1258** (−5: 2 explicit + 3 constraint-backed) |
| oracle partitions | 48 + 3 | 48 + 3 (unchanged) |
| baseline `core_tables` / `core_partitions` | 87 / 57 | **86** / 57 |
| baseline `migration_only_fks` / `installed_fks` | 43 / 303 | 43 / **300** |
| baseline metadata FKs | 260 | **257** |
| RLS core parents (with / without) | 87 / 0 | **86 / 0** (172 core policies) |
| `validate_model.py` | 51/51; 87 tables; 114 edges / 101 pairs | **51/51; 86/86 tables; 51 entities, 69 relationships; 112 edges / 99 pairs** |

Measured baseline `--strict` (clean DB at 0041): exit 0 — `alembic=match core_tables=86/86
core_partitions=57/57 migration_fks=43/43 installed_fks=300/300`; probes 35 total, 35 ok, 0 unavailable,
0 error, 0 with rows. Oracle snapshot `phase2/expected-head-catalog.json`, `tools/phase2_oracle.py`
`EXPECTED_HEAD`, `tools/inventory_baseline.py` `TARGETS`, the model JSON/generated docs,
`verification/fk_edges.json` (2 mirror edges dropped; 43 migration-only rows unchanged) and
`validate_model.py` are refreshed for 0041. `audit.before.json` remains the untouched historical 0032
capture. C-10 now gates the canonical group `item_cost` row (`group_average_canonical_cost`) with no
mirror component; C-17 drops the retired `group_average_balance.status` rule. Evidence:
[../phase4/coststore.md](../phase4/coststore.md).

## 0c. Head 0042 refresh — Phase 4 P4-3 / D-09 source-document registry (2026-12-27, task-46)

Phase 4 P4-3 first slice (`0042_source_document_registry`, 42 revisions) adds the global `platform.source_document_type`
reference table (35 seeded source-doc codes; `code` PK, CHECK code format + domain, `(domain,is_active)` index, touch
trigger; no `tenant_id`/RLS/FK) outside the 86-table core, and wires `LedgerService.post` to validate source types and
write `LEDGER_SOURCE`/`LEDGER_REVERSAL` `platform.document_link` edges (legacy `source_doc_type`/`source_doc_id` columns
retained). Measured on a fresh disposable PostgreSQL 16 DB (empty operational tables): oracle **288 tables / 865 FKs /
828 unique-PK / 561 checks / 1260 indexes / 48 + 3 partitions** (Δ vs 0041: +1 table, +1 unique/PK, +2 checks, +2
indexes, 0 FKs); baseline `--strict` exit 0 — `alembic=match core_tables=86/86 core_partitions=57/57
migration_fks=43/43 installed_fks=300/300`, probes 35 total / 35 ok / 0 flagged; RLS core parents 86/86; the registry
has no RLS/policies (global like currency) and `platform_app` gets SELECT only when the role exists.
`tools/phase2_oracle.py` `EXPECTED_HEAD` and `phase2/expected-head-catalog.json` refreshed; baseline `TARGETS` unchanged
(86/57/43/257/300). Model **52 entities / 69 relationships / 86 core tables / 151 FK edges / 135 pairs / 43
migration-only** at the post-residual refresh (the Phase 2 appendix had been 112/99; the 0042 slice added no FK), `validate_model.py` **52/52 PASS**; `verification/fk_edges.json` refreshed by the later residual sweep;
`phase3_checks.py` **22/22** on the fresh DB. Evidence: [../phase4/provenance.md](../phase4/provenance.md).

## 0. Current-head refresh — head 0039 (2026-12-24, task-31 + 0039 follow-up)

This report body and [`audit.before.json`](audit.before.json) remain the **historical** Phase 0 capture at head
`0032_currency_global_writes` (not rewritten). The baseline tool/model and probe scope were refreshed for the
Phase 3A head **`0039_serial_projection_writers`** (chain: 0037 adds `inventory_ledger.transfer_order_stage_link`
as the 87th table + 4 stage-link FKs and the in_transit holder FK; 0038 adds 4 import-batch link FKs, no new
table, and the stage-link RLS fix; 0039 replaces the serial-projection trigger functions only — no
table/column/FK/check/index change, so counts are unchanged from 0038):

| Target | Previous tool `TARGETS` (Phase 2 head 0036) | Current head 0039 (measured on disposable Postgres) |
|---|---|---|
| core_tables | 86 | **87** (+`inventory_ledger.transfer_order_stage_link`, mapped to `TransferOrder`) |
| core_partitions | 57 | **57** (54 month + 3 default) |
| migration_only_fks | 43 | **43** (unchanged appendix list) |
| metadata_fks | 251 | **260** (303 installed − 43 migration-only) |
| installed_fks | 294 | **303** (+4 0037 stage-link/holder FKs, +4 0038 import-batch FKs) |

(The original Phase 0 body below describes the 0032 capture with 86 tables / 54 partitions / 218 metadata FKs /
261 installed FKs; those numbers are historical and not current.)

* `tools/inventory_baseline.py` `TARGETS`, expected-model notes and `inventory-data-model.json`
  `meta.counts` / `foreign_key_appendix.meta` / `physical_table_coverage` / `TransferOrder.source_tables` are
  updated to these values; `inventory-data-model/validate_model.py` now expects 87 tables and 984 runtime paths →
  **51/51 PASS**.
* **Probes re-scoped (review 11 MINOR-2, D-15/M-17):** `CNT-03` now flags a non-zero-snapshot count line only when
  its position has non-zero `IN_TRANSIT` stock **and no ON_HAND balance row** (a separate IN_TRANSIT balance at an
  ON_HAND-counted position is no longer flagged). `CNT-04` now requires `posted_transaction_id → T-20` for owned
  non-zero variance and accepts a **T-23** for consigned non-zero variance (consigned-only as the posted link;
  mixed via `source_doc_type='INVENTORY_COUNT'` / `source_doc_id=count.id`); zero-variance POSTED counts stay valid.
* **Measured clean-head run at 0039** (empty operational tables; same counts as 0038): `alembic=match core_tables=87/87
  core_partitions=57/57 migration_fks=43/43 installed_fks=303/303`, probes **38 ok / 0 unavailable / 0 error /
  0 with rows**; RLS **87/87 core parents enabled, 0 without** (174 core policies, 87/87 relations with RLS).
  A live gap surfaced by this refresh — 0037 created `inventory_ledger.transfer_order_stage_link` without RLS —
  was fixed by p3-ledger in 0038 (`_stage_link_rls_and_grants`, same tenant_isolation/system_tenant_read +
  `platform_app` grants as 0008). Test count: **93 pure unit** (+2 probe-scope tests), **1** CLI integration,
  **4** DB probe regression tests (5 skipped without `INVENTORY_BASELINE_TEST_DSN`). See
  [`../phase3/baseline.md`](../phase3/baseline.md) for commands, container/port and evidence.

The rest of this file is the historical 0032 narrative and is left unchanged (its 86/54/43/218/261-era numbers
describe that capture, not current head; `audit.before.json` is untouched).

---

## 1. What was delivered

| File | Purpose |
|---|---|
| [`../../tools/inventory_baseline.py`](../../tools/inventory_baseline.py) | Read-only Phase 0 baseline CLI: catalog capture, expected-vs-installed diff, 38 broken-state probes, deterministic-shaped JSON. |
| [`../../app/tests/unit/tools/test_inventory_baseline.py`](../../app/tests/unit/tools/test_inventory_baseline.py) | 90 pure unit tests (no database): DSN/redaction, expected model, partition bounds/diff, table/FK diffs, Alembic compare, read-only SQL guard, probe requirements/degradation, summary/strict/serializer. |
| [`../../app/tests/unit/tools/test_inventory_baseline_integration.py`](../../app/tests/unit/tools/test_inventory_baseline_integration.py) | Optional `integration`-marked CLI test; skipped unless `INVENTORY_BASELINE_TEST_DSN` points at a disposable migrated database. |
| [`audit.before.json`](audit.before.json) | **Demo** baseline from a clean, freshly migrated disposable PostgreSQL database (`inventory_phase0`), label `demo-clean-migrated`. Empty operational tables; migration-seeded reference rows only. |
| [`probe-smoke.seeded.json`](probe-smoke.seeded.json) | Compact evidence from a **separate synthetic scratch DB** (`inventory_phase0_seeded`, same disposable container) used only to show the probes detect seeded broken rows. Not production; not `audit.before`. |
| `BASELINE.md` | This file: exact commands, captured content, expected-vs-installed, probe list/results, remaining work, limitations. |

Write scope respected: only `tools/inventory_baseline.py`, `app/tests/unit/tools/**`, and
`inventory-data-model/phase0/**` were touched by this work. `app/` runtime code, `inventory-data-model/README.md`,
`GAP-REMEDIATION-PLAN.md` and other docs were not modified. No commit or push was made. Sibling file
[`KILL-SWITCHES.md`](KILL-SWITCHES.md) is separate work by another owner and was not verified by this tool.

---

## 2. Demo environment and exact run commands

The demo DB was a **new, unique, disposable** Docker container. No existing stack (including `inv-s0-gate`) or
other project container/database was used, queried, or stopped.

| Item | Value |
|---|---|
| Container | `inv-phase0-baseline-20261223114707` (`postgres:17-alpine`; local image cache has 17, not 16) |
| Port / database / user | `55430:5432` / `inventory_phase0` / `inventory` (password only in the throwaway container) |
| Alembic | 32 revisions `0001..0032` applied by the repo's own `alembic -c alembic.ini upgrade head`; head `0032_currency_global_writes` (~7.5 s) |
| Cleanup | Container removed after capturing both demo and smoke reports; scratch DBs were inside that container |

### 2.1 Commands (reproduce the clean demo)

```bash
cd /Users/jokubo/Documents/hive/scm_suite

# 1) disposable, uniquely named Postgres on a free port
NAME=inv-phase0-baseline-$(date +%Y%m%d%H%M%S)
docker run --rm -d --name "$NAME" \
  -e POSTGRES_USER=inventory \
  -e POSTGRES_PASSWORD=phase0_baseline_pw \
  -e POSTGRES_DB=inventory_phase0 \
  -p 55430:5432 postgres:17-alpine

# 2) apply the current migration chain from this repo
export DATABASE_URL='postgresql+asyncpg://inventory:phase0_baseline_pw@127.0.0.1:55430/inventory_phase0'
alembic -c alembic.ini upgrade head

# 3) read-only baseline (the tool normalises the +asyncpg SQLAlchemy URL for asyncpg)
python3 tools/inventory_baseline.py \
  --output inventory-data-model/phase0/audit.before.json \
  --label demo-clean-migrated --pretty

# 4) cleanup
docker rm -f "$NAME"
```

### 2.2 Command for the real target database (still to be run)

```bash
export DATABASE_URL='postgresql://<read-only-role>:<password>@<target-host>:5432/<database>'
# or pass --dsn explicitly; the password is never written to the report (redacted as ***)
python3 tools/inventory_baseline.py \
  --output inventory-data-model/phase0/audit.before.target.json \
  --label target-before --pretty
```

Take the backup/snapshot **first** (this tool does not back anything up), prefer a read-only role and/or a restored
copy, and do not overwrite the committed demo `audit.before.json` with a target run.

### 2.3 CLI flags and exit codes

| Flag | Meaning |
|---|---|
| `--dsn` | DSN; default `$DATABASE_URL`, then `$ALEMBIC_DATABASE_URL`. `postgresql+asyncpg://` / `+psycopg2://` / `postgres://` are normalised to `postgresql://` for asyncpg. |
| `--output` | Required path for JSON; written via temp file + replace. |
| `--row-counts` / `--no-row-counts` | Exact `COUNT(*)` per installed relation; default enabled; `--no-row-counts` records `row_count=null`, `row_count_status="skipped"`. |
| `--pretty` | Indented JSON; shape and sorted key/list order are identical to compact output. |
| `--label` | Free-text label stored in the report (e.g. `demo-clean-migrated`, `target-before`). |
| `--strict` | Exit `1` unless model diffs + Alembic match, every probe is executable (`status="ok"`), and every probe count is zero. Gate for **after** repair, not the as-built baseline. |
| `--model` | Expected model artifact (default `inventory-data-model/inventory-data-model.json`). |
| `--versions-dir` / `--repo-head` | Alembic versions directory used to discover the repo head (default `app/migrations/versions`), or an override. |
| `--sample-limit` | Max sample ids per probe (1..100, default 10). |
| `--statement-timeout-ms` / `--connect-timeout` | Session statement timeout (default 30000 ms) and connection timeout (default 15 s). |
| `--quiet` | Suppress the one-line stdout summary. |

Exit codes: `0` baseline captured (probe findings do not fail the default run); `1` `--strict` condition failed;
`2` usage, connection, catalog-query, output-write failure, or the read-only guarantee could not be confirmed.
No partial report is written on a fatal error.

Observed CLI checks on the demo DB:

* `--strict` on the clean DB → exit `1`, reasons `CNT-01`/`CNT-02` unavailable (the two columns do not exist at
  `0032`). This is intentional: strict is a post-repair gate.
* `--no-row-counts` → exit `0`; 374/374 relations `row_count=null`, `row_count_status="skipped"`.
* Bad connection (`127.0.0.1:1`) → exit `2`, `connection failed: ConnectionRefusedError: ...`; password not echoed;
  no output file created.
* Missing DSN → exit `2`, `no database DSN: pass --dsn or set DATABASE_URL`.
* Bad `--sample-limit 0` → argparse error, exit `2`.

---

## 3. Read-only enforcement and scope

The report includes a `read_only` block and `tool.read_only=true`. On the demo run the observed state was
`transaction_read_only=on`, `default_transaction_read_only=on`, `transaction_isolation=repeatable read`,
`writes_issued=false`.

How it is enforced:

1. asyncpg connection startup `server_settings` requests `default_transaction_read_only=on`,
   `statement_timeout=<ms>`, `timezone=UTC`, `application_name=inventory_baseline`.
2. All captures (catalog, row counts, probes) run inside one explicit
   `REPEATABLE READ READ ONLY` transaction (`conn.transaction(isolation="repeatable_read", readonly=True)`).
3. The tool **refuses to continue** unless `current_setting('transaction_read_only')` is observed as `'on'`.
4. Every statement the tool issues is a `SELECT`/catalog read. Probe SQL is checked by
   `assert_read_only_sql()` (single statement, starts `SELECT`/`WITH`, rejects DML/DDL keywords) and the probe
   SQL is embedded in the report for inspection. `SET`/DDL/DML are never issued by the tool.
5. No backup, restore, ALTER, DDL, or data mutation is performed. The session settings above are not database
   writes.

This is a PostgreSQL-enforced read-only transaction, not just a convention. The connecting role should still be
granted `CONNECT`, schema `USAGE` and `SELECT` only. Catalog detail is subject to role visibility; grants/policies
are recorded as unavailable rather than crashing if the role cannot read them (`grants.available=false`). With a
role lacking `SELECT` on a relation, that table's row count is recorded as `row_count_status="error"` with
`row_count=null` and the run continues.

---

## 4. What the report captures

Top-level keys of `audit.before.json` (deterministic shape, sorted keys/lists; `generated_at` is the only
time-varying value):

| JSON path | Contents |
|---|---|
| `report_schema`, `tool`, `label`, `generated_at`, `observational_only`, `disclaimer`, `limitations` | Identity, explicit observational disclaimer and limitations. |
| `read_only` | Enforcement mechanisms and observed `transaction_read_only` / default / isolation / timeout / `writes_issued=false`. |
| `database` | `current_database()`, database OID, current/session user, `server_version`/`server_version_num`/full `version()`, encoding, `datcollate`/`datctype`, timezone (UTC), server address/port, `pg_is_in_recovery()`, `application_name`, redacted DSN (`postgresql://inventory:***@host:port/db`). No password. |
| `alembic_version` | `version_table`, `installed` rows, discovered `repo_head`, `status`/`reason`. |
| `model_expected` | Expected model source, targets (86 core tables / 54 core partitions / 43 migration-only FKs / 218 metadata FKs / 261 installed FKs), artifact counts, target consistency. |
| `installed` | `summary`, per-schema counts, **all** user relations with row counts/RLS flags/column counts; all partitions; **core-schema** constraints, indexes, triggers, RLS policies and aggregated grants; whole-database catalog counts by schema (`catalog_by_schema`). |
| `expected_vs_installed` | `core_tables`, `core_partitions` (per-parent counts, bounds, serial window), `migration_only_fks` (per-name definition compare), `fk_totals`. Reports missing / extra / unknown rather than assuming. |
| `probes` | `summary` (ok / unavailable / error / flagged ids) and `items` with id, category, title, plan refs, description, status, count, ordered sample ids, count SQL, sample SQL, interpretation, reason. |
| `summary` | Compact expected/installed/diff/Alembic/probe result and verdict `baseline_captured_observational_only`. |

### 4.1 Catalog scope and demo counts

* **All** installed user relations (`relkind r/p`) are inventoried and row-counted: **374** relations across **15**
  schemas = 282 plain tables + 6 partitioned parents + 86 partitions.
* **Core model (six schemas: `consigned`, `costing`, `counts`, `inventory_ledger`, `item_master`,
  `traceability`)** = 86 core tables + 54 core partitions = 140 relations. Catalog **detail items** are captured for
  these six schemas only; all other schemas get counts in `installed.catalog_by_schema` so the report stays usable.
* Outside the core model: 202 non-partition relations (199 plain tables + 3 partitioned parents) + 32 partitions
  (`platform.audit_event` 4, `platform.outbox_event` 4, `replenishment.demand_history` 24) — inventoried, not a diff
  failure. `expected_vs_installed.core_tables.unknown` is `[]` (extras are listed under `extra`).
* Demo catalog detail (core schemas): constraints **1018** (754 local + 264 inherited partition copies; local:
  255 check, 261 FK, 85 PK, 153 unique), indexes **696** (385 unique, 139 primary, 0 invalid; 639 btree / 57 brin),
  triggers **160** (all enabled; 54 inherited), **172** core RLS policies (572 all-schema), grants aggregated into
  **140** (table, grantee) items from 1120 core grant rows (2992 all-schema grant rows).
* RLS: **86/86 non-partition core tables have RLS enabled**, 0 forced, 0 core parents without RLS. The 54
  partition children report `relrowsecurity=false` at catalog level and rely on the parent's RLS; the report's
  `rls.summary` records both counts. Grants: core grantee `inventory` (owner default ACLs), no PUBLIC grants;
  this is owner-role output and does **not** prove production role/RLS semantics.
* Row counts: 374/374 captured, 0 errors, 0 skipped (demo run with row counts on). Only 15 relations have rows
  (migration reference seeds); the six core references with seed rows are `costing.cost_category` (7),
  `inventory_ledger.inventory_reason_code` (8), `item_master.item_category` (4),
  `item_master.item_type_definition` (24), `item_master.uom` (7), `item_master.uom_type` (3). All operational
  transaction/document/projection tables are empty in the demo DB.
* The JSON is ~1.4 MB pretty because the core catalog detail is embedded (constraints+indexes dominate). Compact
  output has the same shape/order.

### 4.2 Expected model sources

* Core table names and the 43 migration-only FK definitions come from
  [`../inventory-data-model.json`](../inventory-data-model.json) (`physical_table_coverage`,
  `foreign_key_appendix.migration_only_fks`), cross-checked against the artifact meta counts
  (218 metadata + 43 migration-only = 261 installed FKs).
* The 54 core partitions are derived from migration DDL constants in the tool: `0011_costing.py`
  (24 months x `cost_ledger_entry` + `cost_layer_consumption`, 2026-01..2027-12) and `0013_numbered_inventory.py`
  (6 months of `serial_number_history` from migration time). Serial window is anchored at the earliest installed
  serial partition; the demo window is 2026-12..2027-05.
* `installed_fk_total_expected=261` is compared against local FK constraints on the six core schemas with
  `pg_constraint.conparentid = 0`; inherited partition copies (132 raw rows on the demo) are excluded from the
  total and listed in the snapshot with `inherited=true`.

---

## 5. Expected vs installed — demo result

| Check | Expected | Installed | Result |
|---|---|---|---|
| Core tables (86-table model) | 86 | 86 | **match** — missing 0, extra 0, unknown 0; 202 outside-model relations counted separately |
| Core partitions | 54 | 54 | **match** — missing 0, extra 0; per parent 24 / 24 / 6; all bounds equal expected |
| Migration-only FKs (by name + child/target columns + on_delete) | 43 | 43 matched | **match** — 0 missing, 0 definition mismatches; 218 other installed local FKs |
| Installed local core FK total (`conparentid=0`) | 261 | 261 | **match**, delta 0 (218 metadata + 43 migration-only) |
| Alembic | repo head `0032_currency_global_writes` | `0032_currency_global_writes` | **match** |
| RLS on core parent tables | — | 86/86 enabled, 0 without | recorded (not a gate in this tool) |
| Probes | — | 38 total | 36 `ok` with count 0, 2 `unavailable`, 0 `error`, 0 rows flagged |

Demo partition serial detail: `window_start=2026-12`, `window_end=2027-05`, 6 contiguous
`serial_number_history_YYYYMM` partitions, all bounds match. Demo core table order/sets match the artifact's
86 tables exactly; the 3 extra partitioned parents (`platform.audit_event`, `platform.outbox_event`,
`replenishment.demand_history`) are outside the core model.

**Interpretation:** the demo confirms the tool's expected-model comparison and catalog capture against the current
migration head. It does **not** mean production matches; the target DB must be measured.

---

## 6. Baseline probes

38 read-only probes cover the Phase 0 known broken states (a)-(g), including review-06 additions. Each probe has:
required tables/columns checked against the captured catalog **before** querying; if a table/column is absent
from the installed revision → `status="unavailable"` with `reason` (no crash, no false zero); otherwise a `COUNT(*)`
and up to `--sample-limit` deterministic sample ids from `ORDER BY 1`; a per-probe savepoint so a query error is
recorded as `status="error"` without aborting the baseline. `sql` and `sample_sql` are included in each item.

Legend: **demo** = clean migrated DB (all operational tables empty); **smoke** = separate synthetic seeded scratch
DB with fixed-UUID broken rows per probe. Smoke is evidence that probes detect seeded states; it is not a gate.

| ID | Probe (what it flags) | Plan refs | Demo | Smoke |
|---|---|---|---|---|
| IMP-01 | POSTED import rows without a real linked ledger transaction | R-01, R-08, C-12, M-21, G-06 | 0 | 2 |
| IMP-02 | POSTED import batches with no row linked to a real transaction | R-01, C-12, M-21, G-06 | 0 | 2 |
| IMP-03 | POSTED import batches whose counts or row states do not match POSTED | R-08, C-12, G-06 | 0 | 1 |
| IMP-04 | POSTED import batches containing INVALID or FAILED rows | R-01, R-08, C-12 | 0 | 1 |
| COST-01 | POSTED cost revaluations without a T-24 transaction or cost-ledger effect | R-02, C-11, G-07 | 0 | 1 |
| COST-02 | POSTED COGS adjustments without a T-25 transaction or cost-ledger effect | R-02, C-11, G-07 | 0 | 1 |
| COST-03 | POSTED landed costs without a T-26/T-27 transaction or allocation | R-02, C-11, F-03 | 0 | 1 |
| CNT-01 | Count snapshots without a captured UoM | M-01, M-07, C-13, I-11 | unavailable | unavailable |
| CNT-02 | Count snapshots without a qty_class | M-17, I-11, C-13 | unavailable | unavailable |
| CNT-03 | Count lines exposed to an IN_TRANSIT balance at the same position | M-17, G-11, C-13 | 0 | 2 |
| CNT-04 | POSTED counts with non-zero variance but no T-20 transaction | C-13, C-11, D-05 | 0 | 1 |
| TO-01 | Transfer orders with activity but no discoverable T-10/T-11 stage transaction | M-14, G-14, C-18 | 0 | 2 |
| TO-02 | Transfer orders with activity but NULL posted_transaction_id | M-14, G-14, C-18 | 0 | 1 |
| TO-03 | Transfer orders fully received but receipt_status is still PARTIALLY_RECEIVED | M-16, C-09, C-18 | 0 | 1 |
| TO-04 | In-transit rows with zero remaining quantity but status PARTIALLY_RECEIVED | M-16, C-09, C-11 | 0 | 1 |
| PRJ-01 | Balances with populated qty_backordered | M-08, G-20 | 0 | 1 |
| PRJ-02 | Balances with populated qty_on_order | M-08, G-20 | 0 | 1 |
| PRJ-03 | On-hand balances with zero value_base | M-08, G-20 | 0 | 1 |
| PRJ-04 | Lot balances with populated qty_committed | M-08, C-05, G-20 | 0 | 1 |
| PRJ-05 | Lot balances with expiry_date populated | M-08, C-05 | 0 | 1 |
| PRJ-06 | In-transit rows with value_base or expected_receipt_date populated | M-08, C-09 | 0 | 1 |
| PRJ-07 | Transfer-order lines with populated qty_closed | M-08, M-14, G-14 | 0 | 1 |
| PRJ-08 | Transfer orders with non-default in_transit_ownership | M-08, M-14, C-09 | 0 | 1 |
| MFG-01 | WIP CLOSE transactions left in DRAFT | M-22, C-19, F-12 | 0 | 1 |
| MFG-02 | T-19 transactions that are not value-only (qty <> 0 or value = 0) | M-22, C-19, I-04 | 0 | 1 |
| MFG-03 | Closed WIP work orders without a T-19 close transaction | M-22, C-19 | 0 | 1 |
| MFG-04 | Closed work orders that still carry residual WIP value | M-22, C-19 | 0 | 1 |
| MFG-05 | Outstanding WORK_ORDER commitments after close/cancel/full issue | M-22, C-19, M-10, G-10 | 0 | 1 |
| MFG-06 | Closed/cancelled/void work-order components still showing committed quantity above issued | M-22, C-19, M-10 | 0 | 1 |
| MFG-07 | WIP CLOSE docs marked POSTED without a T-19 transaction | M-22, C-19, C-11 | 0 | 1 |
| FISC-01 | Ledger transactions with NULL fiscal_period_id | M-23, C-20, INV-14 | 0 | 2 |
| FISC-02 | Ledger transactions with inconsistent backdate/period-shift flags | M-23, C-20, INV-14 | 0 | 1 |
| FISC-03 | Cost ledger entries with NULL fiscal_period_id | M-23, C-20, R-3 | 0 | 1 |
| FISC-04 | Cost variances with NULL fiscal_period_id | M-23, C-20, R-3 | 0 | 1 |
| FISC-05 | Landed costs with NULL fiscal_period_id | M-23, C-20, R-3 | 0 | 1 |
| CV-01 | ACTIVE cost versions with on-hand standard cost and no POSTED T-24 revaluation | M-24, C-21, F-22, INV-19 | 0 | 1 |
| CV-02 | More than one ACTIVE cost version for a tenant | M-24, C-21 | 0 | 2 |
| CV-03 | Cost versions in status SUPERSEDED | M-24, C-21 | 0 | 1 |

### 6.1 Demo result

* 38 probes: **36 `ok` with count 0**, **2 `unavailable`**, 0 `error`, 0 probes with rows, `rows_flagged_total=0`.
* `CNT-01` unavailable: `missing column counts.inventory_count_snapshot.uom_id`.
  `CNT-02` unavailable: `missing column counts.inventory_count_snapshot.qty_class`.
  This is the correct graceful-degradation record of M-01/M-07/M-17 at Alembic head `0032`; it is **not** a zero
  finding and `--strict` treats it as a failure.
* Every other probe executed `SELECT` successfully against the clean schema; all counts are zero because the
  operational tables are empty. The non-zero row counts in the demo are migration reference seeds only.

### 6.2 Seeded probe smoke validation

To show the SQL is not vacuously false, a **separate scratch database** (`inventory_phase0_seeded`, same disposable
container, same migrations) was seeded with synthetic fixed-UUID rows exercising every probe: 2 import batch
scenarios, POSTED revaluation/COGS/landed docs with NULL links, an IN_TRANSIT balance at a counted position, a
non-zero-variance POSTED count, transfer orders with activity/no stage txn/partial receipt state, all unowned
projection columns populated, a CLOSED WIP work order with residual value/DRAFT+POSTED close docs/T-19 violating
value-only, a WORK_ORDER commitment leak, NULL fiscal period/backdate flags in the four tables, and cost-version
T-24/supersede cases.

Result (`probe-smoke.seeded.json`): **all 36 executable probes flagged the seeded rows** (42 rows total) and every
count matched the expected seed count; `CNT-01`/`CNT-02` remained `unavailable`. CNT-03 = 2 because both seeded
count lines shared the exposed IN_TRANSIT position. The smoke DB/report is synthetic and was not committed as an
audit; only the compact expected-vs-actual evidence is kept.

---

## 7. Tests, lint, and exact commands/results

Run from the repo root with the existing Python environment (`python3` 3.12.4):

```bash
# unit subset (no database required)
python3 -m pytest app/tests/unit/tools -m "not integration" -q -p no:xdist -o addopts=""
# -> 90 passed, 1 deselected in 0.13s

# optional integration test against the disposable migrated demo DB
INVENTORY_BASELINE_TEST_DSN='postgresql://inventory:phase0_baseline_pw@127.0.0.1:55430/inventory_phase0' \
  python3 -m pytest app/tests/unit/tools/test_inventory_baseline_integration.py -q -p no:xdist -o addopts=""
# -> 1 passed in 1.14s

# without INVENTORY_BASELINE_TEST_DSN the integration test is skipped
python3 -m pytest app/tests/unit/tools -q -p no:xdist -o addopts=""
# -> 90 passed, 1 skipped in 0.26s

ruff check tools/inventory_baseline.py app/tests/unit/tools/
# -> All checks passed!

python3 -m py_compile tools/inventory_baseline.py
# -> OK
```

The unit suite covers: DSN normalisation/redaction; expected-model loading (86/43/218/261) and missing-artifact
degradation; 48 costing partition names/bounds + 6 serial months = 54; table diff (missing/extra/outside/partition
exclusion); partition diff (missing/extra/bad bound/serial gap); migration-only FK diff (name/columns/target/
on_delete); 261 local-FK total; Alembic compare; every probe's generated count/sample SQL begins with `SELECT`,
has `ORDER BY 1 LIMIT n` and passes the read-only guard; write/multi-statement SQL rejection; requirement preflight
and unavailable degradation; probe summary; stable deterministic serializer (Decimal/UUID/set/NaN); strict-failure
classification; installed-section and grant aggregation; parser defaults; repo head discovery.

The integration test is marked `@pytest.mark.integration` and skips without `INVENTORY_BASELINE_TEST_DSN`. It
asserts the CLI exits 0, the read-only flags were observed, 86/54/43/261 match, and `CNT-01`/`CNT-02` are
`unavailable` at `0032`. It should only ever point at a disposable database.

---

## 8. What is *not* proven / limitations

* **Demo ≠ production.** `audit.before.json` here comes from an empty, clean, freshly migrated DB. All demo zero
  probe counts are expected from empty tables; the real target row prevalence is unknown until a target run.
* **Observational, not a gate.** Zero count = no row matched that probe in this snapshot. It does not prove
  correctness and is not the corrected C-01..C-21 reconciliation suite (C-01..C-18 except the probed slices,
  full grain/value/bin/lot/serial/cost checks, seeded fixture matrix C-02a/b etc. are future work).
* Probe SQL encodes the **as-built** gaps at `0032`. After Phase 2/3 fixes some probes become `unavailable`
  (e.g. if columns change) or need updating; `--strict` is intended for a deliberate post-repair state.
* One `REPEATABLE READ` snapshot does not block writers; concurrent changes after the snapshot are not seen.
* Row counts are exact `COUNT(*)` per relation; parent counts include partition rows, and parents + partitions are
  both listed (do not sum them naively). Large tables may time out; per-table errors are recorded and do not abort
  the run (`--statement-timeout-ms` adjusts). Demo: 374/374 ok.
* Catalog detail is scoped to the six core schemas; other schemas are counted by schema only. Metadata FK names
  are not compared individually — the 261 local-FK total checks the 218 metadata count. Expected FK diff reports
  missing/mismatched migration-only FKs by name; extra FKs are only inferable from the total delta.
* RLS/grants: flags come from `pg_class`; policies from `pg_policies`; grants from `pg_class` ACLs including
  owner default ACLs. Role membership, column privileges, multiple roles per grantee, and policy semantics are
  not evaluated. Restricted roles may see fewer catalog rows; grants/policies degrade to `available=false`.
* No backup/restore, no kill-switch verification by this tool, no owner assignment, no production mutation. The
  kill-switch implementation is a sibling Phase 0 artifact ([`KILL-SWITCHES.md`](KILL-SWITCHES.md)); its
  verification on the target is separate.
* Alembic comparison uses the repo versions directory (or `--repo-head`), not a DB-verified migration chain;
  installed rows are read from the first `alembic_version` table found.
* The tool only reports grants/policies it can read; "where accessible" is explicit in the report.

---

## 9. What remains for the real target DB and Phase 0 exit

The Phase 0 **tooling** and a **demo** baseline are delivered. The following are **not done** and require the real
target environment/owners:

1. **Backup/snapshot** the target database and confirm restore/rollback ownership; the tool does not do this.
2. **Run the baseline on the target** (or a restored copy) with a read-only role/copy and save it under a
   target label, e.g. `audit.before.target.json`; do not overwrite the demo file. Confront the real installed
   counts with the expected 86/54/43/261 and investigate any missing/extra partitions, FK mismatches or Alembic
   drift. Unknown production schema drift would show as missing/extra/delta.
3. **Triage flagged probes into review queues**: imports (R-01/R-08), cost docs (R-02), TO stage links/never
   RECEIVED (M-14/M-16), WIP close/WO commitment drift (M-22), NULL period/backdate fields (M-23), cost versions
   without T-24/supersede (M-24), counts qty-class/UoM exposure (M-17), unowned projections (M-08). Enumerate
   affected rows (the report gives counts + sample ids + SQL; scale the samples to full lists before repair).
   Do not auto-repair ambiguous rows.
4. **Name owners**: DBA/data-repair, release/rollback, finance sign-off, security/RLS; D-01..D-15 decision
   owners/deadlines; freeze table names. Assign one writer/reconcile or retire for each projection.
5. **Verify the effective freeze/kill switches on the target** (separate workstream; not this tool), keep reads
   open for measurement, and record where switches are enabled.
6. **After repair**: re-run as `audit.after.json`; consider `--strict` only when schema fixes are in and the
   deliberate exceptions (e.g. documented zero-variance counts, zero-residual WIP) are resolved/signed. Build and
   run the seeded fixture suite and the full corrected C-01..C-21 before claiming zeros; then update the `0`-based
   gates and owners.

### Phase 0 exit criteria assessment

| Criterion (GAP Rev 2 Phase 0) | Status |
|---|---|
| Installed-schema baseline tool + expected-vs-installed diff exists | **Met** (tool, unit tests, demo on clean migrated DB). |
| `audit.before` exists | **Met only as a clearly labelled clean-DB demo**, not yet for production/target. |
| Installed baseline includes unwritten ledger columns / WIP / WO commitment / cost-version rows | **Met in tool + demo**: FISC-01..05, MFG-01..07, CV-01..03; `fiscal_period_id` null counts are executable; snapshot UoM/qty_class correctly `unavailable` at `0032`. |
| Kill switches verified | **Not by this tool**; see sibling `KILL-SWITCHES.md` workstream. |
| Affected rows enumerated / repairs staged | **Not yet** — demo DB is empty; target enumeration still to run. |
| Backup + owners named; no production mutation | **Not yet** (no production access used; no mutation made by this work). |

So: **Phase 0 baseline tooling is complete and tested; the Phase 0 exit is not yet met for the real target** until
the target backup/audit, row triage, freeze verification and owner assignments are done.

---

## 10. Cleanup statement

The disposable container `inv-phase0-baseline-20261223114707` (and its two scratch databases
`inventory_phase0`, `inventory_phase0_seeded`) was removed with `docker rm -f` after the reports were captured.
No other container/database was touched. The committed JSON files are static artifacts from that run and can be
regenerated with the commands in §2.1 (UUIDs/sample ids in the smoke file are synthetic fixed ids, not production).


## 0d. Head 0043 refresh — Phase 4 P4-4a partition defaults (2026-12-28, task-54 + closure batch)

Phase 4 P4-4a (`0043_partition_defaults`, 43 revisions) adds DEFAULT partitions and monthly maintenance functions for the
three previously uncovered partitioned parents (`platform.audit_event`, `platform.outbox_event`,
`replenishment.demand_history`), seeds `platform.partition.maintenance` / `replenishment.partition.maintenance`, makes
`ledger.partition.maintenance` a real handler, and switches C-16/oracle/baseline to a **minimum-coverage + contiguous
extension** policy. Measured on fresh disposable PostgreSQL 17.12 (`inv-p4close-pg`): oracle **ORACLE MATCH — 288
tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes / 72 fixed month partitions (0 extensions) / 14 anchored /
6 DEFAULT = 92 total**; baseline `--no-row-counts --strict` exit 0 — `86/86 core tables, 57/57 core partitions (minimum),
43/43 migration-only, 300/300 installed, 35/35 probes`; `phase3_checks` **22/22 PASS**; `provenance_checks` **8/8 gates +
3 report-only PASS**; `validate_model.py` **52/52**; chain guard 43 revisions. Worker registry: 59 seeded / 49
implemented / 10 no-op. Partition maintenance requires the owner/migration DB role (not `platform_app`); runbook in
[../phase4/partition-volume.md](../phase4/partition-volume.md) §9. Evidence: [../phase4/PHASE4-STATUS.md](../phase4/PHASE4-STATUS.md),
[../verification/18-phase4-closure-review.md](../verification/18-phase4-closure-review.md).
