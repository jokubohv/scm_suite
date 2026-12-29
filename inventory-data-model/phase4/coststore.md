# Phase 4 P4-1 — D-07 group-average consolidation (cost store)

**Owner:** `p4-coststore` (task-43) · **Date:** 2026-12-25 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–3 tree, prior head `0040_phase3_closure` → **new head `0041_group_average_consolidation`** (41 revisions).
**Authority:** [`phase4/PHASE4-PLAN.md`](PHASE4-PLAN.md) P4-1; [`phase3/DECISIONS.md`](../phase3/DECISIONS.md) D-07/D-08; `GAP-REMEDIATION-PLAN.md` Phase 4 + D-07/M-20; NetSuite *Group Average Costing*.
**Guardrails:** no commit/push, no production DB; disposable PostgreSQL 17.12 only (`p4-coststore-pg17`, DB `inventory_test`); `inv-s0-gate` untouched. Fresh-rebuild path (SCM data disposable) — the removed mirror is derived state and is **not** data-migrated.

---

## 1. Decision and NetSuite reference

NetSuite reference — **Group Average Costing**:
https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4345703444.html
(linked from Costing Methods, https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2191818.html)

What the Oracle page establishes (reference data only; no NetSuite parity claimed for repo constructs):

* Group Average maintains **one average cost for an item across all locations in a location costing group**:
  total inventory value across group locations ÷ total quantity across locations; the cost is synced/used by
  all locations in the group.
* **Locations** (not items) are assigned to a costing group; a Group Average item not in a costing group
  falls back to Average.
* There is **no separate group-average balance record** in NetSuite — the group average is the item's cost
  at the group locations.

**Decision implemented (D-07 consolidation):** `costing.item_cost` is the one canonical cost store. The
group-average cost object is the `(item, location_costing_group)` `item_cost` row with `location_id IS NULL`
(qty/value are group totals; `avg_cost = qty/value` average shared by all group locations). The repo-only
`costing.group_average_balance` mirror table (no NetSuite record, derived from the item_cost row and refreshed
by the same posting transaction) is removed, together with its writer, drift helper and reconciliation metric.
**API unchanged:** `GET /api/v1/group-average-balances` remains, deriving the same `GroupAverageBalanceOut` /
`GroupAverageBalancePage` DTO from canonical `item_cost` group rows (in-group only, out-of-group AVERAGE
fallback rows excluded; qty/value/avg/watermark/status).

Deliberate repo construct (not a NetSuite record name): `item_cost` group rows and the derived
`/group-average-balances` read; in-transit inclusion remains governed by
`location_costing_group.include_in_transit_value` or tenant setting `costing.group_average.include_in_transit`
(default excluded), including the location-scoped staging cost object for excluded in-transit legs.

---

## 2. What changed

### Application code

| File | Change |
|---|---|
| `app/modules/costing/tables.py` | Removed the `group_average_balance` table (PK, `uq_group_balance`, 2 CHECKs, 3 FKs, 2 indexes/partial index), its `REVISION_0011_TABLES` entry and module imports of it. `REVISION_0011_TABLES` 18→17; `ALL_TABLES` 25→24. Group-average cost object remains `item_cost` (`location_id NULL`, `location_costing_group_id`). |
| `app/modules/costing/repository.py` | Removed `sync_group_average_balance` (upsert writer) and its call in `persist_value_result`; removed `group_average_projection_drift`. Kept derived `list_group_average_balances` (canonical `item_cost` group rows only) and the canonical group `item_cost` write path unchanged. |
| `app/modules/costing/service.py` | `reconciliation()` no longer computes/returns `group_average_drift_count`; `item_cost` vs `cost_ledger_entry` `drift_count` stays. `group_average_balances()` (derived read) unchanged. |
| `app/composition/tenant_configuration.py` | Removed the `"costing.group_average_balance": "true"` currency-change blocker entry (table gone; canonical `costing.item_cost`/`cost_ledger_entry` blockers remain). |
| `app/api/routers/costing/router.py`, `app/api/schemas/costing.py` | **Unchanged** — `GET /api/v1/group-average-balances` and `GroupAverageBalanceOut`/`Page` keep the same path, scope (`COST_READ`), query filters (`item_id`, `group_id`) and DTO fields. |
| `app/migrations/versions/0011_costing.py` | Docstring only (17 tables; no longer compiles the mirror). Fresh rebuilds never create `group_average_balance`. |

