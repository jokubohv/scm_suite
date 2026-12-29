# Phase 4 — P4-4 / D-01 partition & volume decision

**Date:** 2026-12-27 (audit; P4-4a closure 2026-12-28) · **Head:** `0042_source_document_registry` (audit) → `0043_partition_defaults` (P4-4a closure)
**Scope:** P4-4 (D-01 partitioning / volume) for the Phase 2 core inventory parents. Read-only audit; **no runtime/schema changes**.
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL 17.12 only (container `p4-audit-pg`, removed after the runs); `inv-s0-gate` untouched; fresh-rebuild path (SCM data disposable; no real copy available for volume sampling).
**Related:** [PHASE4-PLAN.md](PHASE4-PLAN.md) P4-4, [PHASE3/DECISIONS.md](../phase3/DECISIONS.md) D-01, [OPEN-DECISIONS.md](../phase3/OPEN-DECISIONS.md), [GAP-REMEDIATION-PLAN.md](../GAP-REMEDIATION-PLAN.md) M-12/R-07/C-16/Phase 4.

> **P4-4a closure (2026-12-28, head `0043_partition_defaults`):** the operational residuals recorded in
> §6 items 1–3 and 6 are now resolved: DEFAULT partitions + maintenance functions exist for **all six**
> partitioned parents, real worker handlers and seeded jobs cover costing/traceability, platform and
> replenishment, `tools/ensure_partitions.py` covers all six, and C-16/oracle/baseline use a
> minimum-coverage policy that accepts contiguous maintenance extensions. See **§9** for the P4-4a
> implementation, counts, tests and remaining operational notes. Sections 1–8 below are retained as the
> original P4-4 audit record (fresh rebuild at 0042).

## 1. Decision (D-01 confirmed)

**Keep the current partition scheme:**
1. **Keep** the three Phase 2 core parents and their **one DEFAULT partition each**:
   `costing.cost_ledger_entry` (`effective_date`), `costing.cost_layer_consumption` (`created_at`),
   `traceability.serial_number_history` (`occurred_at`).
2. **Keep** monthly RANGE partitions and the job-safe maintenance functions
   (`costing.ensure_month_partitions`, `traceability.ensure_month_partitions`) plus `tools/ensure_partitions.py`.
3. **Do not partition or repartition `inventory_ledger.*` or the cost journals without real production
   volume evidence.** No production volume data exists in this repo/task (fresh-rebuild path), and the
   fresh DB gives no growth/latency signal that would justify the partition-key compromise (the costing
   unique keys already have to include the partition key; ledger tables do not).
4. **Do not claim maintenance is automated.** The functions/CLI/tests exist, but **no scheduled handler
   invokes them for the three actual parents**; the two seeded monthly partition jobs are documented
   no-ops. This is recorded as **P4-4a residual** (see §6), not fixed in this audit (no runtime edits in
   scope; and wiring them requires a gate/expected-catalog policy first — see §5.3).
5. **Repo-wide correction:** the database has **six** partitioned parents, not three. The three additional
   parents (`platform.audit_event`, `platform.outbox_event`, `replenishment.demand_history`) have **no
   DEFAULT partition and no maintenance function/CLI coverage**; out-of-window inserts hard-fail (proved
   in §5.4). Recorded as P4-4a residual — recommend a separate signed follow-up rather than silently
   expanding D-01's scope.
6. **Volume proxy decision:** revisit partitioning only when production row counts / growth / query
   latency justify it; for the current empty/disposable DB the partition footprint is ~5.2 MB for the
   57 core partitions and the unpartitioned ledger parent tables are small (0 rows, 72/56/48 kB for
   transaction/line/balance). No ledger repartition now.

No NetSuite partitioning concept exists in the SCM help set; this is an internal physical-design
decision (see §4).

## 2. Current scheme (core Phase 2 parents)

