# 18 — Phase 4 closure review: P4-4a partition defaults/maintenance, P4-5a residual, P4-3b backfill/CI, D-13 fail-closed reporting

**Reviewer:** `p3-reviewer` (independent of `p4-partition`, `p4-worksheet-2`, `p4-prov-backfill`, `p4-reporting-c`; author of reviews 11–17)
**Date:** 2026-12-28 (America/New_York; runs 10:17–10:50 ET)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0–4 tree
**Head:** **`0043_partition_defaults`** (43 revisions, single chain `0001`→`0043`)
**Scope:** independent closure review of tasks 54–57 — P4-4a partitions/maintenance (migration 0043), P4-5a remaining decisions/implementation, P4-3b residual (offline backfill, dated deprecation proposal, CI wiring, decisions), D-13 residual (fail-closed data scopes, export continuation, Revenue deferral, benchmark note), plus contract/count/suite/test-weakening and doc consistency checks.
**Handoffs:** [`../phase4/partition-volume.md`](../phase4/partition-volume.md) §9, [`../phase4/worksheet-count-audit.md`](../phase4/worksheet-count-audit.md) §13, [`../phase4/provenance.md`](../phase4/provenance.md) §11, [`../phase4/reporting.md`](../phase4/reporting.md) "P4-2c", [`../phase4/residuals.md`](../phase4/residuals.md) §6, [`../phase4/PHASE4-STATUS.md`](../phase4/PHASE4-STATUS.md), [`../RESIDUAL-REGISTER.md`](../RESIDUAL-REGISTER.md), [`../RELEASE-READINESS.md`](../RELEASE-READINESS.md).
**Write scope:** this file only. No code, migration, contract, design or baseline edits by the reviewer; no commit/push; no production DB; `inv-s0-gate` untouched. Lead's concurrent container `inv-p4close-pg` was not touched.
**Environment:** own disposable container `inv-p4c-rev-pg-2026` (`postgres:17-alpine` / PostgreSQL 17.12, `127.0.0.1:55471`), removed after the runs. DBs: `inventory_test`, `inv_p18_gate`, `inv_p18_probe`, `inv_p18_dg`, `inv_p18_ext`, `inv_p18_bf`, `inv_p18_work` — fresh `alembic upgrade head` → `0043_partition_defaults`. Probes/scratch in `/tmp` only.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | No blocker in the Phase 4 deliverables or anywhere in the closure batch. |
| MAJOR | **1** | **Pre-existing FS-05 multi-layer FIFO/LIFO outbound uniqueness failure** — not introduced by Phase 4; discovered and honestly documented by P4-5a (§7, MAJOR-1). Release-relevant if FIFO/LIFO outbound is used; does not prevent Phase 4 closure. |
| MINOR | **2** | M1 residual doc drift in design/research docs; M2 P4-3b/P4-5a decision sign-off pending. Doc/sign-off only. |

**Phase 4 closure: YES — Phase 4 can close at head `0043_partition_defaults`.** P4-1 (0041), P4-2/P4-2b/P4-2c D-13, P4-3/P4-3b (0042 + completion), P4-4/P4-4a (0043), P4-5/P4-5a are all implemented and independently verified; **0 BLOCKER and 0 MAJOR are attributable to Phase 4 changes**. P4-4a closes the previous release-blocking partition hard-fail (out-of-window `audit_event`/`outbox_event`/`demand_history` now land in DEFAULT; maintenance + jobs + CLI cover all 6 parents; gates accept contiguous extensions and flag gaps). The one MAJOR is a **pre-existing** costing defect that Phase 4 correctly did not hide; it is recorded as an open residual with owner/next (§7, §8).

**Release readiness: unchanged — CONDITIONAL GO for the fresh-rebuild path** (0040 Phase 3 record + 2026-12-28 Phase 4 closure note in `RELEASE-READINESS.md`). Remaining release conditions: explicit commit authorization/commit/PR/full CI, PG16 CI run (workflow changes validated offline only; **no GitHub run**), fresh-rebuild ops/roles/backup/freeze, external scheduler + owner-DSN runbook + alerting for partition maintenance, UAT and product/finance/QA/ops/security sign-off, and triage/acceptance of the pre-existing FS-05 defect. No NetSuite-parity, production or load claim is supported.

### MINOR findings

| ID | Finding | Evidence | Fix |
|---|---|---|---|
| **M1** | Residual as-built doc drift outside the lead's rebase surface. | [`design/ARCHITECTURE.md`](../../design/ARCHITECTURE.md):247, :377; [`INVENTORY-DATA-MODEL.md`](../INVENTORY-DATA-MODEL.md):11–12, :618–621, :650–652; [`design/DATA-MODEL.md`](../../design/DATA-MODEL.md):810 | Annotate/refresh in final doc pass (doc-only). |
| **M2** | P4-3b decisions and P4-5a residual decisions recorded by task agents but not yet owner/lead-signed. | [`provenance.md`](../phase4/provenance.md):682–686, :778–840, :841–938; [`PHASE4-STATUS.md`](../phase4/PHASE4-STATUS.md):45; [`RESIDUAL-REGISTER.md`](../RESIDUAL-REGISTER.md):194 | Record ratification/acceptance in the Phase 4 close-out (no code change). |

Details in §7.

---

## 1. Method and independent environment