### Migration `0041_group_average_consolidation`

File: `app/migrations/versions/0041_group_average_consolidation.py` (`down_revision = "0040_phase3_closure"`).

* **Upgrade** — guarded/idempotent `DROP TABLE IF EXISTS costing.group_average_balance`. `DROP TABLE` removes the
  table's own PK/UQs/2 CHECKs/3 FKs/2 explicit indexes/touch trigger/RLS policies atomically; no other relation
  depends on the table (verified in `pg_depend`/`pg_constraint` before DDL). No data migration:
  `item_cost`, `cost_ledger_entry`, `cost_layer*` and `location_costing_group*` are untouched. On a fresh rebuild
  the table was never created, so the drop is a no-op.
* **Downgrade** — restores the exact pre-0041 0040 shape **empty** (mirror values were derived; not restored):
  same 14 columns/defaults, `pk_group_average_balance`, `uq_group_average_balance_tenant_id_id`, `uq_group_balance`,
  `ck_group_average_balance_ck_group_balance_price`, `ck_group_average_balance_ck_group_balance_status`,
  `fk_group_average_balance_tenant`, `fk_group_balance_group`, `fk_item_item_id`,
  `ix_group_average_balance_group`, `ix_group_balance_noncurrent` (partial `status <> 'CURRENT'`),
  `trg_group_average_balance_touch`, RLS + `tenant_isolation`/`system_tenant_read` policies and (when the role
  exists) `platform_app` grants. Idempotent guards: `CREATE TABLE IF NOT EXISTS`, existence-checked FK adds,
  `CREATE INDEX IF NOT EXISTS`, `DROP TRIGGER/POLICY IF EXISTS` before create, role-existence guard.
* **Re-upgrade** drops the restored empty table again (same guarded drop).

### C-10 / C-17 gates (`tools/phase3_checks.py`)

* Removed `group_average_mirror_vs_canonical` (and its `group_average_balance` SQL). C-10 now has six gating
  components: `balance_value_projection`, `item_cost_vs_cost_ledger_entries`,
  **`group_average_canonical_cost`** (replacement), `group_cost_qty_vs_ledger_balances`,
  `layer_projection_vs_item_cost`, `cost_method_and_group_fallback_grain`.