| Parent | Partition key | Monthly window | DEFAULT | Partitions | Unique keys carrying partition key | Empty footprint (children) |
|---|---|---|---|---|---|---:|
| `costing.cost_ledger_entry` | `effective_date` (date) | 2026-01 .. 2027-12 (24) | `cost_ledger_entry_default` | 25 | PK `(id, effective_date)`; `uq_entry_seq (tenant_id, entry_seq, effective_date)`; `uq_entry_line_run (tenant_id, inventory_transaction_line_id, movement_type, cost_run_id, effective_date)` NULLS NOT DISTINCT | 2,600 kB |
| `costing.cost_layer_consumption` | `created_at` (timestamptz) | 2026-01 .. 2027-12 (24) | `cost_layer_consumption_default` | 25 | PK `(id, created_at)`; `uq_consumption_seq (tenant_id, cost_layer_id, consumption_seq, created_at)` | 2,000 kB |
| `traceability.serial_number_history` | `occurred_at` (timestamptz) | **6 contiguous months anchored at migration apply month** (fresh rebuild 2026-12-28 UTC → 2026-12 .. 2027-05) | `serial_number_history_default` | 7 | PK `(id, occurred_at)`; `uq_serial_number_history_tenant_id_id (tenant_id, id, occurred_at)` | 616 kB |

Total core: **57 partitions** (24 + 24 + 6 month partitions + 3 DEFAULT). All three parents: **0 rows**
and **0 DEFAULT rows** on the fresh-rebuild DB; total empty footprint **~5.2 MB**. Costing parents have
7/5 indexes and 3/2 unique indexes respectively.

Fresh-rebuild measurements: oracle `288 tables / 865 FKs / 828 unique/PK / 561 checks / 1,260 indexes /
48 costing partitions + 3 default partitions` — **ORACLE MATCH**; baseline strict exit 0
(`core_tables 86/86`, `core_partitions 57/57`, `migration_only_fks 43/43`, `installed_fks 300/300`,
probes 35/35 ok); `phase3_checks --checks C-16` **PASS** (partition_coverage 0 violations,
rows_outside_partitions 0).

## 3. Maintenance implementation & scheduler wiring

### 3.1 Present and working
- **SQL functions** (migration `0036_default_partitions`): `costing.ensure_month_partitions(date,date)`,
  `costing._ensure_month_partition(text,text,text,date,date,text,text)`, `traceability.ensure_month_partitions(date,date)`,
  `traceability._ensure_month_partition(...)`. They take `pg_advisory_xact_lock(hashtext(...))`, are
  idempotent, create `<table>_YYYYMM` `FOR VALUES FROM (month) TO (next month)`, and when a requested
  month has rows in DEFAULT they detach DEFAULT → create partition → insert rows through the parent →
  delete from DEFAULT → re-attach DEFAULT in one transaction. They never delete documents.
- **CLI:** `tools/ensure_partitions.py` wraps both functions in one transaction, strips `+asyncpg`,
  supports `--from-month`, `--through-month`, `--dry-run` (sets `transaction_read_only = on`),
  `--json`, `--timeout-ms`; defaults to current UTC month .. next month (`--from-month` + 2 months when
  only `--from-month` is given). Fails clearly if the functions are missing.
- **Tests:** `app/tests/migrations/test_0036_default_partitions.py` (**3 passed** at head 0042) covers
  catalog, month routing, DEFAULT capture, maintenance moving rows, idempotency, CLI dry-run/run,
  downgrade preflight and re-upgrade. New unit tests: `app/tests/unit/tools/test_ensure_partitions.py`
  (**15 passed**); new read-only audit tests: `app/tests/integration/phase4/test_phase4_partition_audit.py`
  (**4 passed**).

### 3.2 Not wired (evidence)
- `platform.job_definition` has two enabled monthly partition jobs:
  `ledger.partition.maintenance` → cron `0 3 1 * *`, handler `inventory_ledger.partition.maintenance`;
  `procurement.partition.maintenance` → cron `0 4 1 * *`, handler `procurement.partition.maintenance`.
- In `app/core/jobs/handlers.py` both are `_noop(...)` with reason
  `"no partitioned ledger parent tables exist in the current schema; migrations own partition DDL"` /
  `"no partitioned procurement parent tables exist in the current schema; migrations own partition DDL"`
  (`handlers.py:1028-1033`, `:1109-1114`); `app/core/jobs/registry.py` resolves them as `JobKind.NOOP`.
- **No** seeded job, worker handler, cron, compose/Makefile target or script calls
  `costing.ensure_month_partitions` / `traceability.ensure_month_partitions` / `tools/ensure_partitions.py`
  (grep across `app`, `tools`, `ops`, `scripts`, `Makefile`, `docker-compose*.yml`: only migration 0036,
  the migration test, the CLI, and the new unit/audit tests).
