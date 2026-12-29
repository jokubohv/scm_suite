# 17 — Phase 4B + residual review: provenance completion, P4-4/P4-5 audits + P4-5a hardening, D-13 remaining, residual sweep

**Reviewer:** `p3-reviewer` (independent of `p4-provenance-b`, `p4-reporting-b`, `p4-audit`, `p4-harden`, `p4-residual`; author of reviews 11–16)
**Date:** 2026-12-28 (America/New_York; runs spanned 2026-12-27 23:4x → 2026-12-28 00:2x ET)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0–4 tree
**Head:** `0042_source_document_registry` (42 revisions, single chain, no 0043)
**Scope:** independent acceptance review of tasks 48–52 — P4-3b provenance completion, P4-4/P4-5 audits, P4-5a worksheet hardening, D-13 remaining, and the residual sweep — per
[`../phase4/provenance.md`](../phase4/provenance.md) §10, [`../phase4/partition-volume.md`](../phase4/partition-volume.md),
[`../phase4/worksheet-count-audit.md`](../phase4/worksheet-count-audit.md) §10–§12, [`../phase4/reporting.md`](../phase4/reporting.md) "P4-2b",
[`../phase4/residuals.md`](../phase4/residuals.md), [`../phase4/PHASE4-STATUS.md`](../phase4/PHASE4-STATUS.md),
[`../RESIDUAL-REGISTER.md`](../RESIDUAL-REGISTER.md), [`../RELEASE-READINESS.md`](../RELEASE-READINESS.md).
**Write scope:** this file only. No fixes by the reviewer, no commit/push, no production DB, `inv-s0-gate` untouched.
**Environment:** own disposable container `inv-p4b-rev-pg-2026` (`postgres:17-alpine` / PostgreSQL 17.12, `127.0.0.1:55469`); DB `inventory_test` plus probe DBs `inv_p17_probe` and `inv_p17_gate` migrated to head `0042`. Probes/scratch in `/tmp` only; container removed after the runs.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | No product/runtime/schema defect found in the delivered Phase 4B scope. |
| MAJOR | **0** | All handoff claims for P4-3b, P4-4/P4-5, P4-5a, D-13 remaining and the residual sweep independently reproduce. |
| MINOR | **3** | M1 Phase 4 tracking docs stale/inconsistent; M2 release-facing docs carry pre-sweep numbers and C1/C2; M3 pre-existing UTC/local date-boundary test flake. None is a product defect. |

**Accepted:** P4-3b provenance completion (registry API, helper adoption, manufacturing real-ledger fix, P-00..P-07 completeness gate), P4-4 partition/volume audit decision, P4-5 worksheet/count audit + P4-5a high-severity guards, D-13 remaining (all 21 views typed, summary export, role/descendant data scopes, Revenue deferral), and the residual sweep (contract == runtime **988 paths / 1,266 ops**, 0 `x-skeleton`, 276 deprecated aliases, idempotency declaration parity, SDK smoke, FK appendix 151/135, 7 failures closed).

**Phase 4 is not complete.** P4-4a (3 uncovered partitioned parents + unscheduled maintenance + gate/oracle window coupling) is the highest-priority remaining item and is a **release-blocking operational residual** for any deployment that outlives the current windows (`platform.audit_event` / `platform.outbox_event` hard-fail from **2027-03-01**; verified). P4-5a residual decisions, provenance-gate CI wiring, alias removal window, idempotency runtime enforcement, DTO tightening, If-Match/ETag and the Phase 3 release conditions (commit/PR/CI, PG16, ops/UAT/sign-off) remain.
**Release readiness:** remains **CONDITIONAL GO for the fresh-rebuild path only** (currently a 0040 record — see M2); no production, NetSuite-parity, load or sign-off claim is supported.

### MINOR findings

| ID | Finding | Evidence | Fix |
|---|---|---|---|
| **M1** | **Phase 4 tracking docs stale/inconsistent after the latest batch** (lead-owned rebase). | [`PHASE4-PLAN.md`](../phase4/PHASE4-PLAN.md):12–14, :59–63; [`PHASE4-STATUS.md`](../phase4/PHASE4-STATUS.md):73–79; [`provenance.md`](../phase4/provenance.md):456–457, :553 | Rebase status cells and remove closed items from "residual/next" (doc-only). |
| **M2** | **Release-facing docs carry pre-sweep numbers / open-gate statements that contradict the current tree.** | [`deployment/HEADLESS-READINESS.md`](../../deployment/HEADLESS-READINESS.md):15–16, :19, :110, :119, :121–122; [`README.md`](../README.md):68–80; [`RELEASE-READINESS.md`](../RELEASE-READINESS.md):3–8, :46–47 | Refresh/annotate before any release claim (doc-only). |
| **M3** | **Pre-existing UTC/local date-boundary test flake** in `costing/test_cost_versions.py` (test-only; file not changed in this batch). | `app/tests/integration/costing/test_cost_versions.py:109,161,166` vs `app/modules/costing/service.py:340` | Make the test use `datetime.now(UTC).date()` (or inject the clock). |