* `group_average_canonical_cost`: for each canonical group-average `item_cost` row
  (`costing_method='GROUP_AVERAGE' AND location_id IS NULL AND location_costing_group_id IS NOT NULL`) gates
  `avg_cost = value_base / qty_on_hand` at 12 dp (`ROUND_HALF_UP`, the writer's `q12`) when `qty > 0`, and
  `value_base = 0` when `qty = 0` (writer retains the last average at zero qty; DB check also forces zero value).
  Metrics: `canonical_group_cost_objects`, `avg_cost_mismatches`, `zero_qty_value_rows`; samples carry
  `item_cost_id`, qty/value, expected/stored avg and problem code.
* C-17 `ALLOWED_STATES` no longer audits the removed `costing.group_average_balance.status` column.
  C-10/C-17 specs/notes/docstrings updated; the other 20 gates are unchanged.
* C-10 fixtures/tests: `_helpers.seed_costing_fixture` no longer inserts a mirror row; positive fixture asserts
  the canonical component with 1 group object / 0 mismatches. The mirror-drift negative was **replaced** by
  canonical negatives in `test_c10_group_average_canonical_cost_detected`: (a) corrupt canonical
  `item_cost.avg_cost` → only `group_average_canonical_cost` fails with sample (stored 999 vs expected 7), restore
  passes; (b) corrupt canonical group `item_cost.qty_on_hand` 30→31 → `item_cost_vs_cost_ledger_entries`
  qty mismatch and `group_cost_qty_vs_ledger_balances` fail with samples. No weakened/vacuous test.

### Model, oracle, baseline, manifests

| Artifact | Change |
|---|---|
| `tools/phase2_oracle.py` | `EXPECTED_HEAD = "0041_group_average_consolidation"`. |
| `inventory-data-model/phase2/expected-head-catalog.json` | Regenerated from the installed catalog at 0041: **287 tables / 865 FKs / 827 unique-PK / 559 checks / 1258 indexes / 48 + 3 partitions**, head 0041. Diff vs 0040 snapshot: exactly 1 table, 3 FKs, 3 unique/PK, 2 checks, 5 indexes removed, 0 additions. |
| `tools/inventory_baseline.py` | `TARGETS`: `core_tables` 87→86, `metadata_fks` 260→257, `installed_fks` 303→300; `core_partitions` 57, `migration_only_fks` 43 unchanged; docstrings/notes/head updated. |
| `app/tests/unit/tools/test_inventory_baseline.py` | Expected counts/head updated (86 / 257 / 300 / 0041); 43 migration-only unchanged. |
| `design/feature-sets.json`, `design/parallel-plan.json` | Registered `alembic:0041_group_average_consolidation` / `0041_group_average_consolidation` in the FS-00 migration list and plan migration revisions. |
| `design/DATA-MODEL.md` | FS-05 costing 25→24; base-table total 288→287; `group_average_balance` table row marked removed by 0041; G06 list, §17 read-model list, DMX-18 marked retired; new migration row **M25**; totals 287. |
| `design/ARCHITECTURE.md`, `design/FEATURE-SETS.md`, `feature-sets/FS-05.md` | Cost object wording/table lists updated: group-average cost object is the canonical `(item, group)` `item_cost` row; mirror removed by 0041; FS-05 25→24 tables; derived `/group-average-balances` read. |
| `inventory-data-model/build_model.py` | Removed the `GroupAverageBalance` entity + relationship, added `/api/v1/group-average-balances` to `ItemCost` and D-07 resolution note; dropped `GroupAverageBalance` from ERD exclusion/omitted list; fixed `load_core_tables` to keep owning-module attribution (setdefault) and added the 0037 `transfer_order_stage_link` source/attr so the model regenerates cleanly; meta source/head note updated; D-07 recommendation and as-built count note refreshed; removed two unused variables (ruff clean). |
| `inventory-data-model/inventory-data-model.json` (+ regenerated `ENTITY-CATALOGUE.md`, `inventory-erd.mmd`, `physical-coverage.md`) | **51 entities, 69 relationships, 86/86 physical tables, 112-edge FK appendix / 99 entity pairs, 43 migration-only FKs**, `current_head` 0041; `GroupAverageBalance` entity/relationship/coverage row removed; `ItemCost` carries the derived read API; doc pointers updated. ERD still 39 boxes / 55 drawn relations (the removed pair was between two omitted supporting entities; the ERD comment was updated); SVG unchanged and validated. |
| `inventory-data-model/verification/fk_edges.json` | Removed the 2 metadata edges of `group_average_balance` (→Item, →LocationCostingGroup); counts 114→112 edges, 101→99 pairs, metadata 79→77, migration 35; `entity_count` 51, `core_table_count` 86, `metadata_fk_total_all_targets` 257, `installed_fk_total_expected` 300; frozen snapshot note records the P4-1 refresh. The 43 migration-only rows are unchanged. |
| `inventory-data-model/validate_model.py` | Core table expectation 87→86; FK appendix 114/101→112/99; README count tokens 52/87/70→51/86/69; coverage line 86; `core_tables()` owning-module `setdefault`; docstring/head. **51/51 PASS**. |
| `inventory-data-model/README.md`, `INVENTORY-DATA-MODEL.md`, `STATUS.md`, `VALIDATION.md` | Entity/relationship/FK counts refreshed to 51 / 69 / 112 / 99 and 86 tables; `GroupAverageBalance` merged into `ItemCost` wording; head 0041; validation report regenerated. |
| `inventory-data-model/phase0/BASELINE.md` | Added §0b head-0041 refresh with measured before/after counts; `audit.before.json` untouched historical 0032 capture. |
| `inventory-data-model/phase3/{gates,costing,DECISIONS,OPEN-DECISIONS}.md`, `DATA-FLOWS.md` | Short P4-1/0041 addenda noting the mirror removal and canonical `item_cost` group object / derived API; historical phase-3 snapshots remain labelled as such. |

**Not touched:** `PHASE4-PLAN.md` P4-2/reporting files (`phase4/reporting.md`, reporting module/router/schema),
any API DTO/route contract, `phase3/PHASE3-EXIT.md` / `RELEASE-READINESS.md` (phase-3 evidence at 0040),
`inventory-data-model/phase0/audit.before.json`.

---

## 3. Measured counts — before (0040) vs after (0041)

Measured on disposable PostgreSQL 17.12, empty operational tables, dirty `0040 → 0041` upgrade (same catalog as
fresh head; oracle verified equal on a fresh `upgrade head` in `test_installed_oracle_and_metadata_reconciliation_on_fresh_head`).

| Metric | At 0040 | At 0041 | Δ |
|---|---|---|---|
| oracle tables | 288 | **287** | −1 (`costing.group_average_balance`) |
| oracle FKs | 868 | **865** | −3 (`fk_group_average_balance_tenant`, `fk_group_balance_group`, `fk_item_item_id`) |
| oracle unique/PK constraints | 830 | **827** | −3 (`pk_group_average_balance`, `uq_group_average_balance_tenant_id_id`, `uq_group_balance`) |
| oracle CHECK constraints | 561 | **559** | −2 mirror CHECKs |
| oracle indexes | 1263 | **1258** | −5 (2 explicit + 3 constraint-backed) |
| costing partitions / DEFAULT partitions | 48 / 3 | 48 / 3 | 0 |
| baseline `core_tables` | 87 | **86** | −1 |
| baseline `core_partitions` | 57 | 57 | 0 |
| baseline `migration_only_fks` | 43 | 43 | 0 |
| baseline `metadata_fks` | 260 | **257** | −3 |
| baseline `installed_fks` | 303 | **300** | −3 |
| baseline RLS core parents (with / without) | 87 / 0 | **86 / 0** | −1 table; 172 core policies |
| core metadata tables (union) | 288 | **287** | −1 |
| all metadata FK semantics (`_metadata_union`) | 824 | **821** | −3 |
| all metadata unique/PK semantics | 830 | **827** | −3 |
| model entities | 52 | **51** | −1 (`GroupAverageBalance` merged into `ItemCost`) |
| model relationships | 70 | **69** | −1 |
| model physical tables | 87 | **86** | −1 |
| FK appendix edges / pairs | 114 / 101 | **112 / 99** | −2 / −2 |
| validation | 51/51 PASS | **51/51 PASS** | — |

Baseline `--strict` at 0041: **exit 0** — `alembic=match core_tables=86/86 core_partitions=57/57
migration_fks=43/43 installed_fks=300/300`; probes **35 total, 35 ok, 0 unavailable, 0 error, 0 with rows**.
Oracle `--check`: `ORACLE MATCH: 287 tables, 865 FKs, 827 unique/PK, 559 checks, 1258 indexes, 48 costing partitions, 3 default partitions`.
`validate_model.py`: `PASS — 51 / 51 checks passed`; 51 entities, 69 relationships, coverage 86/86, 112/99 FK
appendix, 43 migration-only constraints, runtime API surfaces (97 families) resolve, ERD/SVG match.

**Fresh end-to-end check** (new DB `inventory_p4_final`, `alembic upgrade head` from empty): oracle `--check`
MATCH (287/865/827/559/1258/48/3), baseline `--strict` exit 0 (86/86, 57/57, 43/43, 300/300; 35/35 probes ok),
`tools/phase3_checks.py` exit 0 — **22/22 gates PASS** (0 failures/violations, `not_evaluated=[]`), and
`validate_model.py` PASS 51/51. This is the same state the Phase 3 release check exercised at 0040, now at 0041.

---

## 4. Tests and evidence

All DB tests ran on disposable PostgreSQL 17.12 (`postgres:17-alpine`, `p4-coststore-pg17` on `127.0.0.1:55471`,
`inventory_test` freshly built by `alembic upgrade head`); no production DB, no commit, `inv-s0-gate` untouched.

| Suite / command | Result |
|---|---|
| `python3 -m pytest app/tests/migrations/test_0041_group_average_consolidation.py -q` | **4 passed** — static manifest/head/M25/metadata; fresh head never creates mirror (guarded drop no-op), downgrade restores exact 0040 shape (14 columns, 3 unique/PK, 2 checks, 3 FKs, 5 indexes incl. partial, touch trigger, RLS + 2 policies, grants when role exists), re-upgrade drops; dirty path: 0040-shape DB with mirror row + canonical `item_cost` row → head drops mirror row and preserves canonical `item_cost` (qty 30/value 210/avg 7), downgrade restores empty shape, canonical intact, re-upgrade drops again. |
| `python3 -m pytest app/tests/integration/costing -q` | **31 passed** — includes `test_group_average.py` (in-group arithmetic/shared average, out-of-group AVERAGE fallback, derived read w/ no mirror + filters + watermark, no `group_average_drift_count`, removed writer/drift helpers, in-transit default excluded/staging/receipt and include-when-configured, tenant preference, worksheet prohibition) and `test_costing_api.py` (HTTP `GET /group-average-balances` derived from canonical group `item_cost`, DTO fields, empty filter). |
| `python3 -m pytest app/tests/integration/phase3 -q` | **23 passed** — `test_phase3_gates.py` (20; C-10 canonical positive + new canonical negatives + C-17 without retired mirror rule), `test_real_writer_gate_evidence.py`, `test_real_writer_gate_matrix.py`, `test_worker_reconcile_balances_evidence.py`. |
| `python3 -m pytest app/tests/migrations/test_phase2_exit_gates.py -q` | **2 passed** — fresh `upgrade head` oracle diff vs regenerated snapshot (287/865/827/559/1258), metadata reconciliation (287 tables, 821 metadata FK semantics + 44 migration-only = 865; 827 unique/PK), C-14/C-16 fixtures. |
| `python3 -m pytest app/tests/unit/tools/test_inventory_baseline.py app/tests/unit/tools/test_phase3_checks.py -q` | **99 passed** — baseline targets/model counts at 86/257/300; C-10/C-17 specs, states, read-only guarantees. |
| `python3 -m pytest app/tests/unit/costing app/tests/invariants/test_costing_methods_golden.py app/tests/contracts/test_fs05_provider_contract.py -q` | **28 passed**. |
| `python3 -m pytest app/tests/unit -q` (with `DATABASE_URL=postgresql+asyncpg://…`) | **889 passed, 5 skipped** (environment-dependent skips; total 894 collected) — no costing/tools failures. Without the async DB URL, unrelated pre-existing unit tests fail (the runbook/env issue noted in `RELEASE-READINESS.md`). |
| `python3 -m pytest app/tests/invariants -q` | **135 passed, 1 skipped** (pre-existing platform-role skip). |
| `python3 -m pytest app/tests/migrations -q` | **94 passed** (240.81 s) — includes `test_0041` (4), `test_phase2_exit_gates` (fresh oracle/metadata), 0033/0034 FK preservation at 282 (285 − 3 mirror FKs on the fresh 0011 build), 0035/0036/0037/0038/0039/0040 head-suffix/head assertions at 0041. |
| `python3 -m pytest app/tests/contracts -q` | **153 passed, 5 failed** — all 5 are P4-2 reporting work-in-progress (`FS-15` provider/fragment, reporting builder current, runtime OpenAPI export stale, mounted-skeleton count); the costing contracts (`test_fs05_provider_contract.py`) pass. P4-1 introduces no contract change; lead regenerates contracts/runtime artifact after P4-2. |
| `python3 -m mypy app/modules/costing/repository.py app/modules/costing/service.py app/modules/costing/tables.py app/composition/tenant_configuration.py` | **Success: no issues found in 4 source files** (removing the mirror writer also removed the prior `dict(RowMapping \| None)` mypy error at repository.py). |
| `python3 tools/phase3_checks.py --dsn ... --json` (fresh head 0041, empty data) | **exit 0; 22/22 gates PASS**, 0 gate failures/violations; C-10 shows `group_average_canonical_cost` (0 canonical objects on empty DB) and no mirror component. |
| `python3 tools/phase2_oracle.py --dsn ... --check inventory-data-model/phase2/expected-head-catalog.json` | **exit 0 — ORACLE MATCH** (see §3). |
| `python3 tools/inventory_baseline.py --dsn ... --no-row-counts --strict --output ...` | **exit 0** — 86/86 core, 57/57 partitions, 43/43 migration-only, 300/300 installed; 35/35 probes ok; RLS 86/0. |
| `python3 -m app.migrations.chain_guard --manifest design/feature-sets.json --require-complete` | **OK** — 41 revisions, single linear head 0041. |
| `python3 tools/feature_sets.py validate`; `python3 tools/check_parallel_plan.py` | OK — 16 sets / 116 edges / 21 contracts / 10 waves; plan tasks=22, migrations=41. |
| `python3 inventory-data-model/build_model.py`; `python3 inventory-data-model/validate_model.py --write-report` | build prints 51 entities / 69 relationships / 86 tables / 112 edges; validate **PASS 51/51**. |
| `python3 -m ruff check` (all changed Python files + model tooling) | **All checks passed** (the two pre-existing `build_model.py` unused-variable F841s were removed). |
**Contracts:** P4-1 changes no route, request/response DTO or scope — `GroupAverageBalanceOut`/`Page` and
`GET /api/v1/group-average-balances` are byte-for-byte the same contract surface. No contract builder or generated
contract artifact was edited by this task. (`tools/contract_runtime_diff.py` currently reports the P4-2 reporting
endpoint `/api/v1/reports/stock-ledger-summary` as mounted-not-declared, i.e. P4-2's contract regeneration is
pending with the lead; that is unrelated to P4-1.) The lead regenerates contracts if any diff is needed.
P4-1's own suites are green: costing **31**, phase3 **23**, migration **94**, unit **889 + 5 skipped**,
invariants **135 + 1 skipped**, tooling unit **99**, contract-costing **28 passed**.

---

## 5. Residuals / notes

1. **Fresh-rebuild, no data migration.** Upgrading an existing 0040 DB drops the mirror table and its rows;
   downgrade restores shape only (empty). Mirror values are derived from canonical `item_cost` and are not copied
   back. This is consistent with the Phase 3 exit disposition (SCM data disposable; fresh rebuild authoritative).
2. **No API break.** `GET /api/v1/group-average-balances` remains derived from `item_cost` with the same DTO
   (`id`/`tenant_id`/audit fields remain optional/nullable as before; the derived rows carry item, group,
   qty/value/avg, watermark and status). `GET /api/v1/costs/reconcile` no longer emits the undeclared
   `group_average_drift_count` extra field; the `cost.reconciliation.completed` event schema
   (`checked_positions`, `drift_count`, `as_of`, `additionalProperties: true`) is unchanged.
3. **C-10 scope.** C-10 gates canonical `item_cost`/cost-ledger facts, canonical group `avg_cost` arithmetic,
   group qty vs ledger balances across group locations (in-transit per configured flag), layers and method/grain
   fallback, plus W1 balance value. It does not gate cost_variance/period fields (C-20/C-21) and does not claim
   NetSuite parity. Existing C-10 method-grain behavior for the excluded in-transit staging row
   (`GROUP_AVERAGE` at `(item, location, group)`) is unchanged from Phase 3 — not introduced or altered here.
4. **Model appendix follow-up.** The 43-row migration-only appendix remains the frozen Phase 2 list (unchanged by
   P4-1); full per-edge generation of the 0037 stage-link/holder and 0038 import-batch FKs remains a follow-up.
   The P4-1 model counts (86 tables / 51 entities / 69 relationships / 112 edges / 99 pairs) are measured and
   validated. `build_model.py` now regenerates the JSON/ERD/catalogue/coverage without the prior
   `transfer_order_stage_link` validation gap; its historical as-built gap notes are otherwise left as the
   baseline record.
5. **`fk_edges.json` provenance.** The file was originally a frozen task-6 snapshot; its meta now records the
   P4-1 refresh (2 mirror edges removed, counters and totals updated to 0041 truth). The `migration_only_fks` list
   is untouched.
6. **Phase 3 historical evidence** (`PHASE3-EXIT.md`, `RELEASE-READINESS.md`, `phase3/gates.md` body) remains at
   head 0040; short P4-1 addenda were added where the text would otherwise be read as current. `RELEASE-READINESS`
   was not rewritten.
7. **P4-2 (reporting) is owned by the sibling agent**; no reporting files, `phase4/reporting.md` or reporting
   tests were touched here. `phase4/PHASE4-PLAN.md` was left as the start plan (lead may update status).