- Default CLI dry-run on the fresh head DB (current UTC month 2026-12): window `2026-12..2027-01`,
  `missing_before=[]`, `existing_in_range` = 6 partitions (`*_202612`, `*_202701` for the 3 parents).
  So current-month traffic is covered on this rebuild, but coverage is not maintained automatically.

**Consequence:** "monthly maintenance" is currently an **operator/external-cron action** with a tested
CLI + SQL functions, not a running job. The plan/status must say this explicitly.

## 4. NetSuite references (no partitioning authority)

NetSuite's SCM documentation referenced for P4-4 describes inventory workflows/quantities, not physical
partitioning, retention or table maintenance:
- [Inventory Transfer Orders](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html):
  transfer-order approval commits source stock and raises destination On Order; fulfillment removes source
  On Hand and moves value to Inventory in Transit; receipt adds destination On Hand; lines cannot be
  partially fulfilled/received; TOs link to fulfillments/receipts; no partitioning concept.
- [Assessing Stock Levels](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2262573.html):
  defines Quantity Available/On Hand/Committed/On Order/Back Ordered etc. and how to view them via item
  records, reports and saved searches; no physical partitioning/retention concept.

Therefore D-01 has **no NetSuite authority either way**; it is an internal repo decision, recorded here.

## 5. Evidence (disposable PostgreSQL 17.12; head 0042)

Environment: container `p4-audit-pg` (`postgres:17-alpine`, `127.0.0.1:55480`), DB `inventory_test`
freshly built with `alembic upgrade head`; scratch DBs `inv_p4_maint` (clone of the clean head DB) and
`inv_p4_default` (clone + phase-2 structural fixture). All commands below are read-only except the
deliberately disposable scratch DB runs; container removed afterwards.

### 5.1 Catalog, row counts and volume proxies
- Query on the three parents (pg_inherits): 25/25/7 children = **57**; DEFAULT counts 1/1/1; bounds are
  one-month ranges (`FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')` for `cost_ledger_entry`;
  timestamptz parents include `+00`); serial months `2026-12..2027-05` contiguous.
- Parent row counts: `0` for all three (fresh rebuild). `pg_size_pretty(sum(pg_total_relation_size(child)))`:
  2,600 kB / 2,000 kB / 616 kB.
- **Min/max partition-key values** (`C-16 row_ranges_report`): `min=null, max=null` for all three
  parents on the fresh DB (no rows); DEFAULT rows = 0. With fixture rows the 0036 migration test
  exercises routing inside the windows (e.g. `2027-05` → `*_202705`), out-of-window routing to DEFAULT
  (`2028-02` → `*_default`), and maintenance moving those rows into `*_202802`; the new audit test
  module only runs the CLI in `--dry-run` mode.
- Unpartitioned ledger parents: `inventory_transaction` 72 kB / 8 indexes, `inventory_transaction_line`
  56 kB / 6 indexes, `inventory_balance` 48 kB / 5 indexes (0 rows).
- **Repo-wide:** `SELECT relname FROM pg_class WHERE relkind='p'` returns **6** parents:
  `costing.cost_layer_consumption`, `costing.cost_ledger_entry`, `platform.audit_event`,
  `platform.outbox_event`, `replenishment.demand_history`, `traceability.serial_number_history`.

| Other partitioned parent | Partition key | Window on fresh rebuild | Children | DEFAULT | Maintenance | Empty footprint |
|---|---|---|---|---:|---|---|---:|
| `platform.audit_event` | `occurred_at` (timestamptz) | 2026-11 .. 2027-02 (4) | 4 | **none** | **none** | 128 kB |
| `platform.outbox_event` | `occurred_at` (timestamptz) | 2026-11 .. 2027-02 (4) | 4 | **none** | **none** | 160 kB |
| `replenishment.demand_history` | `bucket_date` (date) | 2026-01 .. 2027-12 (24) | 24 | **none** | **none** | 1,920 kB |

`platform.audit_event`/`outbox_event` are created by `create_partitioned(...)` in migrations 0002/0003
with default `months_before=1, months_after=2` (4 partitions anchored at the migration-apply month);
`replenishment.demand_history` is created by 0021 for `PARTITION_YEARS` 2026–2027. None of these are in
`tools/ensure_partitions.py`, C-16 or the oracle/baseline "core partitions" expectation.