1. Fresh `alembic upgrade head` → `0043_partition_defaults`; own disposable Postgres 17.12. Lead's concurrent docs rebase was observed separately; I authored no docs other than this report.
2. **Own probes** (not authors' tests) in `/tmp`: `p18_backfill_probe.py` (real pre-cutover ledger rows + quality-hold link; dry-run read-only, apply, re-apply, gate before/after, cutover override), `p18_ws_probe_test.py` + plugin (drift 409/PATCH refresh/idempotency replay/tolerance/single-step/FIFO multi-layer + single-layer), `p18_rep_probe_test.py` + plugin (fail-closed scopes, precedence, export continuation, Revenue), plus psql/worker/downgrade probes and CLI/worker runs.
3. **Behavioral probes on 0043:** fresh/dirty upgrade, clean downgrade, refused downgrade with a DEFAULT row, post-move downgrade, out-of-window inserts into the three new DEFAULTs, maintenance row moves, append-only trigger clone/DELETE block, idempotent re-run, contiguous extension of all six parents, gap failure, worker CLI for the three real jobs + procurement no-op, CLI dry-run/run/idempotency.
4. Repository tools/static: oracle/baseline/C-16/`phase3_checks` (fresh 0043 and extended DB), `provenance_checks`, `provenance_backfill`, `phase2_oracle`, `inventory_baseline`, chain/parallel/feature-sets, `validate_model`/`build_model`, export/generate/lint/diff, `api_residual_report`, `sdk_smoke` (both specs and CI-style `--out-dir`), `refresh_fk_appendix --check`, `ruff`, `mypy`.
5. Suites on the same DB: migrations alone, contracts+unit (xdist), full integration (xdist), invariants, `phase4` targeted, and the 2 committed count group-average tests.
6. Docs checked at the end of the run (lead rebased during my review): current-facing counts, review 18 references, residual register, HEADLESS/MCP/README/STATUS/RELEASE/PHASE4.

**Environment note:** handoffs record `p4-prov-backfill` on PostgreSQL **16** and P4-4a/P4-5a/D-13 on PG 17; my independent runs are all PostgreSQL **17.12**. CI is wired for `postgres:16-alpine` but no GitHub Actions run exists (no commit/push); PG16 remains a release/CI condition.

---

## 2. P4-4a partitions and maintenance (migration 0043) — verified

### 2.1 Migration lifecycle (own probes)

| Probe | Result |
|---|---|
| Fresh head 0043 | **6 DEFAULT partitions** repo-wide (3 new: `platform.audit_event_default`, `platform.outbox_event_default`, `replenishment.demand_history_default`), **92 partitions** total, `platform.ensure_month_partitions`/`replenishment.ensure_month_partitions` present, **59 job definitions** |
| Clean downgrade to 0042 | exit 0; DEFAULTs 6→**3**, jobs 59→**57**, new functions absent, partitions 92→**89** (57 core + 32 preserved) |
| Re-upgrade to 0043 | defaults 6, jobs 59 restored |
| Insert `audit_event` at `2028-03-15` → lands in `platform.audit_event_default`; attempt downgrade | **Refused before DDL**: `RuntimeError: P4-4a partition downgrade preflight failed (0043): DEFAULT partitions contain rows that would be lost ... No DDL was executed`, lists `platform.audit_event_default: 1 row(s)`; version stays `0043`, defaults 6, row still in DEFAULT |
| Move row via maintenance (`platform.ensure_month_partitions('2028-03-01','2028-03-01')` → returns 2) → downgrade | exit 0; `0042`, defaults 3; row preserved in `platform.audit_event_202803` |
| Dirty 0042→0043: in-window rows at `2027-01-10` in audit/outbox + preserved `2028-03` partition | upgrade exit 0; defaults 6, jobs 59; rows preserved in their existing month partitions (`audit_event_202701`, `audit_event_202803`, outbox 1) |

### 2.2 Defaults, maintenance, append-only triggers (own probes on `inv_p18_probe`)

- Out-of-window rows at `2028-03-15` in `platform.audit_event`, `platform.outbox_event` and `replenishment.demand_history` all **inserted successfully into `*_default`** (no hard-fail; previously `ERROR: no partition ... found for row`).
- C-16 on that state: **FAIL**, `rows_outside_partitions=3` (audit/outbox/demand each 1), coverage clean — exactly the intended gate behaviour.
- `platform.ensure_month_partitions('2028-03-01','2028-03-01')` → created 2 (`audit_event_202803`, `outbox_event_202803`); `replenishment.ensure_month_partitions('2028-03-01','2028-03-01')` → created 1 (`demand_history_202803`); all three rows moved to the new month partitions, **DEFAULT rows 0**, re-run created **0** (idempotent).
- Append-only triggers cloned onto new partitions: `trg_audit_event_append_only` on `platform.audit_event_202803`, `trg_outbox_event_append_only` on `platform.outbox_event_202803`; direct `DELETE` on the month partitions rejected (`append-only table audit_event_202803: DELETE is not permitted` / `outbox_event_202803`). The internal move suppresses USER triggers only on the detached DEFAULT inside the transaction (migration `0043:139-145`); verified by the successful move.
- After filling the (intentionally created) gap on the probe DB, C-16 **PASS** and oracle matched `81 fixed (9 extensions accepted) + 40 anchored + 6 defaults = 127`.

### 2.3 Coverage/extension policy (C-16/oracle/baseline) — verified

| State | Oracle | Baseline `--strict` | C-16 |
|---|---|---|---|
| Fresh head 0043 (`inventory_test`) | MATCH: 288/865/828/561/1260; **72 fixed + 14 anchored + 6 defaults = 92** | exit 0: 86/86, 57/57, 43/43, 300/300, 35/35 probes | PASS (22/22 gates) |
| CLI creates missing `2027-03` platform partitions on `inv_p18_gate` (creates 2; serial/demand already had it) | MATCH: 72 fixed + **16** anchored + 6 defaults = **94** | exit 0: 57/57 (core unchanged) | PASS |
| All six parents extended +1 contiguous month (`inv_p18_ext`: costing 2028-01 ×2, serial 2027-06, audit/outbox 2027-03 ×2, demand 2028-01) | MATCH: **75 fixed (3 extensions accepted) + 17 anchored + 6 defaults = 98** | exit 0: **60/57 core**, 3 extensions accepted | PASS (98) |
| Intentional gap (`inv_p18_work`: serial 2027-05 → 2028-01) | **MISMATCH**: `anchored_month_partitions gap/overlap ... 2027-05 -> 2028-01` | — | **FAIL** `gap_or_overlap` |

- `tools/ensure_partitions.py --dry-run --json` reports `from_month 2026-12`, `through_month 2027-01`, `existing_in_range` covering all **6 parent tables**; `--from-month 2027-03 --through-month 2027-03` created the 2 missing platform partitions, re-run `created: {costing:0, platform:0, replenishment:0, traceability:0}` with all 6 in `existing_in_range`.
- Extension policy is exactly as documented: contiguous extensions accepted; gaps/overlaps and under-coverage still fail.

### 2.4 Jobs, worker, scheduler honesty

- Seeded rows (query on fresh 0043): `ledger.partition.maintenance` `0 3 1 * *` → handler `inventory_ledger.partition.maintenance`; `platform.partition.maintenance` `0 5 1 * *` → `platform.partition.maintenance`; `procurement.partition.maintenance` `0 4 1 * *` → `procurement.partition.maintenance`; `replenishment.partition.maintenance` `0 6 1 * *` → `replenishment.partition.maintenance`; 59 job definitions total; registry coverage **59 seeded / 49 implemented / 10 no-op** (sweep 42 / command 7 / noop 10); `ledger`/`platform`/`replenishment` implemented, `procurement` documented no-op.
- Worker CLI on fresh `inv_p18_work` (owner DSN): `ledger.partition.maintenance` payload 2028-01 → `created {costing:2, traceability:1}`, `total_created 3`, `default_rows` all 0; `platform.partition.maintenance` 2027-03 → created 2; `replenishment.partition.maintenance` 2028-01 → created 1; platform re-run → total_created **0**; `procurement.partition.maintenance` → `status: noop` with the six-parent reason. Migration `0043` itself was already covered by `test_0043_partition_defaults.py` (**5 passed** in migrations).
- **Honesty checks:** no in-process scheduler (documented; dispatch external). Maintenance DDL needs the owner/migration role; handler has a fail-fast ownership/CREATE privilege check (`app/core/jobs/handlers.py:128-156`, actionable error); `platform_app` is non-owner and must not run these jobs. Ops alerting/runbook is documented (partition-volume §9.3/§9.5) but not implemented in-repo — operations deploy step. No ledger repartition (0 partitioned `inventory_ledger` parents); no generic stock-document change; oracle 288 tables unchanged.

---

## 3. P4-5a remaining decisions — verified

### 3.1 Snapshot drift (`409 WORKSHEET_SNAPSHOT_DRIFT`) — own probe

- Receipt 10; worksheet new_qty 15 (stored `system_qty` 10, `variance_qty` 5); receipt +3 (live 13) → post **409 `WORKSHEET_SNAPSHOT_DRIFT`**; `details[0] = {tolerance: "0.000000000001", lines:[{line_id, line_number:1, item_id, location_id, inventory_status_id, snapshot_qty:10, current_qty:13, drift:3}]}`; **no T-08**, on-hand 13, header stays **DRAFT**.
- Rejection does not consume the idempotency key: PATCH lines (with `If-Match` version) → 200, recaptured `system_qty 13`, `variance_qty 2`; post with the **same key** → 200 (not replayed), one T-08 (`WORKSHEET/OWNED`, qty 2), on-hand 15, worksheet POSTED.
- Replay before drift: after another receipt (+7, live 22; drift from stored 13 = 9), re-post → 200 `replayed=true`, same transaction id, still one T-08, on-hand unchanged 22.
- Tolerance: `inventory.worksheet.snapshot_tolerance = 5` (widened) → drift 3 accepted, on-hand 15, stored `system_qty`/`variance_qty` aligned to the posted basis **13 / 2**; primary key = `-5` → falls back to strict default (`0.000000000001`), post 409, no T-08, on-hand 18.
- Single-step post: PATCH refresh → `submit` → 200 `PENDING_APPROVAL`; `POST /api/v1/inventory-worksheets/{id}/approve` → **404** (route absent); post from PENDING_APPROVAL → 200 POSTED, one T-08, on-hand 20. OpenAPI worksheet paths have only `/post` and `/submit`.
- `inventory.worksheet.approve` scope + HARD SoD pair are **orphaned** (only `design/permissions.json`, fixtures and doc/test references; no route/handler). Decision to keep single-step post and leave the scope unused is recorded in audit §13.2; retirement/approval remains a product decision.

### 3.2 Count group-average and LIFO/FIFO

- Committed count group-average tests (`test_group_average_owned_count_approval_is_rejected_without_posting`, `test_group_average_consigned_count_is_rejected_without_posting_t23`) → **2 passed**; they assert `409 PROHIBITED_COUNT_TYPE` / `GROUP_AVERAGE_WORKSHEET_PROHIBITED`, status stays `PENDING_REVIEW`, zero T-20/T-23, on-hand unchanged (owned approve auto-post, explicit `/post`, and consigned T-23 paths).
- LIFO/FIFO single-layer (own probe): FIFO item, receipt 10@4, worksheet target 5 → 200; on-hand 5, cost qty 5 / value 20 / avg 4, one open layer 5@4 → **history retained, no averaging** (deliberate non-parity; NetSuite page wording independently re-checked: "When you use the Adjust Inventory Worksheet with LIFO or FIFO costing, the cost of any item you adjust is averaged. NetSuite ignores LIFO or FIFO, and your costing history is lost." — audit's paraphrase is accurate).
- Multi-layer FIFO/LIFO → **pre-existing 409 defect** (see §7 MAJOR-1); own probe confirmed for both FIFO and LIFO.
- No DB CHECK/trigger added: `inventory_worksheet`/`inventory_worksheet_line` constraints are the pre-existing `ck_ws_status`, `ck_ws_line_ownership`, `ck_ws_new_qty`; triggers are `trg_inventory_worksheet_touch`, `trg_inventory_worksheet_line_touch`, `trg_inventory_worksheet_posted_guard`. Service + post + ledger T-08 re-validation is the guard (documented residual for a future migration).
- DTO/catalogue: runtime OpenAPI worksheet/count schema descriptions are populated (e.g. `WorksheetLineOut.lot_id`/`serial_id` "Always null on worksheets…", `WorksheetOut.status` lifecycle, `worksheet_type` "Always ABSOLUTE…", 1,000-line and drift text) and propagated into `app/contracts/inventory_ledger/openapi.fragment.json`, `contracts/openapi/fragments/FS-04.openapi.json` and the aggregate; `generate --check`/lint clean. `WorksheetLineOut` still omits `ownership`/`uom_id`; `uom_id` is not populated; `variance_qty` is a plain column (`is_generated=NEVER`); `ENTITY-CATALOGUE.md` now documents the existing columns/implicit `OWNED`/drift (via `build_model.py`). DTO exposure/DB-generated remains a recorded residual.
- Test change reviewed: the old stale-snapshot silent-rebase pin was replaced by `test_worksheet_post_rejects_snapshot_drift_and_patch_refreshes_snapshot` (asserts 409, details, no T-08, PATCH refresh) plus `test_phase4_worksheet_residual.py` (10 tests: tolerance, negative fallback, idempotency, single-step, group-average owned/consigned, FIFO/LIFO single/multi). **Stronger**, not weakened.

---

## 4. P4-3b residual: offline backfill, deprecation proposal, CI, decisions — verified

### 4.1 `tools/provenance_backfill.py` — own real-PG lifecycle (`inv_p18_bf`)

Seeded on fresh 0043: pre-cutover `s1` (ITEM_RECEIPT doc→T-07, 5/20), `r1` reversal (ITEM_RECEIPT→T-02, 5/20), `u1` unregistered label, `u2` untyped id, `q1` T-30 `quality.inspection` + one legacy `QUALITY_HOLD:<status>` link with agreeing header, and post-cutover `p1` (INVENTORY_ADJUSTMENT header at `2026-12-28T10:00Z`, deliberately a writer gap).

| Probe | Result |
|---|---|
| Gate before | P-00/P-02..P-07 **PASS**; **P-01 FAIL 1** for `p1` only (`scope_transactions=1`); R-01: unlinked registered sources **3**, unlinked reversals **1**, unregistered labels **2** |
| Dry-run (default) | exit 0; read-only enforced (`observed_transaction_read_only=on`, `writes_issued=false`); `transactions_before_cutover=5`, `at_or_after=1`; **candidates 4**; **skipped 2** (`unregistered_source_doc_type`, `untyped_source_doc_id`); hold links 1 / consistent-with-header 1 / retained unchanged; `writes_attempted=0`; link count unchanged (1) |
| Apply | exit 0; inserted **4**, committed 4; edges: `LEDGER_SOURCE` s1 (5/20), r1 (5/20), q1 (0/0), `LEDGER_REVERSAL` **s1→r1 (5/20)**; legacy `QUALITY_HOLD:*` row byte-preserved; total links 5 |
| Apply again | exit 0; candidates 0, inserted 0, `already_linked=4`, skipped 2, writes 0; total links still 5 |
| Gate after | **P-01 still FAIL 1 for `p1` only** (read-only tool does not repair post-cutover gaps); other 7 gates PASS; P-04 checked **4** post-cutover backfilled edges with 0 violations; R-01: unlinked registered **0**, unlinked reversals **0**, unregistered labels **2** |
| Cutover override `--legacy-before 2026-12-29T00:00:00Z` (dry-run) | `p1` becomes eligible: candidates **1**, already_linked 4 |

- Fresh DB dry-run on `inv_p18_gate`: exit 0, read-only enforced, candidates 0 / skipped 0 / hold 0. `--apply` is explicit, advisory-locked (`20261227`), single parameterised `INSERT ... ON CONFLICT DO NOTHING` (`assert_backfill_insert_sql`); dry-run uses `default_transaction_read_only=on`, `REPEATABLE READ READ ONLY` and `assert_read_only_sql`; no registry/header fabrication; ambiguous/unregistered/untyped/inactive/conflicting/missing-original rows reported only. The 3 committed real-PG tests and 20 unit + 11 CI tests passed in the suites.
- **Decisions verified in the live schema/data:** legacy `source_doc_type`/`source_doc_id` columns still present; `platform.source_document_type` has **0** `tenant_id` columns and **35** codes (global; per-tenant deferred); `platform.document_link` has only its tenant FK (no posted-link FK); `inventory_ledger` has **0** partitioned parents; both tools default `--legacy-before` to `2026-12-27T00:00:00+00:00`.
- **Dated deprecation window** (§11.3): W0 2026-12-28→2027-03-31; W1 2027-04-01→2027-06-30; earliest removal **2027-07-01** with preconditions/owners; `QUALITY_HOLD:<status>` retained ≥ through 2027-06-30. Recorded explicitly as **PROPOSED, pending sign-off, not executed** — nothing removed/renamed/rewritten. Honest.
- **CI wiring:** `git diff` shows only additions (33 lines `ci.yml`, 6 lines `deploy-vps.yml`); existing jobs unchanged. `ci.yml` new `provenance-gates` job (postgres:16-alpine, install, `alembic upgrade head`, backfill dry-run, P-00..P-07 gate, offline SDK smoke); `deploy-vps.yml` `verify` runs the same three steps after plan/contract gates and **before** `pytest`. No `--apply`, no `--require-ts`, no curl/wget/npm/docker pull in the new steps. YAML parses; unit CI tests (11) passed.
- `tools/provenance_checks.py` and `tools/sdk_smoke.py` unchanged (mtime Dec 27 23:2x); `sdk_smoke.py --out-dir` (CI form) → PASS, TS present locally; where `web/node_modules` is absent the TS leg reports `skipped_unavailable` and still `ok` (code `sdk_smoke.py:582,683-707,720`), as the CI handoff states. **No GitHub Actions run exists** (no commit/push).

---

## 5. D-13 residual reporting — verified

Own probe (3 tests, real reporting router + seeded 4-location hierarchy + real base rows for V-11/V-12/V-15/V-16/V-18; **3 passed**):

- **Unscoped baseline:** all 5 location-less reports return 200 with real seeded rows; generic exports JSON/CSV 200; pre-existing dead filter quirk unchanged (`/reports/turnover?location_id=…` → 422 `REPORT_FILTER_NOT_ALLOWED`).
- **LOCATION scope (user l1 + descendants):** `/reports/turnover`, `/reports/profitability`, `/reports/purchase-history`, `/reports/manufacturing-workbench`, `/reports/serial-history` → **403 `REPORT_SCOPE_UNENFORCEABLE`**, `details[0] = {view: <v_*>, scope_types:["LOCATION"], reason:"view_lacks_scope_dimension"}`; same for all five generic exports (JSON + CSV). Precedence verified: `/reports/turnover?location_id=<l4>` with LOCATION scope → **403** (fail-closed before filter validation; unscoped gives 422). Location-bearing views stay available and filtered to `{l1,l2,l3}`: stock-ledger, inventory-snapshot, stock-ledger-summary, summary export.
- **CLASS-B:** V-01 `/reports/stock-ledger` and summary filtered to `{l2,l4}`; `/reports/inventory-snapshot` **403** `view: v_inventory_snapshot, scope_types:["CLASS"]`; all five location-less reports **403 `["CLASS"]`**; summary CSV export 200 with 2 data rows + 24-column header.
- **Precedence:** role LOCATION l1 **AND** user CLASS-B → V-01 and summary empty (AND across dimensions), snapshot 403 `["CLASS"]` (only unenforceable dimension named), turnover 403 `["CLASS","LOCATION"]`; union within type: role LOCATION l1 + user LOCATION l4 → V-01 `{l1,l4}` and turnover still 403 `["LOCATION"]`; expired role → unrestricted 200 all views (4 locations).
- **Export continuation:** full CSV 4 data rows, no token; CSV `limit=2` → 2 rows + `X-Next-Page-Token`, follow token → remaining 2 rows, no header, union `{l1,l2,l3,l4}`, 24 columns, same header; CSV `limit=1` → 1 row + token; JSON `limit=2` → 2 items, `next_cursor` == header, follow → 2 items, `next_cursor: null`, no header; empty period → CSV `""` / JSON `{"items": []}` with no token; `limit=501` → 422; reversed dates → 422 `REPORT_DATE_RANGE_INVALID`; bad cursor → 400 `REPORT_CURSOR_INVALID`; `X-Next-Page-Token` is **not** in the OpenAPI 200 headers (runtime or aggregate), as documented.
- **Revenue:** `/api/v1/reports` catalogue **21** items, no revenue slug, derived only `stock-ledger-summary`; 4 revenue report paths → 404; 4 revenue export paths → 404 `REPORT_NOT_FOUND`; `/reports/profitability` 200 with `revenue_base = 0.000000000000` for every row.
- **Benchmark/DM-RPT-04 honesty:** reporting.md §5 explicitly calls the EXPLAIN (COSTS OFF) a 12-row plan shape only, not a benchmark; no materialisation; DM-RPT-04 recorded as a documented deviation; no p95/SLA claim. `app/contracts/reporting/build_from_app.py --check` → `stale: false`; reporting OpenAPI unchanged (wire header only).
- **No test weakening:** `test_reporting_data_scopes.py` keeps location/descendant/union/expired/malformed tests; the former "absent columns remain unfiltered" pin was replaced by `test_dimensions_absent_from_a_view_fail_closed` (asserts 403 + positive paths); `test_reporting_scope_policy.py` new (7); `test_phase4_reporting_scope_residual.py` new (5). All passed (full integration).
- Residuals (recorded): V-11/V-12/V-15/V-16/V-18 + non-V-01 views deny scoped principals until a dimension/semantics migration; Revenue/Revenue Detail need a real revenue source; dead `location_id` filter/param; role/user union vs unused `effective_data_scopes()` "user-level wins" needs platform-owner decision; generic export CSV has no continuation header; `export_max_rows`/`export_page_size` unimplemented; aggregation unbenchmarked at volume; no NetSuite GL/FX/multi-book parity.

---

## 6. Contracts, counts, suites and static gates

| Check | Result (own run) |
|---|---|
| Runtime / contract | **988 paths / 1,266 ops** on both; `x-skeleton 0`; deprecated **276**; `x-required-scopes` **1,247**; `generate --check` `written: []`; `contracts lint` PASS (16/21/16/1266/988/159); `export_runtime_openapi --check` current; runtime diff `ok:true`, declared_not_mounted 0, mounted_not_declared [] |
| Idempotency parity | 760 writes; contract == runtime `{required 278, optional 198, absent 284}`; mismatches 0; duplicate header params 0 |
| Aliases / SDK / FK appendix | 276 = 271 shadowed + 5 reachable compat (3 false positives fixed); `sdk_smoke --ts-specs both` PASS (contract/runtime 0 problems; parity ok; skeletons 0; Python subset + TS pass); CI-style `--out-dir` PASS; `refresh_fk_appendix --check` current (151 edges / 135 pairs; 43 migration-only; 4 drift) |
| Oracle / baseline | **288 tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes; 72 fixed + 14 anchored + 6 defaults = 92 partitions**; baseline `--strict` exit 0: 86/86, 57/57, 43/43, 300/300, 35/35 probes |
| Model / chain | `build_model.py` clean (`cross_entity_fk_edges 151`); `validate_model` **52/52**, coverage 86/86; chain **43** OK (`--require-complete`); parallel plan 43 OK; feature-sets 16/16; 59 jobs / 49 implemented / 10 no-op |
| Gates | `phase3_checks` **22/22**, 0 violations, read-only enforced (fresh and extended 0043); `provenance_checks` **8/8** + 3 report-only |
| Ruff / mypy | `ruff check app` **All checks passed**; `mypy app` **Success, 294 source files** |
| Migrations | **103 passed** (6:23) — includes new `test_0043_partition_defaults.py` (5) |
| Contracts + unit | **1,141 passed** (159 + 982), 0 skipped — all 982 passed in my run with `PHASE3_CHECKS_TEST_DSN` and `INVENTORY_BASELINE_TEST_DSN` set (lead recorded 977 passed / 5 skipped; the 5 are env-gated and ran here) |
| Integration | **637 collected = 633 passed, 4 skipped, 0 failed** (xdist loadfile). The 4 skips are `platform_data/test_platform_schema_live.py` (4 tests), which skip "database unavailable" when `DATABASE_URL` is not visible because a prior-imported `app/contracts/*/build_from_app.py` calls `os.environ.setdefault("DATABASE_URL", "…inventory-dev-password@localhost…")`; they pass **4/4** standalone or with `DATABASE_URL` set to the test DB → effectively **637 passed**. Pre-existing harness quirk, no product failure. |
| Invariants | **136 passed, 1 skipped** (pre-existing runtime-role skip) |
| Targeted | `app/tests/integration/phase4` **35 passed** (incl. 18 policy + 10 residual + 4 partition audit + others) |
| Total | **2,018 collected** (103 + 159 + 982 + 637 + 137); 0 failures; 5 env-dependent skips (4 above + 1 role) |

**Test weakening audit:** collected tests **1,954 → 2,018 (+64)**; **no tracked test file deleted**; reviewed diffs: job counts 57/46/11 → **59/49/10** (by_kind 42/7/10), migration head/count/tables updates for 0043, C-16/oracle/baseline 92/6-parent expectations, extension acceptance + gap detection added, stale-snapshot pin replaced by drift/PATCH-refresh assertions, fail-open reporting pins replaced by fail-closed 403 + positive unscoped paths, 11 skeleton-exception removals now assert no unmatched ops, idempotency deferred list pinned to mirror runtime. No weakening found.

**Known test-only caveats (not new):** the `costing/test_cost_versions.py` UTC/local date-boundary flake from review 17 remains unfixed but does not trigger while local and UTC dates agree (this run: Dec 28 both; the 1 failure from review 17 did not recur). The `build_from_app.py` `DATABASE_URL` setdefault causes the 4 env skips above.

---

## 7. Findings in detail

### MAJOR-1 (pre-existing FS-05, not introduced by Phase 4) — multi-layer FIFO/LIFO outbound fails `409 COSTING_ERROR`
- Constraint: `costing.cost_ledger_entry` has `uq_entry_line_run (tenant_id, inventory_transaction_line_id, movement_type, cost_run_id, effective_date) NULLS NOT DISTINCT` (`app/modules/costing/tables.py:268-271`; created with the costing schema in 0011 family; `research/model-audit.md:248` had already noted the partition-induced uniqueness weakness). A FIFO/LIFO outbound that spans more than one open layer emits one `OUT` entry per consumed layer for the same ledger line → the second entry violates the unique key.
- **Independently reproduced** (`/tmp/p18_ws_probe_test.py`, FIFO and LIFO): receipts 10@4 + 10@6, worksheet target 5 → post **409 `COSTING_ERROR`**, message contains `duplicate key value violates unique constraint` and `cost_ledger_entry`; on-hand stays 20, no T-08, worksheet stays DRAFT. Single-layer outbound works and retains layer history (own probe: on-hand 5, cost 5/20/avg 4, one open layer 5@4).
- Scope: **any** multi-layer FIFO/LIFO `OUT` line — not just T-08: T-20/T-23 counts, T-07 adjustments, etc. — because the uniqueness key is in the shared costing writer. It is **not** caused by Phase 4: the constraint predates 0043, P4-5a made no costing/migration change, and no test covered multi-layer outbound before.
- Handling: honestly documented in `worksheet-count-audit.md` §13.3 with pinned tests (`test_fifo_lifo_multi_layer_worksheet_outbound_hits_cost_entry_uniqueness_limit[FIFO|LIFO]`), `RESIDUAL-REGISTER.md:193` OPEN, `PHASE4-STATUS.md` closure residual, `RELEASE-READINESS`/`STATUS` note. Deliberately not fixed in P4-5a (needs FS-05 layer-entry uniqueness decision/migration; outside migration-free scope).
- **Impact / required action:** this is a real functional defect in FIFO/LIFO costing (multi-layer outbound cannot post). It does not block Phase 4 closure, but it should be fixed by the costing workstream (e.g. include layer/run in the key or persist one aggregate OUT entry plus layer consumptions) or formally accepted as an open release blocker **before release if FIFO/LIFO outbound is in scope**. Update the close-out wording accordingly (docs currently state Phase 4 accepted "PASS WITH MINOR"; this pre-existing MAJOR should be explicitly carried as an open release risk).

### M1 — Residual as-built doc drift outside the lead's rebase surface (doc-only)
- [`design/ARCHITECTURE.md`](../../design/ARCHITECTURE.md):247 and :377 still list **`409 POLICY_VIOLATION`** as the code for group-average worksheet prohibition, consigned restriction, over-receipt, etc.; as-built codes are specific (`PROHIBITED_WORKSHEET_ITEM` / `INVALID_WORKSHEET_TYPE` / `WORKSHEET_LINE_LIMIT_EXCEEDED` 422, `WORKSHEET_SNAPSHOT_DRIFT` 409, `COSTING_ERROR` 409 for group-average, `PROHIBITED_COUNT_TYPE` 409, `PROHIBITED_CONSIGNED_OPERATION` 409, `INSUFFICIENT_AVAILABLE`, `SERIAL_CONFLICT`). File untouched since Dec 27 14:43.
- [`INVENTORY-DATA-MODEL.md`](../INVENTORY-DATA-MODEL.md): header still says "reconciled to … the **32-revision** Alembic head `0032_currency_global_writes`" while the pack is at 43/0043; §NetSuite recheck still says "The model's worksheet prohibitions are **currently only design text, not guards**" (:618–621) and "there is **no worksheet** … guard" (:650–652), and item 9 lists absent 1,000-line/inactive/LIFO-FIFO guards as current — contradicted by P4-5a. The file was partially refreshed (P4-3b/0043/INV-24/D-09 notes added) but these research sections were not updated or marked historical.
- [`design/DATA-MODEL.md`](../../design/DATA-MODEL.md):810 states DM-RPT-04 without qualification while the period summary's request-time aggregation is a documented deviation only in `reporting.md` §5 / `RESIDUAL-REGISTER.md` ("tiny-fixture EXPLAIN only, DM-RPT-04 deviation"); annotate the invariant or add the cross-reference.
- **Not stale:** current-facing counts in `README.md` (historical section explicitly labelled "baseline review, pre-Phase 0 highlights; current: 988/1,266 …"), `STATUS.md`, `RELEASE-READINESS.md` (Phase 4 closure note; old 0040 table remains labelled as the 0040 record), `RESIDUAL-REGISTER.md`, `PHASE4-STATUS.md` (closure batch + post-review-18 residual list), `PHASE4-PLAN.md`, `deployment/HEADLESS-READINESS.md` (2,018 tests, 255 tools, 988/1266, 0 skeletons, 10 no-op jobs), `deployment/MCP.md` (255 tools, 988/1266, 276 aliases, 1,247 scoped), `phase4/provenance.md` §10.7 (stale 112/51 fixed). Old numbers elsewhere are in explicitly historical review/phase sections.
- **Impact:** documentation accuracy only; none of these is a code/contract defect. **Fix:** final doc pass annotating/refreshing the three spots.

### M2 — P4-3b and P4-5a decisions pending owner/lead sign-off (governance, no code change)
- P4-3b: the dated deprecation/removal window (**PROPOSED**, earliest removal 2027-07-01; W0/W1/W2), `QUALITY_HOLD:<status>` retention, per-tenant registry deferral and posted-link gate-only decision are recorded by `p4-prov-backfill` (`provenance.md` §11.3/§11.4; "Decisions still requiring owner sign-off" :682–686; status "PROPOSED … requires the sign-off below; not executed" :778–840). PHASE4-PLAN guardrail is "signed decision per item". Nothing is removed/executed, and the lead's close-out repeats "PROPOSED pending sign-off" honestly.
- P4-5a residuals (approval/SoD orphaned scope, LIFO/FIFO non-parity + FS-05 fix, no DB CHECK/trigger, DTO exposure, drift-refresh UX) are recorded as decisions/residuals by the agent; they should be explicitly accepted in the Phase 4 close-out record.
- **Impact:** no runtime/schema effect; Phase 4 can close if the lead/user ratifies these in the close-out (or records them as accepted residuals with owners). **Fix:** add a one-line ratification/decision record to PHASE4-STATUS / RESIDUAL-REGISTER at close-out; no code change.

---

## 8. What remains to close Phase 4 and release

**Phase 4 close-out (docs/governance only — deliverable work is done):**
1. Record review 18 verdict/outcome in `PHASE4-STATUS.md`/`PHASE4-PLAN.md` (they already reference review 18) and reconcile the "PASS WITH MINOR" wording with the pre-existing FS-05 MAJOR-class residual.
2. Ratify/accept M2: P4-3b dated deprecation-window proposal + QUALITY_HOLD retain + per-tenant/FK deferrals; P4-5a approval/SoD, LIFO/FIFO, DB-guard, DTO-exposure residuals.
3. Tidy M1 doc spots; final count/head check after the last edits.

**Release (CONDITIONAL GO, fresh-rebuild path only):**
- **Process:** explicit user authorization to commit; commit/PR; full CI on the committed SHA (the new `provenance-gates` job and deploy `verify` steps are offline-validated only — **no GitHub run**); PG16 CI run (evidence here and in handoffs is PG17.12 except provenance-b's PG16 run); fresh-rebuild ops run with runtime roles/backup/freeze; external scheduler + monitoring.
- **Ops for P4-4a:** wire external cron/worker to `ledger.partition.maintenance`, `platform.partition.maintenance`, `replenishment.partition.maintenance` (or `tools/ensure_partitions.py`) using the **owner/migration DSN**, not `platform_app`; alerting on C-16 `rows_outside_partitions`, job failures and window ends; contiguous monthly extension discipline; `procurement.partition.maintenance` stays documented no-op.
- **P4-5a:** triage/fix or formally accept **MAJOR-1 FS-05 multi-layer FIFO/LIFO** before claiming FIFO/LIFO support; decide approval/SoD (`/approve` + `inventory.worksheet.approve`/SoD or retire the scope + FS-04 lifecycle wording); optional DB CHECK/trigger migration with preflight; decide exposing `ownership`/`uom_id`; no `/refresh` route (DRAFT PATCH / void+recreate).
- **P4-3b:** sign the dated window; execute/owner-review backfill only if a retained dirty DB is in scope (fresh rebuild is a no-op); legacy unregistered labels remain report-only; ambiguous rows need owner reconciliation; per-tenant registry/FK reopen triggers documented.
- **D-13:** additive view-dimension/semantics migration for V-11/V-12/V-15/V-16/V-18 and non-V-01 flat dims (until then location-scoped principals get 403 and flat-dim scoped principals lose non-V-01 reports); real revenue source for Revenue/Revenue Detail; generic export CSV continuation; `export_max_rows`/`export_page_size`; representative-volume benchmark before any SLA/materialisation decision; platform-owner decision on role/user precedence vs `effective_data_scopes()`.
- **Phase 1/backlog:** 276 deprecated aliases (removal only after signed deprecation window); idempotency runtime enforcement (14 FS-10 PATCH/DELETE + read-only `POST /costs/reconcile`; optional modules FS-08/11/13/14/00); If-Match/ETag optionality (39 optional; 13 paths lack versioned GET; 211/506 GETs emit ETag); DTO tightening (830/1,249 responses, 292/647 request bodies permissive); I-05 4 name-drift FKs; full external Python SDK generator; Phase 0/3 target-run/UAT/sign-offs.
- **Explicit non-claims:** no NetSuite parity (worksheet LIFO/FIFO averaging deliberately not implemented; 1,000-line cap stricter than NetSuite "up to"/"should not"; drift guard is a repo contract hardening), no production/legacy-data claim, no ledger repartition, no generic stock-document rewrite, no load/soak/security review beyond existing tests.

---

## 9. Hygiene

- **Only file authored by the reviewer:** this report. No code, migration, contract, design or baseline edits by me; the lead's concurrent doc rebase (PHASE4-STATUS/PLAN, README, STATUS, RELEASE-READINESS, RESIDUAL-REGISTER, HEADLESS-READINESS, design/DATA-MODEL, INVENTORY-DATA-MODEL, phase0/3 docs) is the lead's work and was observed, not made by me.
- **Hygiene:** no commit/push; HEAD stays `8058075`; working tree uncommitted (`git status --short` 269 → 270 entries after the lead's doc rebase/regenerated evidence); no production DB; `inv-s0-gate` untouched; `audit.before.json` untouched (mtime Dec 23); my container `inv-p4c-rev-pg-2026` removed; **lead's `inv-p4close-pg` untouched**.
- **Regenerated by validation commands (expected):** `build_model.py` rewrote `inventory-data-model.json`, `ENTITY-CATALOGUE.md`, `inventory-erd.mmd`, `physical-coverage.md` deterministically; `contract_runtime_diff.py` refreshed `verification/evidence/RESIDUALS/contract-runtime-diff.json`; `api_residual_report.py` refreshed `api-residuals.json`; `sdk_smoke.py` refreshed `verification/evidence/RESIDUALS/sdk-smoke/*`. All current at `0043` (`refresh_fk_appendix --check` current, `validate_model` 52/52, export check current, diff ok).
- **Scratch:** `/tmp/p18_*` probes, plugins, logs and JSON only.
