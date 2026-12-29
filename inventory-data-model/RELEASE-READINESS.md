# Phase 3 release readiness — independent verification (task-42)

**Verdict: CONDITIONAL GO — fresh-rebuild path only.** The functional Phase 3 exit evidence
reproduces on an independent disposable Postgres 17: fresh migration to `0040_phase3_closure`,
oracle, baseline `--strict`, 22/22 gates, real-writer/worker evidence, and the suites are green
(except the 7 known pre-existing integration failures). **It is not GO for commit/merge/release
as-is**: the uncommitted tree fails two CI gates (`ruff check app` = 1 error, `mypy app` = 7
errors), nothing is committed, and CI has not run on a commit. Neither is this a NetSuite parity
claim nor a legacy-data claim.

| Field | Value |
|---|---|
| **Verifier** | `release-verifier` (independent, task-42) |
| **Date** | 2026-12-25 (America/New_York) |
| **Repository** | `/Users/jokubo/Documents/hive/scm_suite` |
| **Tree** | `main` @ `8058075e2d874fe2899c1b868fc09b8c79e3ddf7` + uncommitted Phase 0/1/2/3 tree |
| **Alembic head** | `0040_phase3_closure` (40 revisions, single chain `0001`→`0040`) |
| **Database** | disposable `inv-relver-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55470`, DB `inventory_test`, user/password `inventory`/`inventory`; server `17.12`); second fresh DB `inventory_rb_test` for the downgrade/re-upgrade probe; both removed after the run |
| **Hygiene** | no commit/push, no production DB, no `inv-s0-gate` access; only this file written; scratch under `/tmp/relver` |
| **Scope** | fresh-rebuild **release readiness** of the Phase 3 tree: migration, schema/model, gates, real-writer/golden/worker evidence, full suites, static gates, git state, residual honesty |
| **Not covered** | NetSuite parity; legacy data remediation; production deploy/backup/freeze; load/performance/HA/DR; UAT with real users; a Postgres 16 run (CI uses 16, this verification used 17) |

---

## 1. Verdict and conditions

**Functional fresh-rebuild readiness is verified green** on a clean head-0040 database:
`alembic upgrade head` → `0040_phase3_closure`; oracle 288/868/830/561/1263; baseline `--strict`
35/35 probes; `tools/phase3_checks.py` 22/22 PASS with `not_evaluated=[]` and read-only enforced;
`app/tests/integration/phase3` 23 passed (clean fixture, real-writer serial-only/lot/TO/import
tenants and WIP/cost-version tenants at 22/22, C-06 genuine over-commit negative, real worker CLI
evidence); migrations 90, contracts 158, unit 894, integration 556 passed / 7 known pre-existing
failed, remaining testpaths 213 passed / 1 environment skip; contracts lint/generate/export/diff
and plan/model/chain checks green.

**What makes it CONDITIONAL, not GO:** two CI gates that are part of the repository's own
`Makefile` (`lint`, `typecheck`, `gates`) and `.github/workflows/ci.yml` are **red on the
uncommitted tree** and both are **green at clean HEAD `8058075`** — so they are introduced by this
tree. Plus the tree is entirely uncommitted (187 `git status --short` entries / 2,846 untracked
files), no PR/CI run exists, and no production DB/baseline/freeze/sign-off exists.

### Conditions (close before commit → merge → release)

| # | Condition | Evidence / owner |
|---|---|---|
| **C1** | **Fix lint.** `ruff check app` exits 1: `I001` unsorted/unformatted import block at `app/tests/integration/phase3/test_real_writer_gate_evidence.py:113:9` (new untracked test). Clean HEAD: `All checks passed!` | `ruff 0.12.11`; Makefile `lint: ruff check app`, CI step `Lint` → owner: Phase 3 coder/release manager; re-run `ruff check app` |
| **C2** | **Fix type check.** `mypy app` exits 1: **7 errors in 4 files** — `app/modules/counts/engine.py:571` (`None * Decimal`), `app/modules/costing/repository.py:763` (`dict(RowMapping | None)`), `app/modules/costing/service.py:1185` (`UUID` vs `str | None`), `app/modules/counts/service.py:620, 622, 887, 888` (`list[dict]` vs `list[Mapping]`). Clean HEAD: `Success: no issues found in 281 source files` | `mypy 1.19.1`; Makefile `typecheck: mypy app`, CI step `Type check` → owner: Phase 3 coder; re-run `mypy app` |
| **C3** | **Commit / PR / CI prerequisite — user must explicitly ask for commit.** Nothing is committed (`git HEAD` = `8058075`); the tree has **187 entries = 125 modified + 62 untracked entries, 2,846 untracked files**. Essential new files are untracked: migrations `0033`–`0040`, `tools/{phase3_checks,phase2_oracle,inventory_baseline,ensure_partitions}.py`, `app/contracts/*/build_from_app.py`, `app/tests/integration/phase3/`, and the whole `inventory-data-model/` tree (incl. this report). Stage deliberately: **do not `git add -A`** — `web/` is untracked build output (`web/.next` 2,667 files, `web/tsconfig.tsbuildinfo`, `web/test-results`, `web/playwright-report`); 176 non-web untracked files include the real deliverables. Then open a PR and let full CI (lint, mypy, migrate, `pytest -q`, compose config, contract lint) run on the commit | `git status --short` before/after this verification = 187 entries; `git ls-files --others --exclude-standard` = 2,846; owner: release manager + user (commit authorization) |
| **C4** | **Run/review on the committed SHA and target Postgres 16.** This report verifies the uncommitted tree on Postgres **17.12**; CI uses `postgres:16-alpine` and `deployment/HEADLESS-READINESS.md` names PostgreSQL 16. Re-run at least migrate → oracle → baseline → 22 gates → `phase3` on the committed SHA, and let CI exercise PG16 | owner: release manager/QA |
| **C5** | **Production prerequisites + sign-off.** No production DB/backup/freeze exists; see §5 (backup/fresh-rebuild/rollback), §6 (owners) and §7 (monitoring/known issues). Fresh-rebuild path is the only approved path; verify the deploy runbook and sign-offs before any production change | owner: ops/DBA + product/finance/QA sign-off |

**Documentation defect found (fix in runbook now, correct later):** `PHASE3-EXIT.md` §2 exports
`DATABASE_URL='postgresql://…'` (sync psycopg2). With that value the app/test settings load
psycopg2 and **8 unit tests fail** with `sqlalchemy.exc.InvalidRequestError: The asyncio extension
requires an async driver to be used. The loaded 'psycopg2' is not async.` Use
`postgresql+asyncpg://…` for `DATABASE_URL` (and `TEST_DATABASE_URL`, `ALEMBIC_DATABASE_URL`) and
plain `postgresql://…` only for `PHASE3_CHECKS_TEST_DSN`, `INVENTORY_BASELINE_TEST_DSN` and the
baseline tool's `--dsn`. With that corrected environment the recorded counts in PHASE3-EXIT
reproduce (see §3). The exit's other recorded counts/claims reproduce; see §8 for the residual
honesty review.