### 5.2 Maintenance dry-run / create / idempotency / row move
On scratch `inv_p4_maint`:
- `ensure_partitions.py --from-month 2028-01 --through-month 2028-02 --dry-run --json` →
  `missing_before` = 6 names (`cost_ledger_entry_202801/02`, `cost_layer_consumption_202801/02`,
  `serial_number_history_202801/02`), `created={}`.
- Run without `--dry-run` → `created={"costing":4,"traceability":2}`; re-run → `created={"costing":0,"traceability":0}`,
  `missing_before=[]` (idempotent).
- Default-partition row move/routing is covered and reproduced by the migration test
  `test_0036_default_partitions.py` (3 passed) and by the new audit tests (dry-run only; no DDL).

### 5.3 Gate / expected-catalog coupling (important residual)
Running maintenance to create months outside the fixed windows makes the existing gates/catalog
expectations fail — verified on `inv_p4_maint` after creating 2028-01..2028-02:
- `phase3_checks --checks C-16` → **FAIL**, `partition_coverage` 6 violations:
  `cost_ledger_entry` month_count 26 vs 24 and fixed_window `2026-01..2028-02` vs `2026-01..2027-12`;
  `cost_layer_consumption` same; `serial_number_history` month_count 8 vs 6 plus `gap_or_overlap`
  (`serial_number_history_202705` → `serial_number_history_202801`).
- `tools/inventory_baseline.py --no-row-counts --strict` → exit 1, `core_partitions` extra 6
  (installed 63 vs expected 57; status mismatch).
- `tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` →
  **ORACLE MISMATCH: 4 differences** — unexpected costing partitions for both parents at 202801/202802.
- C-16's own note says: "If maintenance later extends the fixed costing window beyond 2027-12 this
  gate's expected window must be reviewed." The oracle/baseline constants (48 costing + 6 serial + 3
  defaults = 57) have the same coupling.
- Also verified a DEFAULT row fails C-16 before maintenance: on `inv_p4_default` a
  `cost_ledger_entry` row at `2028-02-15` routed to `costing.cost_ledger_entry_default`; C-16 →
  **FAIL**, `rows_outside_partitions` violations 1 (`rows_in_default: 1`).

**Implication:** before any future maintenance run creates new months, a signed policy is needed for
C-16 / oracle / baseline (either allow a contiguous superset with fixed start, or version/update the
expected catalogs and runbook). This is why P4-4 does not simply wire the job and declare done.

### 5.4 Other partitioned parents hard-fail out of window
On the clean head DB, in rolled-back transactions:
- `INSERT platform.audit_event ... occurred_at='2028-03-01T00:00:00Z'` → `ERROR: no partition of relation
  "audit_event" found for row` (partition key `2028-03-01 00:00:00+00`).
- `INSERT platform.outbox_event ... occurred_at='2028-03-01T00:00:00Z'` → `ERROR: no partition of relation
  "outbox_event" found for row`.
- `INSERT replenishment.demand_history ... bucket_date='2028-03-01'` → `ERROR: no partition of relation
  "demand_history" found for row`.
This is a production-availability risk for `platform.audit_event`/`outbox_event` after 2027-02-28 (and
before 2026-11-01 on this rebuild) and for `demand_history` after 2027-12-31. No default absorbs them.

## 6. Residuals & recommended P4-4a follow-up
1. **P4-4a-1 (High):** wire real monthly maintenance for the 3 Phase 2 parents — implement the already
   seeded `ledger.partition.maintenance` slot (or a new costing/traceability job) to call the two
   `ensure_month_partitions` functions, or document/own an external monthly cron running
   `tools/ensure_partitions.py`. Keep advisory-lock idempotency; report created counts and DEFAULT rows.
2. **P4-4a-2 (High):** cover `platform.audit_event`, `platform.outbox_event`, `replenishment.demand_history`:
   add DEFAULT + maintenance (or retention policy/approved alternative) and tests before their windows
   end; they currently hard-fail out-of-window. If the project adopts a generic partition-maintenance
   helper, add all 6 parents and extend C-16/baseline/oracle.
3. **P4-4a-3 (High):** define C-16/oracle/baseline policy for extended windows (fixed-window superset or
   versioned expected catalog). Do not schedule maintenance until this is signed; running it today turns
   the gates red (proved §5.3).