Details in §7.

---

## 1. Method and independent environment

1. Clean disposable Postgres 17.12 container; `alembic upgrade head` → `0042_source_document_registry`; fresh DBs `inv_p17_probe` and `inv_p17_gate` built by migration (real head).
2. Independent probes written by the reviewer (not the authors' tests) in `/tmp`: `p17_provenance_probe.py` (real `LedgerService` postings + each P-00..P-07 corruption + cutover variants), `p17_registry_probe.py` (ASGI router, list/domain/detail/inactive/404/scope), `p17_ws_probe_test.py` + plugin (14 worksheet guard scenarios via shared fixtures), `p17_rep_probe_test.py` + plugin (role/descendant/fail-closed scopes, typed rows, JSON/CSV export, Revenue 404, export scope).
3. Repository verification tools run against the fresh DBs: `phase2_oracle.py --check`, `inventory_baseline.py --no-row-counts --strict`, `validate_model.py`, `build_model.py`, `chain_guard`, `check_parallel_plan.py`, `feature_sets.py validate`, `provenance_checks.py` (fresh + probe DB), `phase3_checks.py` (fresh DB, 22 gates), `export_runtime_openapi.py --check`, contracts `generate --check` / `lint`, `contract_runtime_diff.py`, `api_residual_report.py`, `refresh_fk_appendix.py --check`, `sdk_smoke.py --ts-specs both`, `ruff check app`, `mypy app`.
4. Full suites on the same DB: `migrations` alone, `contracts` + `unit` + `migrations` combined under xdist, full `integration` (`-n 4 --dist loadfile`), `invariants`, plus targeted reruns of the changed surfaces (44 tests) and reporting (25 tests).
5. Manual checks: `pg_class.relkind='p'` partition tree and bounds, dry-run `ensure_partitions.py`, out-of-window large-partition insert probe, code inspection of the manufacturing label fix and boundary helper adoption, NetSuite citation re-fetch, tracked-test-diff audit for weakening.

**Note on environment/reproducibility:** the handoff [`provenance.md`](../phase4/provenance.md) §10.8 records that `p4-provenance-b`'s DB runs used a PostgreSQL **16** container; all of my independent runs are PostgreSQL **17.12**. PG16 is not re-run in this review and remains a release/CI condition. Also, `p4-harden`'s `PHASE4-STATUS.md`:62 states full integration "618 passed, 1 failed"; the current collection is **619** tests (`614 passed, 1 failed, 4 skipped`) — no tests are missing (619 collected = 619 accounted for) and `app/tests` was not changed after the handoff, so the 618 figure is a handoff miscount; the only failure is M3.

---

## 2. P4-3b provenance completion — verified

### 2.1 Completeness gate `tools/provenance_checks.py`

`--list`: **8 gates P-00..P-07 + 3 report-only R-01..R-03**. Fresh `inv_p17_probe` run: exit 0; `gates=8, gates_passed=8, gates_failed=0, gate_violations=0, report_only=3, selected=11`; read-only enforced (`observed_transaction_read_only=on`, `writes_issued=false`).

My own probe seeded real `LedgerService` postings (T-01 receipt, T-07 adjustment, T-24 revaluation, reverse) plus a real `TYPE_MIGRATION` boundary link via `create_document_link` (`ITEM` → second `ITEM`), then ran the CLI as a subprocess:

| Probe | Result |
|---|---|
| Positive (real postings + link) | exit 0; **8/8 PASS**, 0 violations; P-01/P-04/P-05/P-07 non-vacuous; read-only enforced |
| P-00: insert unexpected registry code `P17_BOGUS` | exit 1; **P-00 FAIL** (1 violation) |
| P-01: post-cutover registered source + source id, delete its `LEDGER_SOURCE` edge | exit 1; **P-01 FAIL** (1); scope transactions 5 |
| P-02: reversal without `LEDGER_REVERSAL` | exit 1; **P-02 FAIL** (1) |
| P-03: post-cutover free-text/unregistered source label | exit 1; **P-03 FAIL** (1) |
| P-04: extra mismatched `LEDGER_SOURCE` edge (qty 999 / amount 999) | exit 1; **P-04 FAIL** (2: extra + mismatch) |
| P-05: `FREE_TEXT_LINK` link family | exit 1; **P-05 FAIL** (1) |
| P-06: endpoint `MYSTERY_ENTITY` | exit 1; **P-06 FAIL** (1) |
| P-07: orphan `ITEM` target (and orphan boundary source) | exit 1; **P-07 FAIL** (1) |
| All corruptions together | exit 1; gates failed = **P-01..P-07** (P-00 was cleaned) |
| Default cutover (R-01 report-only) | exit 0; `legacy_unregistered_label_txns=2`, no gate failure |
| `--legacy-before 2026-12-26T00:00:00Z` | P-03/P-05 **FAIL** (legacy rows now in gate scope) |
| `--legacy-before 2099-01-01T00:00:00Z` | P-03/P-05 **PASS** (all treated as legacy) |

So the gate is non-vacuous, each gate has a targeted negative, and cutover is honestly configurable. R-01/R-03 report pre-cutover gaps rather than failing; R-02 is registry usage. Gate default cutover 2026-12-27T00:00:00Z is documented; fresh rebuilds have no legacy rows.

### 2.2 Registry read API (`/api/v1/source-document-types`, `/…/{code}`)

Independent ASGI probe (router + real DB, `PlatformObject` responses; scope `platform.reference.read`):

- `GET /api/v1/source-document-types` → **200, count 35, items 35**, ordered `(domain, code)`; item keys `{code,label,domain,description,is_active}`.
- `domain=COSTING` → 6 codes; `domain=WMS` → 6; invalid domain → **422 `VALIDATION_ERROR`**.
- Detail `quality.inspection` → 200, domain `QUALITY`, active, dotted lower-case code preserved; unknown → **404 `SOURCE_DOCUMENT_TYPE_NOT_FOUND`**.
- Inactive toggle: temporarily retired `SPECIAL_ORDER_LINK` → default list **34**, `include_inactive=true` **35**, detail 200 `is_active=false`; restored.
- Scope: `platform.documentlink.read` token → **403 `FORBIDDEN_SCOPE`** on list and detail.

DTO note: responses use the existing `PlatformObject` shape (loose dict), consistent with the platform artifacts router; typed registry row models are not added (falls under R-13 DTO tightening, not a defect). Grant-level SELECT-only for `platform_app` on the registry table was verified in review 16 (table/grants unchanged; no new migration).

### 2.3 Boundary helper adoption + manufacturing real-ledger fix

Code inspection confirms the §10.2/§10.9 inventory: `create_document_link` / `require_source_document_type` adopted in `quality/repository.py` (`QUALITY_RELEASE`/`QUALITY_IMAGE`; legacy `QUALITY_HOLD:<status id>` direct insert retained), `counts/repository.py` + `counts/approvals.py`, `procurement/service.py` (`_link_document` / `_link_reversal_document`; narrow `allow_signed_amount=True` only for the legacy negative `LANDED_COST_ESTIMATE_REVERSAL` edge, default still rejects negative), `pricing/repository.py` (coupon/price-update entity links), `item_master/service.py` (`TYPE_MIGRATION`). `app/core/document_links.py` adds the 16 known families + 10 platform entity types + `is_known_document_link_type()`.
**Manufacturing fix:** `manufacturing/service.py:2448-2469` now posts `ASSEMBLY_BUILD` (was the invalid movement label `ASSEMBLY_CONSUMPTION`), and `:2724-2753` posts `ASSEMBLY_UNBUILD` (was `ASSEMBLY_UNBUILD_RETURN`); `source_doc_type` `ASSEMBLY_BUILD`/`ASSEMBLY_UNBUILD`. This was a genuine real-ledger defect masked by recording-port tests; the new real-ledger assembly test covers post + reversal edges.

Targeted rerun: `provenance` (5) + `provenance_links` (9) + `manufacturing/test_assembly_posting_provenance.py` (1) + `phase4` (22) + the 7 previously failing tests = **44 passed**. Full integration also passes every provenance/boundary family (only M3 fails).

### 2.4 P4-3b residual (unchanged, documented)

No posted-transaction FK/validated-link DB enforcement (app writers + read-only gate only); `QUALITY_HOLD:*`/`inventory.transaction` legacy format retained; legacy `source_doc_type`/`source_doc_id` column removal only after a signed deprecation window; backfill/repair is an owner-approved offline idempotent procedure (never in migrations/gate); registry extension (tenant-specific codes) and value-document txn→txn reversal edge not built; **the gate is standalone — not referenced by `Makefile`, `.github` or `phase3_checks.py`** (grep verified).

---

## 3. P4-4 / P4-5 audits and P4-5a hardening — verified

### 3.1 P4-4 partition/volume facts (D-01)

Queried the live head-0042 catalog (`pg_class.relkind='p'` + `pg_inherits` + bounds):

| Parent | Children | DEFAULT | Range present |
|---|---:|---:|---|
| `costing.cost_ledger_entry` | 25 | 1 | 2026-11 → 2027-12 (+DEFAULT) |
| `costing.cost_layer_consumption` | 25 | 1 | 2026-11 → 2027-12 (+DEFAULT) |
| `traceability.serial_number_history` | 7 | 1 | 2026-11 → 2027-05 (+DEFAULT) |
| `platform.audit_event` | 4 | **0** | 2026-11 → 2027-02 |
| `platform.outbox_event` | 4 | **0** | 2026-11 → 2027-02 |
| `replenishment.demand_history` | 24 | **0** | 2026-01 → 2027-12 |

- Total 6 partitioned parents, 57 core partitions (+3 DEFAULT) — exactly the audit's correction (3 core + 3 uncovered parents).
- `tools/ensure_partitions.py --dry-run --json` → exit 0; months `2026-12`, `2027-01`, `through_month 2027-01`; only covers costing/traceability.
- Own out-of-window probe on `inv_p17_probe`: `platform.outbox_event` insert at `2027-01-15` → `INSERT 0 1` (routed); insert at `2027-03-15` → **`ERROR: no partition of relation "outbox_event" found for row`** (hard-fail). Confirms P4-4a-2 is real for audit/outbox from **2027-03-01**; `demand_history` has the same exposure from **2028-01-01**; costing/serial have DEFAULT partitions (rows would land in DEFAULT and trip C-16/oracle gates rather than fail).
- Maintenance not scheduled: only `schema_ddl.py`/CLI references; `ledger.partition.maintenance`/`procurement.partition.maintenance` are documented no-ops.
- Tests: `test_ensure_partitions.py` 15 unit + `test_phase4_partition_audit.py` 4 integration = 19 (collected; passed in unit and targeted 44).

**P4-4a residual (audit §6) accepted as recorded, with release impact:** (a) wire real monthly maintenance (job slot or owned external cron) for the two Phase 2 functions; (b) cover `platform.audit_event`, `platform.outbox_event`, `replenishment.demand_history` with DEFAULT + maintenance/retention before 2027-03-01; (c) define C-16/oracle/baseline extended-window policy before running maintenance (running it today turns gates red); (d) ops runbook/alerts; (e) revisit ledger partitioning only with real volume evidence. These are **operational release blockers**, not defects in P4-4's audit decision.

### 3.2 P4-5a worksheet guards (own probe + committed tests)

My probe (`/tmp/p17_ws_probe_test.py`, real API router + DB fixtures, no author test code reused beyond helpers):

| Scenario | Result |
|---|---|
| WS-1 lot line on create | **422 `PROHIBITED_WORKSHEET_ITEM`**, `reason=LOT_SERIAL_LINE`, `field=lot_id`; no worksheet/T-08; on-hand unchanged |
| WS-2 serial line | 422 `LOT_SERIAL_LINE` (`field=serial_id`) |
| WS-3 `LOT_NUMBERED` item type | 422 `NUMBERED_ITEM_TYPE` |
| WS-4 consigned ownership | 422 `CONSIGNED_OWNERSHIP` |
| WS-5 `worksheet_type=INCREMENTAL` | 422 `INVALID_WORKSHEET_TYPE` |
| WS-6 inactive item | 422 `INACTIVE_ITEM` |
| WS-7 1,001 lines | 422 `WORKSHEET_LINE_LIMIT_EXCEEDED` `{lines:1001, max_lines:1000}` |
| WS-8 owned create (system 10, new 12 → variance 2) → PATCH to 20 → post | 200 POSTED; on-hand 20; exactly 1 T-08 (`WORKSHEET/OWNED`, qty 10) |
| WS-9 post replay | 200 `replayed=true`, same txn, still 1 T-08 |
| WS-10 reverse | 200; on-hand 10; 2 T-08 rows |
| WS-11 re-post after reverse | **409 `INVALID_STATE_TRANSITION`** |
| WS-12 post a VOID worksheet | 409 `INVALID_STATE_TRANSITION` |
| WS-13 generic `/inventory-transactions` T-08 consigned movement | 422 `PROHIBITED_WORKSHEET_ITEM` |
| WS-14 direct-SQL raw consigned DRAFT row post | 422 `CONSIGNED_OWNERSHIP`; no new T-08; on-hand 10 |

Committed tests: `phase4/test_phase4_worksheet_count_policy.py` **18 passed** (5 audit + 13 P4-5a; including 1,000-line accepted, bulk PATCH, direct-SQL lot/serial/numbered/type rows rejected at post, inactive-at-post, void/reverse/post-status, generic T-08 route, and the replaced pre-hardening lot-mispost probe) + `unit/inventory_ledger/test_worksheet_rules.py` **3 passed**. OpenAPI/contracts unchanged (`SkipJsonSchema` validation-only fields; `export_runtime_openapi.py --check` current; contracts 159 pass), head stays 0042.

**NetSuite citation check (independently re-fetched 2026-12-28, reference only):**
- [Inventory Adjustments](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2259648.html): "For serialized or lot-numbered items, you can use the Inventory Adjustment form only." — **exact**.
- [Creating an Inventory Worksheet](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_161981128590.html): "You can't use them for lot-numbered, serialized, or inactive items." and "You can adjust up to 1,000 line items at a time."; "You should not create an inventory worksheet that has more than 1000 item lines." — quotes verified; the repo hard-enforces the 1,000 cap while NetSuite words it "up to"/"should not", which audit §11.4 explicitly labels as a deliberate stricter guard.
- [Consigned Inventory Management](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_94502112.html): "You cannot add vendor consigned items to the following transactions … Inventory Worksheet …" — audit's paraphrase (vendor-consigned items cannot be added to an Inventory Worksheet) is **accurate**.

**P4-5a residual (audit §11, accepted as recorded):** snapshot-drift guard/`409 WORKSHEET_SNAPSHOT_DRIFT` not implemented (post re-bases on live on-hand; stored `system_qty`/`variance_qty` informational; FS-04 wording needs alignment); single-step DRAFT post preserved; no `/approve` route / `require_approval` (approve scope + SoD orphaned); LIFO/FIFO averaging not implemented; no DB CHECK/trigger (direct-SQL invalid DRAFT rows possible but cannot post); `WorksheetLineOut` omits `ownership`/`uom_id`, `variance_qty` app-computed, ENTITY-CATALOGUE M-15 wording stale; group-average guard only at posting; counts follow-ups unchanged. Each is documented with owner/next.

---

## 4. D-13 remaining (reporting) — verified

**Independent probe** (`/tmp/p17_rep_probe_test.py`, two tests, real reporting router + seeded world with 4-location hierarchy; 2 passed):

- **Scopes (role + descendants):** role-level `LOCATION` scope with `include_descendants=true` → stock-ledger, inventory-snapshot and summary all restricted to `{l1,l2,l3}` (not unrelated `l4`); `false` → `{l1}`; malformed-only scope → 0 rows / empty summary (**fail closed**); valid single `l2` → `{l2}`; role `LOCATION l1` **AND** user `CLASS-B` → empty (`l1` rows are `CLASS-A`; AND across scope types); **expired role** (effective_to past) → unrestricted 4 locations (role not applied). This matches the documented semantics and existing auth/item-master resolution.
- **Typed rows/projection:** `/reports/inventory-snapshot` 200 with 4 typed rows whose keys are exactly the live view columns; freshness/next_cursor present; `fields=item_id,location_id,qty_on_hand` → exactly those keys; unknown field → **422 `REPORT_FIELD_NOT_ALLOWED`**; `/reports/inventory-valuation` 200 typed list.
- **Summary export:** JSON export matches summary items; `limit=1` cursor paging yields the second row; CSV export 200 `text/csv; charset=utf-8`, **24-column header**, 4 data rows; location filter applied; reversed dates → **422 `REPORT_DATE_RANGE_INVALID`**; catalogue `stock-ledger-summary` derived `{exportable:true, export_path:/api/v1/reports/stock-ledger-summary/export}`.
- **Revenue deferral:** `/api/v1/reports/revenue`, `/reports/revenue-detail` and both `/export` paths → **404** (no placeholder payload).
- **Export scope:** read+cost.view only → export **403 `FORBIDDEN_SCOPE`** (summary 200); export-only → export 200 (summary 403).

**Committed coverage:** `app/tests/integration/reporting` **25 passed** standalone, including typed rows for all 21 view-backed endpoints (V-01 + V-02..V-21, V-10 shared by `/reports/inventory-activity` and `/inventory/details/search`), `fields=`/paging/filters, data scopes and summary export; full integration reporting green (ATB test fixed). Combined with the probe, all 21 view-backed endpoints are accepted as typed.

**Residuals (documented):** Revenue/Revenue Detail remain deferred (no sales-revenue source); exports are streaming (not JSON-typed); request-time aggregation has no benchmark/materialised view; some views lack a location dimension for location scoping; no NetSuite GL/FX/multi-book parity.

---

## 5. Residual sweep — verified

| Item | Measured (own run) | Evidence |
|---|---|---|
| Contract == runtime | **988 paths / 1,266 ops** on both; `contract_runtime_diff.py` exit 0, `ok:true`; `declared_not_mounted=0`, `implemented_declared_not_mounted=[]`, `mounted_not_declared=[]`; **`contract_first_skeleton_operations=0`**, `contract_only_operations=[]` | runtime diff + `verification/evidence/RESIDUALS/contract-runtime-diff.json` |
| Contract tooling | `generate --check` → `written: []`; `lint` → `feature_sets=16 contracts=21 fragments=16 operations=1266 paths=988 event_schemas=159`; `export_runtime_openapi.py --check` current | own runs |
| 11 skeleton ops removed | Specs corrected/removed (FS-00 `GET /openapi.json`, FS-04 5 transfer lifecycle rows, FS-05 6 costing rows); no mounted operation removed; 11 unmounted contract rows gone; contract suite 159 pass | `contracts/CHANGELOG.md`, contract tests, own diff |
| Deprecated aliases | **276** = **271 shadowed** + **5 reachable compatibility**; canonical map 276/276 (0 unmapped/ambiguous); 3 item-master false positives fixed (non-deprecated) | `tools/api_residual_report.py` exit 0; `api-residuals.json` |
| Idempotency declarations | Writes 760; contract == runtime `{absent 284, optional 198, required 278}`; **0 mismatches, 0 duplicate params**; `contract_equals_runtime: True` | `api_residual_report.py`; `test_fs10_provider_contract.py:19-34` pins the 14 FS-10 PATCH/DELETE ops to mirror runtime (honest, not a weakening) |
| If-Match/ETag | 39 optional / 0 required; 211/506 versioned GETs emit ETag; 13 If-Match paths lack versioned GET | `api-residuals.json` |
| SDK smoke | `tools/sdk_smoke.py --ts-specs both` exit 0: PASS contract 988/1266 (0 problems), runtime 988/1266 (0), parity ok, skeletons 0 / contract_only 0 / runtime_only 0; Python subset (9 models / 5 ops) pass; TS pass; negative consumer fails as designed | `/tmp/p17-sdk.out`, `sdk-smoke/report.json` |
| FK appendix / model | `refresh_fk_appendix.py --check` → current; **151 edges / 135 entity pairs** = 116 metadata + 35 migration; 43 migration-only; 4 I-05 name-drift rows; 257 metadata + 43 migration-only = 300 installed; `build_model.py` clean (`cross_entity_fk_edges: 151`); `validate_model.py` **52/52**, coverage **86/86** | own runs, `fk_edges.json` |
| 7 pre-existing failures | 6 platform tests now expect **400 `IDEMPOTENCY_KEY_REQUIRED` problem+json** (not 422); reporting ATB uses current-partition timestamps; all 7 pass standalone and in full integration (only M3 fails) | own targeted run (44 passed) |
| CI static gates | `ruff check app` → **All checks passed**; `mypy app` → **Success, 294 source files** | own runs |
| No test weakening | Total collected **1,954** vs 1,873 at review 16 (**+81**); 0 tracked test files deleted; tracked test diffs reviewed: 34→35 platform tables (0042), consigned T-20→T-23 (D-15, renamed/replaced test), 422→400 idempotency, skeleton exception sets removed (assert none missing), ledger routes 74→75, reports 22→24, migration table counts updated, balance test rewritten with stronger C-03 drift SQL; the only new `pytest.skip` is the pre-existing "reporting views not applied yet" guard moved into a helper | `git status`, `git diff`, collect counts |

**Not closed / still open (as handed off):** alias removal after signed deprecation window (271 shadowed; 5 compat); idempotency runtime enforcement (284 absent writes incl. 14 FS-10 PATCH/DELETE + read-only `POST /costs/reconcile`; 198 optional; 284 absent); DTO tightening (1,249 responses, 830 `additionalProperties:true`; 647 request bodies, 292 permissive); ETag/If-Match gaps; I-05 4 name-drift FKs; no external full Python SDK generator; provenance gate not wired into CI; Phase 1 exit criteria "no duplicate shapes" still not met (accepted under window).

---

## 6. Suites, counts and static gates

| Suite / check | Result |
|---|---|
| `alembic upgrade head` | `0042_source_document_registry`; chain guard **OK 42**; parallel plan OK (migrations 42, 16/16 sets); features validate OK 16/16 |
| Oracle | **288 tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes / 48 costing + 3 default partitions** |
| Baseline `--no-row-counts --strict` | exit 0: `core_tables=86/86 core_partitions=57/57 migration_fks=43/43 installed_fks=300/300 probes=35 (35 ok, 0 unavailable/error/rows)` |
| `phase3_checks.py` (fresh `inv_p17_gate`) | exit 0; **22/22 gates PASS**, 0 failures, `not_evaluated=[]`, read-only enforced (22 gates unchanged; provenance gate is separate) |
| `provenance_checks.py` (fresh) | exit 0; **8/8 gates PASS**, 0 violations, R-01..R-03 ran |
| Migrations (`app/tests/migrations`) | **98 passed** alone (224.8 s); in xdist combined run 97 passed + 1 skip = known transient `CREATE DATABASE` skip (`test_0001_0002_0003.py:121`) |
| Contracts (`app/tests/contracts`) | **159 passed** |
| Unit (`app/tests/unit`) | **941 passed** |
| Integration (`app/tests/integration`, `-n 4 --dist loadfile`) | **619 collected: 614 passed, 1 failed (M3 date flake), 4 skipped** — the only failure passes standalone after local midnight; no other failure |
| Invariants | **136 passed, 1 skipped** (pre-existing runtime-role skip) |
| Targeted reruns | provenance 5 + phase4 22 + manufacturing 1 + provenance_links 9 + 7 prior failures = **44 passed**; reporting **25 passed** |
| Static | `ruff check app` clean; `mypy app` Success 294 files |

**Overall full-suite truth:** **1,948 passed, 1 failed (M3, passes standalone), 5 skipped of 1,954 collected**; with M3 fixed it is 1,949 / 0 / 5. Nothing in the delivered Phase 4B scope fails.

---

## 7. Findings in detail

### M1 — Phase 4 tracking docs stale/inconsistent (lead-owned rebase)
- [`PHASE4-PLAN.md`](../phase4/PHASE4-PLAN.md):12 keeps P4-2 at "Implemented; accepted in review 15" and :13 says P4-3b (boundary/free-text writers, registry API, completeness gate) "remains"; :14 still shows P4-4 as **Planned**; "Next" (:59–63) still asks for review 16 and P4-3b. In reality P4-2 D-13 remaining, P4-3b, and the P4-4 audit are delivered (and accepted here).
- [`PHASE4-STATUS.md`](../phase4/PHASE4-STATUS.md):73–79 "Residual / remaining Phase 4" contradicts its own "Latest batch" (:63–71): it says the other 20 reports are dynamic, the summary has no export and role-level scopes are not honoured (all delivered); lists P4-3b boundary writers/registry API/completeness gate as remaining; says the P4-4 audit was "not changed by P4-5a" although delivered. Its "Implemented; accepted in review 17" status is pending.
- [`provenance.md`](../phase4/provenance.md):456–457 and :553 still say `validate_model`/README carry 985 paths and the model has 112 edges / 99 pairs and 51/52; current values are 988/1,266, 151/135, 52/52.
- **Impact:** documentation only; a closer could mis-read delivered work as outstanding. **Fix:** final doc rebase by the lead (R-04 owner).

### M2 — Release-facing docs carry pre-sweep numbers / stale gate statements
- [`deployment/HEADLESS-READINESS.md`](../../deployment/HEADLESS-READINESS.md):15 says "1,314 passed across the full suite" (current 1,954 collected / 1,949 passing with M3 fixed); :16 says "240 curated tools" (actual **255** computed from `build_tool_registry(runtime spec)`; `deployment/MCP.md`:30 says 255); :19, :110 and :119 still claim **11 skeleton operations** in the contract aggregate, contradicting :31–32 and the verified 0 skeletons on both sides; :121–122 still quote 1,271 live / 1,261 documented routes. README:30 and STATUS.md are current, so this is a partial rebase.
- [`README.md`](../README.md):68–80 "What the API review says (highlights)" reproduces the pre-Phase-0/1 findings (983/1,261 vs 992/1,270, 11 contract-only, 99 skeletons, 239 duplicate shapes/277 aliases/0 deprecated, 214 required keys) without a historical label, directly after current 988/1,266 / 276-alias statements; it should be marked historical or refreshed.
- [`RELEASE-READINESS.md`](../RELEASE-READINESS.md):3–8, :46–47 is the **0040 record** and still states the uncommitted tree fails ruff (1 error) and mypy (7 errors); at current head 0042 both pass (ruff clean; mypy 294 files). It also predates 0041/0042 and the P4 changes. The earlier reviews accepted it as a 0040 record (review 15 M2), and the task did not ask to rewrite it, so this is not a product finding; however, no release claim should be made from it without an updated record.
- **Impact:** release/doc honesty; no runtime effect. **Fix:** refresh/annotate before any release/PR narrative; keep genuinely historical docs clearly labelled.

### M3 — Pre-existing UTC/local date-boundary test flake
- `app/tests/integration/costing/test_cost_versions.py:109` creates the new cost version with `effective_from=date.today().isoformat()` (local date) and :166 asserts `effective_from == date.today().isoformat()`, while activation derives the effective date from `datetime.now(UTC).date()` (`app/modules/costing/service.py:340`). Whenever local date ≠ UTC date (evening in America/New_York), the stored UTC date is the next day and the assertion fails.
- Reproduced at **23:59:45 EST 2026-12-27** (04:59 UTC 2026-12-28): `assert '2026-12-28' == '2026-12-27'` in `test_activation_supersedes_prior_active_and_posts_t24_for_on_hand`; rerun at **00:00:28 EST** → **1 passed**. File is untracked and unchanged in this batch; handoff already named it.
- **Impact:** full integration is non-deterministic in the evening window (one test only); product behaviour uses UTC and is correct. **Fix:** use `datetime.now(UTC).date()` in the test (preferred) or freeze/inject the clock; rerun.

---

## 8. What remains to close Phase 4 and release

**Close Phase 4 (delivery → exit):**
1. **P4-4a (highest priority; operational release blocker):** schedule/wire monthly maintenance for costing/serial (job slot or owned cron); give `platform.audit_event`, `platform.outbox_event` (hard-fail from **2027-03-01**), `replenishment.demand_history` (from **2028-01-01**) DEFAULT+maintenance/retention; define C-16/oracle/baseline extended-window policy before running maintenance; add runbook/alerts. Without this, a production deployment breaks within ~2 months.
2. **P4-5a residual decisions:** snapshot-drift tolerance/`409 WORKSHEET_SNAPSHOT_DRIFT` (or amend FS-04 §5.14); approval/SoD or retire the orphaned `inventory.worksheet.approve` scope and align lifecycle wording; LIFO/FIFO costing decision; DB CHECK/trigger if direct-SQL integrity is required (new migration + preflight); `WorksheetLineOut` ownership/uom, `variance_qty` generated, ENTITY-CATALOGUE M-15 and FS-04 error-code/behaviour wording; keep group-average posting guard documented.
3. **P4-3b residual:** remove legacy `source_doc_type`/`source_doc_id` only after a signed deprecation window; owner-approved offline backfill/repair procedure if a dirty DB is ever in scope; retain/decide `QUALITY_HOLD:*` legacy format; posted-link FK/validated-link design if required; registry extension/tenant codes; **wire `tools/provenance_checks.py` into CI/release checks** (separate from the 22 `phase3_checks`).
4. **Residual register:** alias removal window (271 shadowed + 5 compat), idempotency runtime enforcement (14 FS-10 PATCH/DELETE, read-only `POST /costs/reconcile`, optional headers), If-Match/ETag gaps (39 optional; 13 paths lack versioned GET), DTO tightening (830 responses / 292 request bodies), I-05 4 name-drift FKs, full external SDK generator, Phase 1 exit "no duplicate shapes" not met, R-16 target-run.
5. **Docs:** M1 + M2 rebase; add review 17 outcome to PHASE4-STATUS/PLAN, README, STATUS.

**Release (Phase 3 conditions still apply):** commit/PR/full CI (user must explicitly authorize commit; tree remains uncommitted, HEAD `8058075`), PG16 CI run, fresh-rebuild ops run with roles/backup/freeze, external scheduler/observability, product/finance/QA/ops sign-offs. Verdict remains **CONDITIONAL GO for the fresh-rebuild path**, not a merge/release approval; no NetSuite parity, legacy-data, production-copy, load/soak or security-review claim.

---

## 9. Hygiene

- **Only file authored:** this report. No code, contract, schema, manifest, baseline or other verification file was edited by the reviewer. No commit/push; no production DB; `inv-s0-gate` untouched; `inventory-data-model/phase0/audit.before.json` untouched (mtime Dec 23).
- **Container:** `inv-p4b-rev-pg-2026` (and probe DBs) removed after the runs.
- **Workspace:** HEAD `8058075`; `git status --short` count 259 before and after (unchanged); no files under `app/`, `contracts/`, `deployment/`, `inventory-data-model/` other than this report were modified after 23:55 ET.
- **Regenerated by validation commands (expected):** `inventory-data-model/build_model.py` rewrote the four untracked model artifacts (`inventory-data-model.json`, `ENTITY-CATALOGUE.md`, `inventory-erd.mmd`, `physical-coverage.md`) deterministically; `tools/sdk_smoke.py` refreshed `verification/evidence/RESIDUALS/sdk-smoke/*`; `tools/api_residual_report.py` refreshed `verification/evidence/RESIDUALS/api-residuals.json`; `tools/contract_runtime_diff.py` verified the current `contract-runtime-diff.json`. All remain current with head 0042 (`refresh_fk_appendix --check` current, `validate_model` 52/52, `export_runtime_openapi --check` current).
- **Scratch:** `/tmp/p17_*` probes, plugins, logs and JSON outputs only.