**Status of the exit claim:** `PHASE3-EXIT.md` ("Phase 3 is CLOSED on the approved fresh-rebuild
path") is **honest about scope and residuals** and its functional evidence is independently
reproduced. It does **not** claim a committed tree or green CI, and the tree is not merge-ready
until C1–C3 are closed. Verdict for the **fresh-rebuild path: CONDITIONAL GO**; verdict for
**merge/release as-is: not GO**.

---

## 2. Environment

```bash
export ENV=test TEST_DB_PROFILE=url
export TEST_DATABASE_URL='postgresql+asyncpg://inventory:inventory@127.0.0.1:55470/inventory_test'
export DATABASE_URL='postgresql+asyncpg://inventory:inventory@127.0.0.1:55470/inventory_test'
export ALEMBIC_DATABASE_URL='postgresql+asyncpg://inventory:inventory@127.0.0.1:55470/inventory_test'
export PHASE3_CHECKS_TEST_DSN='postgresql://inventory:inventory@127.0.0.1:55470/inventory_test'
export INVENTORY_BASELINE_TEST_DSN='postgresql://inventory:inventory@127.0.0.1:55470/inventory_test'
```

* Container: `docker run -d --name inv-relver-pg-2026 -e POSTGRES_USER=inventory -e POSTGRES_PASSWORD=inventory -e POSTGRES_DB=inventory_test -p 127.0.0.1:55470:5432 postgres:17-alpine` → `pg_isready` accepting; `SELECT version()` = PostgreSQL 17.12.
* The DB was freshly created by the container; all verification used only this disposable DB or temporary DBs created/dropped by the committed tests. Second DB `inventory_rb_test` was created for the migration round-trip.
* `DATABASE_URL` must be `postgresql+asyncpg://…` for the app/unit/contracts suites (see §1 note). `tools/inventory_baseline.py` needs `--dsn postgresql://…` (or a sync `DATABASE_URL`) — I used `--dsn` with the async `DATABASE_URL` set.
* No Redis was configured in this run (`REDIS_URL` unset); the 7 integration failures are not Redis-dependent (see §4). `inv-s0-gate` was never touched.
* `alembic` commands used `ALEMBIC_DATABASE_URL` (asyncpg); `python3` is 3.12.4, `pytest` 9.2.0 with xdist, `ruff` 0.12.11, `mypy` 1.19.1.

---

## 3. Evidence (exact commands and results)

All commands run from the repository root with the §2 environment unless noted. `pytest -q`
without `-o addopts=…` would inherit the repo default `-q -n auto --dist loadfile`; I used explicit
`-o addopts=''` (sequential) or `-o addopts='-n 4 --dist loadfile -q'` (parallel) as stated.

### 3.1 Schema, model, gates

| Check | Command | Result |
|---|---|---|
| Fresh migration to head | `python3 -m alembic upgrade head` → `python3 -m alembic current` | **exit 0**; final line `Running upgrade 0039_serial_projection_writers -> 0040_phase3_closure`; current **`0040_phase3_closure (head)`** |
| Oracle | `python3 tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH**: 288 tables, 868 FKs, 830 unique/PK, **561 checks**, **1263 indexes**, 48 costing partitions, 3 default partitions |
| Baseline `--strict` (clean fresh DB) | `python3 tools/inventory_baseline.py --dsn 'postgresql://inventory:inventory@127.0.0.1:55470/inventory_test' --no-row-counts --strict --output /tmp/relver/baseline2.json` | **exit 0**; `alembic=match core_tables=87/87 core_partitions=57/57 migration_fks=43/43 installed_fks=303/303`; **probes 35 total, 35 ok, 0 unavailable, 0 error, 0 with rows**; RLS core parents 87 with / 0 without, 174 core policies; 574 policies all-schema |
| 22-gate runner (fresh 0040, no tenant) | `python3 tools/phase3_checks.py --dsn 'postgresql://inventory:inventory@127.0.0.1:55470/inventory_test' --json` | **exit 0**; `selected=22 gates=22 gates_passed=22 gates_failed=0 gate_failures=[] gate_violations=0 report_only=0 all_selected_gates_pass=true`; `not_evaluated=[]`; `read_only.enforced=true`, `observed_transaction_read_only=on`, `writes_issued=false`; database server 17.12 |
| Migration round-trip (rollback probe) | on fresh `inventory_rb_test`: `alembic upgrade head` → `alembic downgrade 0039_serial_projection_writers` → `alembic upgrade head` → oracle `--check` → `phase3_checks --dsn …/inventory_rb_test --json` | **exit 0** at each step; `0040` → **`0039_serial_projection_writers`** → **`0040_phase3_closure`**; oracle MATCH (same counts); gates **22/22**, `not_evaluated=[]` |
| Model pack | `python3 inventory-data-model/validate_model.py` | **PASS — 51 / 51 checks, 0 failed**; coverage 87/87 physical core tables mapped exactly once |
| Chain guard | `python3 -m app.migrations.chain_guard` | **RESULT: OK** — 40 revisions `0001_platform_core` … `0040_phase3_closure` |
| Parallel plan / feature sets / plan gates | `python3 tools/check_parallel_plan.py`; `python3 tools/check_parallel_plan.py --s0`; `python3 tools/feature_sets.py validate`; `python3 tools/feature_sets.py permissions`; `python3 tools/feature_sets.py coverage`; `python3 tools/render_plan_tables.py --check` | OK: tasks=22, migrations=40, fs_cards=15, sets 16/16; `S0 execution-ready: YES`; 16 sets, 116 dependency edges, 21 contracts, 10 waves, **warnings 0**; permissions 16 specs/793 rows/0 unknown (67 unreferenced warnings reported); coverage totals consistent; render check exit 0 |
| Compose config | `docker compose config -q` | exit 0 |

**Clean-DB caveat (observed, not a regression):** the same `--strict` baseline re-run on
`inventory_test` **after** the full integration suite exited 1 with `probes with rows: PRJ-03`
(3 rows: `inventory_balance` with `qty_on_hand <> 0 AND value_base = 0`). All 3 rows belong to
leftover `Ledger Test Tenant` fixtures created by `app/tests/integration/inventory_ledger/conftest.py`
(inserted directly as test tenant data; the suite does not clean them up). PRJ-03 is an
observational "unowned projections" probe. **Run baseline on a freshly migrated, unwritten DB
(the deployment path), not on a DB that a test suite has already used.** 35/35 with zero rows
holds for the clean head-0040 database.

### 3.2 Contracts

| Check | Command | Result |
|---|---|---|
| 17 fragment builders fresh | for each `app/contracts/*/build_from_app.py`: `python3 <file> --check` | **17/17 exit 0** (all fragments fresh) |
| Contract generation fresh | `python3 -m app.contracts.cli generate --check` | **exit 0**; `written: []`, no stale/missing |
| Runtime OpenAPI artifact | `python3 tools/export_runtime_openapi.py --check` | **exit 0**; `runtime OpenAPI artifact is current: deployment/runtime.openapi.json` |
| Contract lint | `python3 -m app.contracts.cli lint` | **PASS — errors=0 warnings=0**; `feature_sets=16 contracts=21 fragments=16 operations=1273 paths=994 event_schemas=159 plan=1.5.0` |
| Contract ↔ runtime diff | `python3 tools/contract_runtime_diff.py` | **ok: true**; live 1262 ops, aggregate 1273, 11 declared-not-mounted, 0 implemented-declared-not-mounted, 0 mounted-not-declared, 11 contract-first skeletons |
| Builders' entry module present | `app/contracts/mounted_builders.py` | present (untracked — must be committed; see C3) |

Note: `contract_runtime_diff.py` rewrites `verification/evidence/RESIDUALS/contract-runtime-diff.json`
(same content as the already-modified tree: 1262/1273); `git status --short` count stayed 187.

### 3.3 Suites

| Suite | Command | Result |
|---|---|---|
| Migrations (`app/tests/migrations`) | `python3 -m pytest app/tests/migrations -o addopts='' -q -p no:cacheprovider` | **90 passed** (239.25 s), 0 failed/skipped — includes `test_0040_phase3_closure.py` (fresh retirements + trigger install, append-only/UPDATE/DELETE blocked → audited override → `platform.audit_event`, POSTED→REVERSED allowlist, cost_variance OPEN→CLOSED, TO guard, downgrade/re-upgrade) |
| Contracts + unit | `python3 -m pytest app/tests/contracts app/tests/unit -o addopts='-n 4 --dist loadfile -q' -p no:cacheprovider` | **exit 0**; 1052 collected = **158 contracts + 894 unit, all passed** (no skips) |
| Phase 3 targeted | `python3 -m pytest app/tests/integration/phase3 -o addopts='' -q -p no:cacheprovider` | **23 passed** (56.88 s) |
| Full integration | `python3 -m pytest app/tests/integration -o addopts='-n 4 --dist loadfile -q' -p no:cacheprovider` | **556 passed, 7 failed** (563 collected, 0 skipped; 178.50 s) — exactly the 7 known pre-existing failures (§4.1); no `CONFIGURATION_BUSY` flake this run |
| Remaining CI testpaths | `python3 -m pytest app/tests/invariants app/tests/security app/tests/concurrency app/migrations/tests app/seed/tests -o addopts='-n 4 --dist loadfile -q' -p no:cacheprovider` | **213 passed, 1 skipped** (26.38 s); skip = `app/tests/invariants/test_append_only_privileges.py:194` — runtime DB roles (`platform_app`/`platform_auth`/`finance_adapter`) not bootstrapped in this environment (pre-existing environment skip) |
| **CI testpaths total** | directory runs above (not one monolithic `pytest -q` invocation) | **1919 collected → 1911 passed, 7 failed (known), 1 skipped** |

Environment note: my first contracts+unit attempt used `DATABASE_URL=postgresql://…` (sync, as
written in PHASE3-EXIT §2) and failed **8 unit tests** with the psycopg2/async error quoted in §1;
rerunning with `DATABASE_URL=postgresql+asyncpg://…` gave **1052/1052 passed, exit 0**. No code or
test change was made; this is a runbook/environment issue.

### 3.4 Golden / UAT-equivalent flows (committed real-writer tests)

`app/tests/integration/phase3` (23 passed) carries the independent-flow evidence; the full
integration suite also runs counts/TO/imports/costing/reversal/immutability domain suites.

| Flow | Committed evidence (all passed) |
|---|---|
| Clean fixture 22/22 + gate negatives | `test_phase3_gates.py` (20 tests): clean-fixture all-gates PASS; C-02b zero-value-line negative; C-05 lot master/retirement; C-06 key-level over-commit negative with non-empty samples; C-10 balance-value corruption negative; C-11 corruption probe; C-20 cost-variance period + period-shifted negatives; etc. |
| Serial-only, lot, transfer-order, import tenants — **real API writers** → full 22/22 | `test_real_writer_gate_matrix.py`: 4 tenants driven through mounted API routers + real writers; each asserts `selected==22`, `gates_passed==22`; serial/lot assert C-06 policy 0 over-committed positions |
| WIP (receipt → WO release → issue → complete → close → T-19) and cost-version (category → standard item → on-hand → V1/V2 activation → T-24) — real writers → full 22/22 | `test_real_writer_gate_evidence.py`: C-19 PASS with `close_txns_checked >= 1`; C-21 PASS with `versions_checked >= 2`, `active_versions == 1`, `superseded_versions >= 1`, `revaluations_checked >= 1`, `standard_cost_revalued_events >= 2`; WIP tenant full 22/22 (cost-version tenant's initial `item_cost` + matching IN cost-ledger entry are seeded; versions/T-24 are real writers — stated in the test/exit) |
| Worker `ledger.reconcile_balances` — real CLI on rebuilt DB | `test_worker_reconcile_balances_evidence.py`: fresh temp DB → `alembic upgrade head` → seed clean fixture → runs `sys.executable -m app.worker --job ledger.reconcile_balances --tenant <uuid>` as a subprocess; asserts exit 0, `status == "succeeded"`, `balances >= 5`, `detail_balance_mismatch == 0`, `missing_balances == 0`, `mismatched_balances == 0`, `negative_balances == 0`, `availability_mismatch == 0`, `over_committed_balances >= 1` (COMPLETE over-commit fixture), no `error` |
| Receive / transfer / count / adjust / import / cost / WIP / reversal / immutability | Covered across `app/tests/integration/{phase3,inventory_ledger,costing,counts,manufacturing,procurement,traceability,reporting,invariants}`: e.g. `test_counts_phase3.py`, `test_transfer_order_flow.py`, `test_imports_posting.py`, `test_cost_versions.py`, `test_group_average.py`, `test_value_documents.py`, `test_commitments_allocation.py`, `test_detail_value_allocation.py`, `test_fiscal_period_gate.py`, `test_phase3_c06_c07_c09_c18.py`, `test_wip_close_c19.py`, `test_wip_close_real_ledger.py`, `test_0040_phase3_closure.py` (W4 guards), `test_serial_projection_writers.py`, plus existing reversal suites. All pass except the pre-existing reporting ATB failure. |

**No fake-POSTED:** C-11 (posted links) and C-12 (imports: POSTED row → real batch-linked T-07 →
POSTED IMPORT adjustment → row) pass on the fresh DB, clean fixture and the import real-writer
tenant (22/22 in `test_real_writer_gate_matrix`). Imports reset is covered by N1/N2/N3 tests
(`test_imports_posting.py`); C-12's "non-posted rows never carry a transaction" and real-T-07
rules are gated. Reviews 12/13/14 also found no fake-POSTED path; I found none. No POSTED row
without a real `inventory_transaction` is silently accepted by the gates.

**No test weakening found in this pass:** `git diff` on tracked tests removes 16 assert lines and
adds 133; the removed expectations correspond to intentional behaviour/schema changes (e.g.
consigned counts now POST T-23 per D-15; head allow-lists gain `0033`–`0040`; ledger route count
74→75 for the M-14 stage-link read; cost-version activation supersedes instead of raising; WIP
close assertion refactor; ledger job result-key set). No removed `pytest.mark.skip`/`xfail`/`skipif`
lines. New skip guards are only DB-unavailable/role guards (`_helpers.py`, `conftest.py`,
`test_0033`/`test_0034`, `phase2_fixtures.py`, baseline unit tests). New tests increased counts;
`test_0040_phase3_closure.py` checks the actual compiled constraint name and dedicated C-10/C-06
negatives exist. I did not diff every assertion, but no sign of a hidden failure was found.

---

## 4. Static gates, git state, and findings

### 4.1 Known pre-existing integration failures (7) — reproduced exactly

All 7 are outside Phase 3 scope and unchanged from reviews 11a/12/13/14a; 6 are 400-vs-422
validation-expectation mismatches and 1 is an outbox partition miss.

| # | Test | Failure |
|---|---|---|
| 1 | `platform_admin/test_platform_admin_api.py::test_create_validation_and_currency_rules` | `assert 400 == 422` |
| 2 | `platform_boundary/test_finance_reference.py::test_internal_exchange_rate_upsert_idempotency_and_rejections` | `assert 400 == 422` |
| 3 | `platform_boundary/test_finance_reference.py::test_internal_exchange_rate_upsert_updates_existing_natural_key` | `assert 400 == 422` |
| 4 | `platform_boundary/test_outbox_jobs.py::test_outbox_replay_dry_run_and_actual` | `assert 400 == 422` |
| 5 | `platform_boundary/test_outbox_jobs.py::test_job_run_enqueue_dedupe_and_validation` | `assert 400 == 422` |
| 6 | `platform_artifacts/test_attachments_api.py::test_attachment_validation_errors_are_problem_json` | `assert 400 == 422` |
| 7 | `reporting/test_available_to_build_passthrough.py::test_v21_projects_latest_fs09_atb_event` | `CheckViolationError: no partition of relation "outbox_event" found for row` (occurred_at 2026-10-22) |

`platform_config::test_unposted_cost_configuration_blocks_change` / `CONFIGURATION_BUSY` is a
known xdist concurrency flake recorded in the prior reviews; **it did not occur** in my `-n 4`
run (both platform_config tests passed). I did not reproduce that flake standalone (not needed).

### 4.2 CI gates — **red on the uncommitted tree, green at clean HEAD**

| Gate | Command | Current tree | Clean HEAD `8058075` (temp worktree, removed) |
|---|---|---|---|
| Lint | `ruff check app` | **exit 1 — 1 error** (`I001` at `app/tests/integration/phase3/test_real_writer_gate_evidence.py:113:9`; auto-fixable) | `All checks passed!` (exit 0) |
| Types | `mypy app` | **exit 1 — 7 errors in 4 files** (listed in C2) | `Success: no issues found in 281 source files` (exit 0) |
| Plan gates | see §3.1 | exit 0 | n/a |
| Compose config | `docker compose config -q` | exit 0 | n/a |
| Tests | see §3.3 | 1911 passed / 7 known failed / 1 env skip | n/a |
| Contract lint | see §3.2 | PASS 0/0 | n/a |

`tools/` is **not** part of the repo lint gate (`Makefile`/CI run `ruff check app` only);
`ruff check tools` reports 218 findings on the untracked/legacy tooling and is informational here,
not a CI failure.

### 4.3 Git state

* `git rev-parse HEAD` = `8058075e2d874fe2899c1b868fc09b8c79e3ddf7`; branch `main`; HEAD commit
  `8058075` (2026-10-29) — no commit/push was made.
* `git status --short` = **187 entries** before and after this verification: **125 modified (` M`)
  + 62 untracked (`??`) entries**. Untracked files on disk = **2,846**, of which **2,670 are
  `web/` build output** (2,667 `web/.next`, `tsconfig.tsbuildinfo`, `test-results`,
  `playwright-report`); 176 are non-web (deliverables). `web/` is entirely untracked and not
  ignored by `.gitignore` (`node_modules/` is ignored) — **never `git add -A`; clean/exclude build
  artifacts before commit.**
* Essential new deliverables currently untracked: migrations `0033`–`0040`,
  `tools/{phase3_checks,phase2_oracle,inventory_baseline,ensure_partitions}.py`,
  `app/contracts/{mounted_builders.py,*/build_from_app.py}`, `app/core/{pagination,posting_freeze}.py`,
  `app/modules/costing/methods.py`, `app/modules/traceability_numbered/serial_c08.py`,
  50 `app/tests/**` files (incl. `app/tests/integration/phase3/`), the `inventory-data-model/`
  tree (docs, model pack, verification records) and `inventory-data-model/RELEASE-READINESS.md`.
* Modified tracked files include `app/modules/inventory_ledger/documents.py` (+2294 lines),
  `app/modules/manufacturing/service.py` (+1188), costing service, contracts (huge generated
  OpenAPI files: `contracts/openapi/openapi.{json,yaml}`, fragments, `deployment/runtime.openapi.json`),
  `deployment/HEADLESS-READINESS.md`, `app/api/**`, etc. Diffstat: 125 files, +1,067,803 / −372,170
  lines (dominated by generated contract files).
* Only this report was added by me. `verification/evidence/RESIDUALS/contract-runtime-diff.json`
  was refreshed by its own tool with identical content to the existing modified tree.

---

## 5. Release checklist (fresh-rebuild path)

Legend: ✅ verified in this pass (disposable PG17) · ⚠ condition / not yet done · ⛔ blocker as-is.

### 5.1 Code state & commit
- ⛔ **CI is red** until C1 (`ruff`) and C2 (`mypy`) are fixed.
- ⚠ **Nothing committed; user must explicitly ask for commit.** 187 entries, 2,846 untracked
  files; stage source/migrations/tools/tests/contracts/docs deliberately; exclude `web/.next`,
  `web/tsconfig.tsbuildinfo`, `web/test-results`, `web/playwright-report` (and verify no other
  build artifacts).
- ⚠ After commit: open PR → require CI on the commit (lint, mypy, migrate, `pytest -q` on
  postgres:16, compose config, contract lint). Re-run this evidence on the committed SHA.
- ⚠ Independent review of the final commit/PR (reviews 13/14/14a and this task verified the
  uncommitted tree; a commit can change content).
- ✅ Clean HEAD `8058075` is lint/type-clean (so the tree's red gates are new, not inherited).

### 5.2 Fresh DB provisioning
- ⚠ Provision a **new** Postgres instance (CI/PG16 target; verified on PG17.12 here); do not
  upgrade a legacy/copied production database — **W2 fresh-rebuild-only**.
- ⚠ Create login roles and `platform_app`, `platform_auth`, `finance_adapter` before migrations;
  connect the app as a scoped non-superuser login (HEADLESS-READINESS §4.3). My runs used the
  `inventory` superuser; the role-dependent invariant test was skipped (`test_append_only_privileges.py`,
  runtime roles not bootstrapped). **Run it with roles bootstrapped before prod.**
- ✅ Fresh `alembic upgrade head` from empty → `0040_phase3_closure` (40 revisions, one chain).
- ✅ Migration is a pre-deploy job; `/readyz` checks migration head (do not auto-migrate per replica).
- ⚠ RLS: baseline shows core parents 87 with RLS / 0 without, 174 core policies; app role grants
  are not verified here (see role bootstrap).
- ⚠ **R-11 idempotency guard role grant (added 2026-12-28):** the shared route guard uses
  `platform.idempotency_key` and may `DELETE` a reservation when a handler returns an error
  response. Migration 0003's grant helper gives `platform_app` only `SELECT, INSERT, UPDATE`.
  Run `deployment/deploy-app.sh` (or `GRANT SELECT, INSERT, UPDATE, DELETE ON
  platform.idempotency_key TO platform_app`) after roles exist and before enabling the guard —
  on existing environments **and** fresh rebuilds. Without `DELETE`, an error response can fail
  to release its idempotency reservation.

### 5.3 Migration to 0040
- ✅ Fresh: `alembic upgrade head` → `0040` (exit 0).
- ✅ Rollback round-trip on fresh DB: `0040 → downgrade 0039_serial_projection_writers → upgrade head`
  → `0040`; oracle MATCH; 22/22 gates; migration suite covers downgrade/re-upgrade and triggers.
- ⛔/⚠ **0040 was amended in place (no 0041).** Any environment that already ran the
  pre-amendment 0040 must **fresh rebuild or `alembic downgrade 0039_serial_projection_writers` →
  `alembic upgrade head`**; no such environment exists in this task (disposable DBs only). This is
  documented in OPEN-DECISIONS §8a and 14a but not in PHASE3-EXIT §4 — put it in the deploy runbook.
- ⚠ **0040 drops seven retired placeholder columns irreversibly on a dirty 0039 DB; downgrade
  restores shapes, not values** (M5). No preflight/count for the drops. Fresh rebuild is the
  supported path (SCM data disposable, user waived copy). Do not run on a legacy copy.
- ⚠ Take a backup before any migration/downgrade in a real environment (none taken here; no prod DB).

### 5.4 Oracle / baseline / 22 gates
- ✅ `phase2_oracle.py --check` → ORACLE MATCH (288 tables / 868 FKs / 830 unique-PK / 561 checks / 1263 indexes / 48+3 partitions).
- ✅ `inventory_baseline.py --dsn … --no-row-counts --strict` on a **clean freshly migrated DB** →
  exit 0; 87/87 tables, 57/57 partitions, 43/43 migration FKs, 303/303 installed FKs, 35/35 probes
  ok, RLS 87/0. *(Run before test suites; the integration suite leaves 3 `Ledger Test Tenant`
  balances that make PRJ-03 flag on a reused DB — see §3.1.)*
- ✅ `tools/phase3_checks.py --dsn … --json` → 22/22 PASS, `not_evaluated=[]`, read-only enforced
  (fresh DB and post-round-trip). Run it after seeding/real-writer data for the tenant-level
  evidence (committed tests do this for the clean fixture and real-writer tenants).
- ✅ `validate_model.py` 51/51; `chain_guard` OK 40; parallel plan tasks=22/migrations=40;
  `feature_sets validate` 16/0 warnings; permissions/coverage/render/S0 pass.
- ⚠ Model tooling residual: `build_model.py` (86-table literals, frozen Phase-2 FK appendix,
  `cross_entity_edges=114`) not regenerated; its own `validate()` still reports the known
  `transfer_order_stage_link` gap. `validate_model.py` + oracle + baseline at 0040 are
  authoritative. Dev-tool follow-up, not runtime/schema.

### 5.5 Worker / scheduler
- ✅ **Real worker CLI observed** on a rebuilt DB: committed
  `test_worker_reconcile_balances_evidence.py` runs `python -m app.worker --job
  ledger.reconcile_balances --tenant <uuid>` against a fresh head-0040 temp DB + clean fixture and
  asserts success, non-vacuous balances, zero mismatch/negative metrics and the policy over-commit
  signal (`over_committed_balances >= 1` on the COMPLETE fixture). Worker unit test and F3
  policy-aware over-commit test pass.
- ✅ Seeded cron metadata: `ledger.reconcile_balances` = `15 2 * * *`, timeout 1800s (migration 0008).
- ⚠ **No in-process scheduler was added** — an external scheduler/RQ cron must enqueue each due
  job and dispatch the worker CLI; without it scheduled jobs do not run. 10 job no-ops remain (11 at 0040; P4-4a added real partition-maintenance handlers)
  external/payload-driven (HEADLESS-READINESS §4.5/§5). This is a deployment prerequisite, not
  solver-verified here.
- ⚠ `availability_mismatch` is a generated-column schema invariant (always 0 on a healthy DB);
  `over_committed_balances` (key-level) is the real signal. Alert on worker failures/timeouts and
  reconcile-job `over_committed_balances` / `negative_balances` / mismatch metrics.

### 5.6 UAT / golden flows
- ✅ Committed real-writer evidence covers: T-01 receipt, T-07 adjustment/import posting, transfers
  (TO approve/fulfil/receive/close), counts (snapshot/approval/T-20/T-23/consigned), costing
  (FIFO/AVERAGE/GROUP_AVERAGE/STANDARD/SPECIFIC/LOT, value docs T-24..T-27, landed true-up T-06,
  group-average), WIP close/T-19, cost versions/T-24, serial projections, commitments/allocations,
  fiscal-period gating, reversal/immutability; 22/22 gates on real-writer tenants (§3.4).
- ⚠ **No human UAT with real users or production-like data** was performed. Before go-live:
  product/QA walk the golden flows (`PHASE3-STATUS.md`, `counts.md`, `transfers-commitments.md`,
  `costing.md`, `manufacturing.md`, `imports.md`) against a fresh staging DB; finance validates
  valuation/period behaviour and W5 exceptions.

### 5.7 Backup / fresh-rebuild / rollback
- ⚠ **No backup, baseline snapshot, or change-freeze was taken** (no production DB; out of scope).
  The user/ops must schedule a backup/freeze window.
- ✅ **Fresh rebuild is the supported path** (W2): `alembic upgrade head` on an empty DB → `0040`;
  restore = rebuild from migrations + seed (`app.seed.cli`/`app.seed.backfill` per HEADLESS);
  no legacy data remediation or `audit.after` claim.
- ✅ **Rollback tested on disposable DB:** downgrade `0040`→`0039`→ re-upgrade `0040`; oracle +
  22/22 gates after. Note downgrade restores column/trigger shapes, **not** values dropped by 0040;
  and because 0040 was amended in place, a pre-amendment 0040 DB is not equivalent → rebuild or
  downgrade-to-0039-and-re-upgrade.
- ⚠ Rehearse the full rollback/rebuild with the production role/bootstrap and real scheduler
  before the change window; this was not done.
- ⚠ After deploy: verify `/readyz` (DB + migration head + Redis), run the baseline/gates against
  the new DB before opening traffic, and keep the pre-change backup until sign-off.

### 5.8 Monitoring / known issues
- ⚠ Observability is **not turnkey**: no Prometheus `/metrics`; add alerting for `/readyz`, outbox
  depth, worker failures, reconcile-job metrics, DB/Redis saturation, worker/relay liveness
  (HEADLESS-READINESS §4.6; §5 known limitations). Scheduler and outbox relay must run.
- ⚠ Known limitations to carry into release notes: 7 pre-existing unrelated integration failures
  (§4.1); W5 report-only exceptions (§6); W4 family scope; external scheduler; D-13 reporting
  follow-up; 11 contract-first skeleton ops not mounted (use runtime OpenAPI), 3 owner-blocked
  events with no producer, no FS-04 partition for large ledgers, 8 hidden admin alias routes
  undocumented in the runtime artifact, 10 job no-ops (HEADLESS-READINESS §5).
- ⚠ CI-red conditions C1/C2 are release blockers not yet reflected in PHASE3-EXIT.

---

## 6. Known issues / residuals (accepted or open) — do not overclaim

Reproduced/consistent with `PHASE3-EXIT.md` §4 and `OPEN-DECISIONS.md`:

1. **Fresh-rebuild-only / no legacy data (W2):** no production copy, no legacy backfill, no
   `audit.after`; legacy 0013 serial history not rewritten; legacy C-02b zeros, NULL fiscal
   periods, NULL document numbers remain flagged/report-only on a copied DB (fresh rebuild = 0);
   0040's seven dropped-column values are irreversibly lost on a dirty 0039 upgrade; downgrade
   restores shapes not values. **Not a legacy-data claim.**
2. **W5 accepted gate exceptions:** C-02b pre-cutover legacy all-zero rows; C-04 unbinned
   remainder; C-15 null/blank legacy document numbers (M-05 backfill not performed); C-20
   non-OPEN period refs and unposted landed-cost NULL periods; C-21 unpublished events; C-19
   target-only events; C-14/C-16 catalog-only coverage; C-09/C-13 informational metrics; C-17
   declared extension states. Over-commit without backorder is now gated at the stock key
   (B1 fix verified); cost-variance period and cost-entry `period_shifted` are gated.
3. **W4 scope / M6:** posted immutability covers append-only facts and the listed
   ledger/costing/count/TO documents; `wip_transaction`, `assembly_build`, `assembly_unbuild` and
   procurement header families keep prior append-only/status behaviour (not in the 0040 guard set).
   `app.immutable_maintenance` is a **session GUC with no role/privilege gate** (trusted-DB-operator
   break-glass; every override writes an append-only `platform.audit_event`; no app path sets it).
   Value-only cost entries / `item_cost` / layers / cost versions are mutable valuation projections
   by design (only `cost_ledger_entry` is append-only). A bare SQL status flip cannot enforce a
   compensating reversal transaction — the API writer is the enforcement point. Repo guards are
   deliberately **stricter** than the cited NetSuite statements (M7); no parity claim.
4. **M5:** 0040 has no preflight for the destructive column drops (see §5.3).
5. **Model tooling / I-05:** `build_model.py` frozen literals/FK appendix not regenerated; its
   `validate()` still lists `transfer_order_stage_link`; `validate_model.py` 51/51 and oracle/baseline
   at 0040 are authoritative. Phase 3 schema metadata↔DDL drift is closed; dev-tool regeneration
   is a follow-up.
6. **Scheduler:** external scheduler/RQ cron is the dispatch mechanism; no in-process scheduler;
   the worker CLI run is the observation evidence; 10 job no-ops remain (11 at 0040; P4-4a added real partition-maintenance handlers) external/payload-driven.
7. **D-13 reporting:** stock ledger remains posting-line-level rather than a period-summary;
   typed rows/freshness and remaining report-catalogue gaps are a post-Phase 3 reporting follow-up.
   (No Phase 4 work started; phase-4 plan exists as a document only.)
8. **7 pre-existing unrelated integration failures** (§4.1) — unchanged; **not** Phase 3 defects.
9. **CI gate failures on this tree (§4.2):** new finding, not in PHASE3-EXIT — must be fixed before
   commit.
10. **Environment/doc defects:** PHASE3-EXIT §2 `DATABASE_URL` sync value breaks 8 unit tests
    (use asyncpg; §1); baseline must run on a clean DB before tests (PRJ-03 flags leftover test
    tenants on a reused DB); runtime DB roles not bootstrapped → 1 invariant test skipped
    (`test_append_only_privileges.py:194`); PG16 not exercised (only PG17.12).
11. **Not verified / not claimed:** NetSuite parity; legacy data; production copy/migration;
    backup/freeze; load/performance/soak/HA/DR; real-user UAT; security review beyond existing
    tests; prod observability; production scheduler. `PHASE3-EXIT` correctly disclaims parity and
    legacy coverage.

**Residual-list honesty:** PHASE3-EXIT §4 is accurate and matches what I reproduced (counts,
known failures, W5/W4/M5/M6/D-13/build_model/scheduler/fresh-only). Its two blind spots are
(a) no mention of the red lint/typecheck gates on the uncommitted tree and (b) the §2 environment
block's sync `DATABASE_URL` (which would fail unit tests if copied literally). Neither undermines
the functional fresh-rebuild evidence, but both must be addressed before a merge/release claim.
The Phase 3 exit wording "CLOSED on the fresh-rebuild path with documented residuals" is
acceptable as a **Phase 3 exit** statement; it is **not** a merge/release approval.

---

## 7. Sign-off / owners pending

No production DB, baseline, freeze, deploy, commit or push was performed by this verification.
Items still needing named owners before release:

| Area | Pending | Owner (per GAP RACI / exit record) |
|---|---|---|
| Code / CI | Fix ruff I001 + 7 mypy errors; commit the tree (user must explicitly ask); open PR; green CI on the commit; exclude `web/` build artifacts | Phase 3 coder + release manager + **user (commit authorization)** |
| Fresh rebuild execution | Provision fresh DB, roles (`platform_app`/`platform_auth`/`finance_adapter`), run migration job, oracle/baseline/22 gates on the clean DB, reconcile evidence | DBA / data engineering + platform/infra |
| Change window / rollback | Backup + freeze, 0040 amended-in-place caveat, fresh-rebuild-only, dirty-0039 drop risk (M5), rollback rehearsal | Release manager + DBA + platform/infra |
| Product | Accept fresh-rebuild scope (data disposable), W5 exceptions, D-13 reporting follow-up, external scheduler, Phase 4 not started | Product owner |
| Finance / costing | Accept valuation/cost-version/period behaviour and W5 exceptions (C-20 non-OPEN refs, unposted landed NULL periods, legacy all-zero rows); validate cost values | Finance controller / costing owner |
| QA | Accept evidence, disposition of 7 pre-existing failures (not Phase 3), PG16 run, golden/UAT sign-off, role-bootstrap invariant run | QA lead |
| Ops / platform | Scheduler dispatch for seeded cron jobs, outbox relay, observability/alerts, secrets, HA/backup, monitoring of reconcile/worker metrics | Platform/ops |
| Security / DB | RLS + role grants verified in a bootstrapped environment; M6 maintenance GUC accepted as trusted-DBA break-glass with audit rows | Security/platform owner + DBA |
| Architecture | I-05/build_model dev-tool follow-up; M6/M7/M5 accepted residuals; Phase 4 planning (not started) | Inventory architecture owner |
| Phase 3 exit | Exit record `PHASE3-EXIT.md` + open decisions: verified by independent reviews 14 (`task-39`) and 14a (`task-41`) and by this task-42; **no further Phase 3 exit blocker found in the functional evidence** | `p3-decision-owner` + lead |

---

## 8. Verification hygiene

* Container `inv-relver-pg-2026` and its databases (`inventory_test`, `inventory_rb_test`) were
  removed after the run; `/tmp/scm-head-8058075` clean-HEAD worktree was removed; scratch/logs under
  `/tmp/relver` only.
* `inv-s0-gate` and its DB were never touched; no production DB; no commit/push; no code/test edits.
  Only `inventory-data-model/RELEASE-READINESS.md` was written (inside the already-untracked
  `inventory-data-model/` tree, so `git status --short` remains 187 entries).
* Independent tool versions: Python 3.12.4, pytest 9.2.0 + xdist, ruff 0.12.11, mypy 1.19.1,
  PostgreSQL 17.12 (`postgres:17-alpine`).

**Bottom line:** Phase 3 is **functionally ready on the fresh-rebuild path** at head `0040` and
the exit's residual list is honest. **Conditional GO** for the fresh-rebuild path: fix the two red
CI gates, commit with explicit user approval, run CI on the commit (PG16), then complete the
ops/backup/scheduler/UAT and product/finance/QA/ops sign-offs. Do not claim NetSuite parity or
legacy-data coverage.


---

## 9. Lead follow-up — close-out fixes (2026-12-25)

After this report, the two red CI gates and the runbook env defect were fixed by the lead:

- `ruff check app` → **All checks passed!** (I001 import order in `app/tests/integration/phase3/test_real_writer_gate_evidence.py` fixed).
- `mypy app` → **Success: no issues found in 289 source files** (narrowed Optional in `counts/engine.py` T-23 `variance`/`unit_cost`, `RowMapping` non-None in `costing/repository.py`, `str(location_id)` in `costing/service.py`, `Sequence[Mapping]` signatures in `counts/service.py`; no behavior change intended).
- `PHASE3-EXIT.md` §2 env block corrected: `DATABASE_URL=postgresql+asyncpg://…`; baseline uses `--dsn postgresql://…`; `PHASE3_CHECKS_TEST_DSN`/`INVENTORY_BASELINE_TEST_DSN` remain sync.

Remaining **release conditions** (unchanged): commit/PR/full CI on the commit (user must explicitly authorize commit; working tree remains uncommitted), PG16 CI run, fresh-rebuild ops run with roles/backup/freeze, external scheduler/observability, and product/finance/QA/ops sign-offs. `RELEASE-READINESS` stays **CONDITIONAL GO for the fresh-rebuild path**, not a merge/release approval. Phase 4 started separately per `phase4/PHASE4-PLAN.md` (no Phase 4 work is part of the Phase 3 release).


### Phase 4 note (2026-12-25)

P4-1/P4-2/P4-3/P4-3b/D-13/residual sweep were implemented after this 0040 readiness record (head `0042_source_document_registry`). At 0042:
`ruff check app` and `mypy app` pass (294 files), contract == runtime 988/1,266, Phase 3 gates 22/22, and no Phase 3 regression was found (reviews 15–17). C1/C2 ruff/mypy findings listed above were fixed at 0041; this report remains the 0040 Phase 3 record.
This report remains the **0040 Phase 3** release record; commit/PR/full CI/PG16/ops/UAT/product/finance/QA sign-off conditions are unchanged. P4-1/P4-2 are out of this Phase 3 release scope until committed/reviewed as their own change.

### Phase 4 closure note (2026-12-28, head `0043_partition_defaults`; superseded by the tranche 2 note below for current head `0044_reporting_completeness`)

Phase 4 selective reorganisation is implemented and independently reviewed (closure review 18: **0 BLOCKER / 1 pre-existing FS-05 MAJOR (multi-layer FIFO/LIFO outbound uniqueness, not introduced by Phase 4) / 2 MINOR (M1 fixed, M2 ratified); Phase 4 closure: YES** — see [verification/18-phase4-closure-review.md](verification/18-phase4-closure-review.md)). **The FS-05 MAJOR-1 was fixed post-closure (migration-free, head stays `0043`) and independently verified in review 19: 0 BLOCKER / 0 MAJOR / 3 MINOR; review 18 MAJOR-1 CLOSED; the FS-05 open release risk is removed** — see [verification/19-fs05-multilayer-fix-review.md](verification/19-fs05-multilayer-fix-review.md) and [phase4/fs05-multilayer-fix.md](phase4/fs05-multilayer-fix.md). **All four review-19 follow-ups were then fixed at user direction and independently verified in review 20: 0 BLOCKER / 0 MAJOR / 0 MINOR (M1–M2 raised and closed: docs rebased; C-06 fixed and reviewer-verified) — ALL FOUR FOLLOW-UPS CLOSED**: exact value carry for non-exact multi-layer transfers/partial reversals (T-09 header 0 exactly; partial reversal exact); C-10 underwater exception for negative layer-method positions (layers must sum 0/0; new underwater metrics; clean WARN negative tenant now **22/22 gates** with C-06 `qty_committed > 0` fix); explicit item-level `cost-object:{tenant}:{item}` advisory lock acquired sorted before balance locks (honest scope: live `post()` was already serialized by `ledger_seq`; no reproducible pre-fix lost update); and NetSuite-style worksheet LIFO/FIFO averaging (T-08 only; history lost; T-07/T-20/T-23/transfers keep normal layer costing; Oracle *Creating an Inventory Worksheet* `section_161981128590`). See [verification/20-fs05-postclosure-fixes-review.md](verification/20-fs05-postclosure-fixes-review.md), [phase4/fs05-postclosure-fixes.md](phase4/fs05-postclosure-fixes.md), [phase4/fs05-concurrency-lock.md](phase4/fs05-concurrency-lock.md). **Backlog tranche 1 (tasks 65–70, 2026-12-28) was then implemented and independently reviewed in review 21: 0 BLOCKER / 0 MAJOR / 0 MINOR (M1 raised and closed: estimated-flag wording narrowed + `test_reversal_of_estimated_transfer_keeps_layer_estimated_semantics[FIFO|LIFO]` pinning test added; new non-blocking costing residual note for reversal of an estimated WARN T-09 recorded in [RESIDUAL-REGISTER.md](RESIDUAL-REGISTER.md) §12)** — see [verification/21-backlog-tranche-review.md](verification/21-backlog-tranche-review.md), [BACKLOG-STATUS.md](BACKLOG-STATUS.md), [BACKLOG-API-AUDIT.md](BACKLOG-API-AUDIT.md). At **head `0043_partition_defaults` (43 revisions)** on the fresh-rebuild path:

- P4-1 group-average consolidation (`0041`), P4-2/P4-2b/P4-2c D-13 reporting (typed Stock Ledger + NetSuite period summary, all 21 typed views, summary export, role/user data scopes, fail-closed scope enforcement), P4-3/P4-3b D-09 provenance (`0042` registry + ledger `LEDGER_SOURCE`/`LEDGER_REVERSAL`, registry read API, helper adoption, P-00..P-07 gate, backfill tool, CI wiring, dated deprecation-window proposal), P4-4/P4-4a partitioning (`0043` DEFAULTs + maintenance for all 6 partitioned parents; no ledger repartition), and P4-5/P4-5a worksheet/count policy (keep both; guards + snapshot-drift policy + explicit decisions; FIFO/LIFO worksheet averaging implemented post-closure per NetSuite) are delivered.
- Verified counts at 0043 after review 20: oracle **288 tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes / 92 partitions (72 fixed + 14 anchored + 6 DEFAULT)**; baseline **86/57/43/257/300 + 35 probes**; model **52 entities / 69 relationships / 86 core tables / 151 FK edges / 135 pairs**; `validate_model` 52/52; runtime == contract **988 paths / 1,266 operations** (0 `x-skeleton`, 276 deprecated aliases, 1,247 scoped); `phase3_checks` 22/22 (incl. clean WARN negative tenant); `provenance_checks` 8/8 (+3 report-only); **2,104 tests collected = 2,103 pass + 1 pre-existing skip, 0 failures** (contracts 159, unit 1009, migrations 103, integration 690, invariants 143); ruff/mypy clean (295 files).
- Verified counts after backlog tranche 1 / review 21 and R-11 full idempotency policy (2026-12-28): oracle **288/865/828/561/1,260 + 92 partitions**; baseline **86/57/43/257/300 + 35 probes**; model **52/69/86/151/135** (FK name drift **0**; 43 migration-only / 257 metadata / 300 core FKs; `fk_edges.json` current); `validate_model` 52/52; runtime == contract **988 paths / 1,271 operations / 1,252 scoped** (0 `x-skeleton`, 276 deprecated aliases, 5 If-Match gap paths, 39 optional If-Match / 0 required, 219 schema-declared versioned GETs / 159 paths, GET ops 511); idempotency **740 required / 0 optional / 20 documented exemptions** on 760 writes under the R-11 full policy (all mutating writes require `Idempotency-Key`; read-only POSTs/auth/MCP/invitation-accept/pre-tenant-bootstrap exempt; `POST /admin/sso-connections/{connection_id}/test` is **required** because it updates the connection row plus audit/outbox — review 22 MAJOR-1 fix; malformed keys are 422 uniformly on required routes incl. legacy handler-owned stores — review 22 MINOR-1 fix; `known_required_but_runtime_absent=[]`, `runtime_writes_without_header_are_exempt=true`; stored replay/409 covers the 448 newly covered routes (442 auto-wrapped + 6 manual), while 292 pre-R-11 handler-owned routes retain prior replay semantics — inventory-ledger legacy gaps recorded as accepted residual in [RESIDUAL-REGISTER.md](RESIDUAL-REGISTER.md) §14, review 22 MAJOR-2); `deployment/deploy-app.sh` grants DELETE on `platform.idempotency_key` to `platform_app`; DTO T0 **830/1,254** responses addl-true, **319/647** requests addl-true / **0** loose / 101 wrapped; components **920 / 918 object / 18,433 props / 770 required / 17,342 nullable / 327 addl-true**; `phase3_checks` 22/22; `provenance_checks` 8/8 (+3 report-only); **2,216 tests collected = 2,215 pass + 1 pre-existing skip, 0 failures** — contracts **165**, unit **1,022**, migrations **103**, integration **783**, invariants **142 passed / 1 skipped** (pre-existing runtime-role skip; full integration 0 skips); security + concurrency + seed **61 passed**; ruff/mypy clean (296 files); `sdk_smoke` pass; `validate_model` 52/52. Independent review 22: **0 BLOCKER / 1 MAJOR (SSO test wrongly exempted as read-only; fixed by requiring the key) / 1 MINOR (legacy handler-owned routes accepted malformed keys; fixed by route-level validation) / MAJOR-2 (pre-existing legacy inventory-ledger replay gaps; documented accepted residual in [RESIDUAL-REGISTER.md](RESIDUAL-REGISTER.md) §14)** — report + reviewer addendum in `verification/22-r11-full-idempotency-review.md`.
- **Tranche 2 completeness note (2026-12-28, head `0044_reporting_completeness`, 44 revisions):** user-approved functional tranche implemented on top of R-11: **R-12 If-Match enforcement on all spec-promised PATCH routes + FS-00 admin PATCH + FS-04 reason-code/bulk + all 5 gap paths closed**, **worksheet approval/SoD (principal-bound, default approver role `admin`) + `/refresh` + `WorksheetLineOut` ownership/uom_id**, and **D-13 reporting completeness (migration 0044: Revenue/Revenue Detail + external order-boundary revenue feed, real V-12 revenue/gross margin, LOCATED scoped dimensions on all views + flat dims where source exposes, `reporting.export_max_rows`=100000 / `export_page_size`=10000, dead `location_id` filters fixed; `SECURITY DEFINER` refresh functions with non-owner app-login proof)**. Current counts: oracle **289 tables / 868 FKs / 830 unique-PK / 567 checks / 1,265 indexes** + 92 partitions; baseline 86/57/43/257/300 + 35 probes; model 52/69/86/151/135; validate 52/52; runtime == contract **995 paths / 1,282 operations / 1,263 scoped** (0 `x-skeleton`, 276 deprecated aliases, **141 optional If-Match / 0 required; 107 paths**, **0 R-12 gap paths**, 232 versioned GETs / 172 paths, 517 GETs, 97 versioned-GET paths without If-Match, 32 If-Match paths without a versioned GET); idempotency **765 writes = 745 required / 0 optional / 20 documented exemptions** (453 covered routes = 447 auto + 6 manual; 292 legacy keep prior semantics; pre-existing inventory-ledger replay gap §14 accepted residual); DTO T0: 1,265 responses / 836 addl-true; 651 requests / 319 addl-true / 0 loose / 102 wrapped; components 931/929/18,553/783/330 addl-true. Final fresh-PG suites at 0044: **2,462 tests collected in the five suites = 2,462 pass, 0 failures, 0 skipped** — contracts 165, unit 1,178, migrations 106, integration 870, invariants 143 passed (0 skipped; run with production-like `platform_app` + `platform_auth` roles bootstrapped — the runtime-role invariant passes; on a role-less cluster it is the one conditional skip; migrations suite run sequentially because parallel temp-DB migration tests can race on the historical 0030 `ALTER ROLE platform_auth BYPASSRLS`); security+concurrency+seed 61 passed; ruff/mypy clean (303 files); contracts/lint/runtime-diff/export/oracle/FK/validate/sdk-smoke current. Independent review 23: **initial 1 BLOCKER / 3 MAJOR / 1 MINOR; all fixed and re-verified (`review 23 + addendum final: 0 BLOCKER / 0 MAJOR / 0 MINOR on tranche-2 findings and fixes; addendum pre-existing platform_auth MAJOR and DTO MINOR fixed and delta-verified; unquoted weak-ETag parser permissiveness documented residual`)** (`verification/23-tranche2-review.md`). Pre-existing counts default role/`approved_by` override remain documented residual (FS-07 / RESIDUAL-REGISTER §15). Review 23 addendum follow-ups: pre-existing `platform_auth` append-only grant MAJOR fixed in amended 0044 + `deploy-app.sh` (SELECT/INSERT kept; fresh-PG full role bootstrap passes invariants); DTO object-property count corrected to **18,553**; unquoted weak-ETag parser permissiveness documented residual (still version-checked). No commit/push; existing environments must run migration **0044**; legacy provenance backfill remains out of scope (legacy dummy data); pre-existing legacy inventory-ledger retry gap remains accepted residual.
- **Release verdict unchanged:** this remains the **0040 Phase 3 CONDITIONAL GO for the fresh-rebuild path** record. The Phase 4 closure is uncommitted and out of the 0040 release scope until committed/reviewed as its own change. Release still requires explicit user authorization to commit/push, commit/PR/full CI on the committed SHA, PG16 run, fresh-rebuild ops/roles/backup/freeze, external scheduler + observability, UAT, and product/finance/QA/ops/security sign-off. Backlog tranche 1 (review 21) fixed the partial single-layer split rounding (FS-05 §5.4 ratio), estimated-flag propagation on paired transfers (destination layer/entries; header/line `cost_estimated` persisted), R-31 metadata FK names (0 drift, no migration), R-32 notes, 4 env skips, generic export continuation header, FS-10 14-op idempotency, and 8/13 If-Match gap paths; T0 DTO metrics corrected. **R-11 full idempotency policy (user-approved 2026-12-28)** now requires `Idempotency-Key` on every mutating external write (760 writes = 740 required / 0 optional / 20 documented exemptions) via a shared route-level guard; `deployment/deploy-app.sh` grants `DELETE` on `platform.idempotency_key` to `platform_app` — existing environments must run that updated deploy grant before enabling the new guard (0003 already grants SELECT/INSERT/UPDATE). Remaining accepted FS-05 notes: reversal restores value via a compensating layer (not the original layer split), item-level lock coarseness/direct-repo-caller rule; no NetSuite parity beyond T-08 averaging. All P4/Phase-1 follow-ups and accepted exceptions are tracked in [RESIDUAL-REGISTER.md](RESIDUAL-REGISTER.md), [BACKLOG-STATUS.md](BACKLOG-STATUS.md) and [phase4/PHASE4-STATUS.md](phase4/PHASE4-STATUS.md).