4. **P4-4a-4 (Medium):** add an ops runbook/metrics: maintenance schedule, DEFAULT row monitoring
   (`C-16 rows_outside_partitions`), alert before window end (costing 2027-12; serial 6 months from
   migration/rebuild — 2027-05 on this rebuild; platform audit/outbox 2027-02).
5. **P4-4a-5 (Medium):** revisit ledger partitioning only with real production volume/growth/latency
   evidence; no production volume data is available here. Ledger tables do not carry the partition-key
   uniqueness compromise today.
6. **No runtime/schema change was made in P4-4**, so no migration/head/oracle/baseline/model changes.
   The 57-partition core catalog, oracle 288/865/828/561/1260 and baseline 86/57/43/300 remain unchanged.

## 7. Recommended PHASE4-PLAN / PHASE4-STATUS update (lead-owned)

- **Plan P4-4 row status:** `Decision recorded in partition-volume.md (D-01 confirmed): keep 3 DEFAULT +
  monthly functions/CLI; no ledger repartition without volume evidence. Residual P4-4a: scheduled wiring,
  extra 3 partitioned parents (platform.audit_event/outbox_event, replenishment.demand_history) with no
  DEFAULT/maintenance, and C-16/oracle/baseline window-extension policy needed before maintenance runs.`
- **Status:** add P4-4 delivered note (decision + evidence + 19 new P4-4 tests: 15 unit + 4 integration;
  existing 0036 3 passed); list P4-4a residuals above; do not claim maintenance is scheduled/automated.
- **Plan citation hygiene (P4-4):** keep NetSuite links labelled as workflow context only; no NetSuite
  partitioning authority exists.

## 8. Files / hygiene

- Added audit doc: `inventory-data-model/phase4/partition-volume.md`.
- Added tests (in allowed scope): `app/tests/unit/tools/test_ensure_partitions.py`,
  `app/tests/integration/phase4/test_phase4_partition_audit.py`.
- No runtime, migration, contract, design or schema files changed by this audit.
- Fresh DB evidence: container `p4-audit-pg` removed; `inv-s0-gate` and other agents' containers untouched;
  no production DB; no commit/push.

## 9. P4-4a closure (2026-12-28, head `0043_partition_defaults`, 43 revisions)

P4-4a is **implemented** (task-54). The original §6 residuals 1–3 and 6 are closed; item 4
(ops runbook/alerts) is documented below; item 5 (no ledger repartition without production volume
evidence) stands.

### 9.1 What changed

| Area | Change |
|---|---|
| Migration | `0043_partition_defaults` (revises `0042_source_document_registry`; 43-revision chain). Fresh rebuild adds; upgrade from 0042 is guarded/idempotent; downgrade preflights the three new DEFAULTs and refuses **before any DDL** if they hold rows. |
| DEFAULT partitions | `platform.audit_event_default`, `platform.outbox_event_default`, `replenishment.demand_history_default` (preserving all existing partitions; **6 DEFAULTs** repo-wide). Out-of-window inserts for audit/outbox (previously hard-fail after 2027-02-28 on a 2026-12 rebuild) and demand_history (after 2027-12-31) now land in DEFAULT instead of failing. |
| Maintenance functions | New generalised `platform._ensure_month_partition(...)`; `platform.ensure_month_partitions(date,date)` for audit_event + outbox_event; `replenishment.ensure_month_partitions(date,date)` for demand_history. Advisory-locked, idempotent, one-month bounds, create `<table>_YYYYMM`; DEFAULT rows for a requested month are moved in one transaction (detach DEFAULT → create month partition → copy through parent → delete moved rows from detached DEFAULT → re-attach DEFAULT). Existing `0036` `costing.ensure_month_partitions` / `traceability.ensure_month_partitions` and all 57 core partitions are untouched. |
| Append-only handling | `platform.audit_event`/`outbox_event` clone their `BEFORE DELETE` append-only trigger onto partitions; PostgreSQL blocks direct DELETE on the DEFAULT partition. The helper disables **USER triggers only on the detached DEFAULT** for the internal moved-row DELETE and re-enables immediately (transactional DDL; constraint/RI triggers unaffected; rollback on any error). Verified by moving real audit_event/outbox_event rows DEFAULT → month partition. |
| Jobs | Seeded in 0043: `platform.partition.maintenance` (`0 5 1 * *`, handler `platform.partition.maintenance`) and `replenishment.partition.maintenance` (`0 6 1 * *`, handler `replenishment.partition.maintenance`). Existing `ledger.partition.maintenance` (`0 3 1 * *`) is now a **real** handler for costing + traceability (0036 functions). `procurement.partition.maintenance` (`0 4 1 * *`) remains a documented **no-op** (no procurement parent is partitioned; its reason points to the other jobs). Job registry: **59 seeded / 49 implemented / 10 no-op** (was 57/46/11). |
| Worker handlers | `ledger_partition_maintenance_job`, `platform_partition_maintenance_job`, `replenishment_partition_maintenance_job` call the schema functions, return `created`, `total_created`, `from_month`, `through_month` and `default_rows` (post-run DEFAULT counts). Optional payload `from_month`/`through_month` (`YYYY-MM` or date); with no payload they default to current UTC month .. +2 months (3 months). A fail-fast privilege check returns an actionable error if the DB role does not own the partitioned parents / lack schema CREATE. |
| CLI | `tools/ensure_partitions.py` `FUNCTIONS` = 4 (costing, traceability, platform, replenishment) and `PARENTS` = 6 tables; dry-run/run/idempotency covers all six; default window stays current UTC month .. next month; requires head 0043 functions. |
| C-16 policy | Checks all **6** parents: exactly one DEFAULT each; one-month contiguous bounds; **minimum coverage** (costing 2 × 24 required months 2026-01..2027-12; demand_history 24 required 2026-01..2027-12; serial_history ≥6 anchored months; audit_event/outbox_event ≥4 anchored months); contiguous maintenance extensions are accepted; gaps/overlaps, bad/unparseable bounds, missing minimum coverage, missing/duplicate DEFAULT and any row in DEFAULT still fail (`rows_outside_partitions`). Minimum expected partitions = **92**. |
| Oracle | Snapshot schema `phase2-head-catalog/2`, head `0043_partition_defaults`; fields `fixed_month_partitions` (**72** = 48 costing + 24 demand), `anchored_month_partitions` (actual; policy `anchored_partition_parents` min 6/4/4) and `default_partitions` (**6**). Frozen snapshot stores the 72 fixed baseline months + anchored policy; `--check` accepts valid contiguous extensions (fixed and anchored), still fails missing baseline months, bad names/bounds, gaps, anchored under-coverage and extra/missing DEFAULTs. Fresh head: **72 fixed + 14 anchored + 6 default = 92** partitions. |
| Baseline | Core baseline stays **86 core tables / 57 minimum core partitions (48 costing + 6 serial + 3 DEFAULT) / 43 migration-only FKs / 257 metadata / 300 installed FKs** and 35 probes. `diff_core_partitions` accepts contiguous costing/serial extensions, reports `extensions`, still fails gaps, bad bounds, missing baseline months, missing/renamed DEFAULTs and unexpected core partitions. Non-core parents are outside the core baseline and covered by C-16 + oracle. |
| Model / design | Model counts unchanged: 52 entities / 69 relationships / 86 core tables / FK appendix 151 edges · 135 pairs (43 migration-only). `build_model.py`, `validate_model.py` (docstring head 0043), `inventory-data-model.json`, ERD/catalogue/coverage regenerated; `verification/fk_edges.json` oracle_head refreshed; `design/DATA-MODEL.md` M27 + `design/feature-sets.json` + `design/parallel-plan.json` updated (43 migrations). |

### 9.2 Measured counts at fresh head 0043 (disposable PostgreSQL 17.12)

- **Oracle**: `ORACLE MATCH: 288 tables, 865 FKs, 828 unique/PK, 561 checks, 1260 indexes, 72 fixed month
  partitions (0 extension(s) accepted), 14 anchored month partitions, 6 default partitions (92 total)`.
  On a contiguous-extended DB (all six parents extended; 98 partitions): `ORACLE MATCH: ... 75 fixed
  month partitions (3 extension(s) accepted), 17 anchored month partitions, 6 default partitions
  (98 total)`.
- **Baseline `--no-row-counts --strict`**: exit 0 — `core_tables=86/86 core_partitions=57/57
  migration_fks=43/43 installed_fks=300/300 probes=35 total, 35 ok, 0 unavailable, 0 error, 0 with rows`.
  On the contiguous-extended DB (60 core partitions): strict exit 0; `core_partitions.status=match`,
  `extension_count=3`, `installed_total=60`, `expected_total=57`.
- **C-16 (`phase3_checks --checks C-16`)**: clean head 0043 PASS (`total_partitions_seen=92`,
  `minimum_expected_partitions=92`, `parents_checked=6`, rows-in-DEFAULT 0); after out-of-window
  inserts into the three new DEFAULTs, C-16 FAILS with `rows_outside_partitions=3` while coverage is
  clean; after maintenance moves them (and all six parents get contiguous next months), PASS with
  `total_partitions_seen=98`, 0 violations. All **22/22** Phase 3 gates PASS on fresh head 0043.
- **Model/chain/manifests**: `validate_model` **52/52**; chain guard **43 revisions OK** (and
  `--require-complete` against `feature-sets.json`); `check_parallel_plan` OK (22 tasks, 43
  migrations); `phase3_checks` 22/22. No API/route/contract files changed by P4-4a (no endpoints).
- **Partition footprint**: fresh head adds 3 DEFAULT tables (`platform.audit_event_default`,
  `platform.outbox_event_default`, `replenishment.demand_history_default`); existing 57 core + 32 other
  partitions preserved (92 total minimum). No ledger repartition.

### 9.3 External scheduler topology (documented; dispatch stays external)

There is still **no in-process scheduler** (`platform.jobs.scheduler` is a documented no-op); seeded
`platform.job_definition.cron_expr` rows are metadata for the external scheduler. The partition
maintenance jobs create/attach/detach tables and move rows, so they require a DB role that **owns the
partitioned parents** and has `CREATE` on their schemas — i.e. the migration/owner role
(`MIGRATIONS_DATABASE_URL`-style credentials), **not** the runtime `platform_app` role. The handlers
check this and fail with an actionable message otherwise.

Recommended topology (pick one; both are tested):

1. **External cron dispatches the seeded worker jobs with the maintenance DB URL**, e.g. on the 1st of
   each month (or more often; idempotent):
   - `0 3 1 * *` → `python -m app.worker --job ledger.partition.maintenance --tenant <system-tenant-uuid> --payload '{}'`
   - `0 5 1 * *` → `python -m app.worker --job platform.partition.maintenance --tenant <system-tenant-uuid> --payload '{}'`
   - `0 6 1 * *` → `python -m app.worker --job replenishment.partition.maintenance --tenant <system-tenant-uuid> --payload '{}'`
   (`DATABASE_URL` = owner/maintenance role; `ledger.partition.maintenance` is already seeded in 0008
   with `0 3 1 * *`; `procurement.partition.maintenance` remains a no-op.) Running the worker with
   the normal app-role URL will not have DDL privileges; do not route these three jobs through it.
2. **Cron runs the CLI once for all six parents**:
   `python3 tools/ensure_partitions.py --dsn "$MIGRATIONS_DATABASE_URL"` (default current+next month) or
   with `--from-month/--through-month` for a wider contiguous window (e.g. quarterly `--through-month`
   3+ months ahead). Dry-run `--dry-run --json` is read-only.

Operational notes: functions are idempotent and advisory-locked; running them more often than monthly
is safe. Extensions must be **contiguous** for C-16/oracle to accept them — to extend far ahead, pass
a range covering every intermediate month (or run monthly); a jump that skips months still fails
C-16/oracle gaps (DEFAULT continues to accept writes, so there is no hard-fail, but the gates flag it).
Monitor `C-16 rows_outside_partitions` and each parent's `row_ranges_report`; alert before windows
end (costing/demand fixed 2027-12; serial 6 months from rebuild — 2027-05 on the 2026-12 rebuild;
audit/outbox 4 months from rebuild — 2027-02 on the 2026-12 rebuild). `default_rows` in each job
result reports remaining DEFAULT rows after the run.

### 9.4 Tests / evidence

- `app/tests/migrations/test_0043_partition_defaults.py` (**5 passed**): static chain/manifest/M27/CLI
  coverage + constants; fresh head 0043 catalog (92 partitions, 6 DEFAULTs, preserved 57 core + other
  partitions, functions, 4 partition job rows), clean oracle/baseline/C-16, out-of-window inserts into
  audit/outbox/demand DEFAULT (no hard-fail), C-16 FAIL rows-outside=3, direct functions create months
  + move rows + idempotent, C-16/oracle PASS on contiguous extended months (98), baseline strict PASS
  with 60 core partitions/3 extensions; worker CLI runs all three maintenance jobs, moves DEFAULT rows,
  returns created/default_rows, idempotent re-run, C-16 PASS; dirty 0042→0043 preserves in-window
  rows, downgrade preflight refuses with all three non-empty DEFAULT counts and no DDL, after moving
  rows downgrade to 0042 preserves maintained months/rows, re-upgrade restores defaults/functions/jobs.
- Updated existing tests (not weakened): `test_0036_default_partitions.py` (shared CLI now requires
  all 6 parents; at 0036 it fails clearly, at head 0043 it covers 12 missing → created
  4/2/4/2), `test_phase2_exit_gates.py` (oracle 72/14/6, C-16 92 partitions/6 DEFAULTs),
  `test_0001_0002_0003.py`, `test_0035`/`0036`/`0037`/`0038`/`0039`/`0040`/`0041`/`0042` head/fixture
  expectations, `test_phase4_partition_audit.py` (P4-4a jobs implemented/crons/6-parent dry-run),
  `test_phase3_gates.py` (C-16 92/6), `test_ensure_partitions.py`,
  `test_inventory_baseline.py` (extension acceptance + gap/missing/bad-bound detection),
  `test_phase3_checks.py` (6 parents/92 min), `test_refresh_fk_appendix.py`,
  `test_registry.py`/`test_worker.py` (59/49/10, ledger no longer no-op),
  `test_platform_schema_live.py` (base table count excludes new DEFAULT child partitions).
- Suites run on disposable PostgreSQL 17.12 (container `inv-p4a-pg`, port 55495; removed after):
  `app/tests/migrations` **103 passed**; `app/tests/unit/tools` + `app/tests/unit/core_services/jobs`
  **169 passed, 5 skipped**; `app/tests/integration/phase3/test_phase3_gates.py` +
  `app/tests/integration/phase4` **54 passed**; `app/tests/integration/platform_data/test_platform_schema_live.py`
  **4 passed**; full fresh gates: oracle MATCH, baseline `--strict` exit 0, `phase3_checks` **22/22**,
  `validate_model` **52/52**, chain 43, parallel-plan OK; ruff clean on changed files.
- Evidence/eyeball samples: fresh DB `pg_inherits` counts per parent — costing 25/25, serial 7, audit
  event 5, outbox event 5, demand 25 (each 1 DEFAULT); out-of-window `2028-03-01` inserts in
  audit/outbox and `2028-03-01` demand landed in DEFAULT, then moved to `*_202803` (audit/outbox
  append-only triggers suppressed only on the detached DEFAULT during the internal move).
- Lead-owned docs: per the lead's instruction this task did **not** edit `PHASE4-STATUS.md` or other
  lead docs; this section carries the P4-4a counts/wording for the lead to fold in.

### 9.5 Residual / follow-ups after P4-4a

1. **Ops alerting/runbook** (Medium): the scheduler topology and monitoring guidance above are
   documented, but no in-repo alert/dashboard exists; external cron + alerting on
   `C-16 rows_outside_partitions` / job failure / window end is an operational deploy step.
2. **DDL role for maintenance jobs** (operational): the three real partition jobs (and the CLI) need an
   owner/migration DB role. The runtime `platform_app` role is deliberately non-owner; do not route
   these jobs through the app-role worker. (A future signed decision could make maintenance functions
   `SECURITY DEFINER`, but that is a privilege-model change not made here.)
3. **`procurement.partition.maintenance`** stays a documented no-op (no partitioned procurement parent);
   no dead DDL is performed for it.
4. **Contiguity requirement**: maintenance creates whatever months are requested; gates accept only
   contiguous extensions. Operators extending far ahead must cover every month in the range.
5. **Ledger partitioning** remains deferred per D-01 (no production volume evidence); `0043` does not
   repartition ledger tables or change their unique keys.
6. **Non-core baseline**: `tools/inventory_baseline.py` remains a core-six-schema baseline (86/57);
   all-schema partition coverage is enforced by C-16 and the oracle (6 parents/92 minimum).
