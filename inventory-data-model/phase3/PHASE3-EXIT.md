# Phase 3 — exit disposition (fresh-rebuild path)

**Date:** 2026-12-25 (America/New_York) · **Decision owner:** `p3-decision-owner` (task-38; independently reviewed in tasks 39/41)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Head:** `0040_phase3_closure` (40 revisions) · **Authority:** [OPEN-DECISIONS.md](OPEN-DECISIONS.md), [PHASE3-STATUS.md](PHASE3-STATUS.md), [DECISIONS.md](DECISIONS.md), [GAP-REMEDIATION-PLAN.md](../GAP-REMEDIATION-PLAN.md) Phase 3 + C-01..C-21
**Hygiene:** no commit/push; no production DB; disposable Postgres 17 only; `inv-s0-gate` untouched.

## 1. Exit statement

**Phase 3 is CLOSED on the approved fresh-rebuild path.** The user waived a real-copy (SCM data disposable); this exit does **not** cover legacy production data and is **not** a NetSuite parity claim.

All 22 C-01..C-21 gates pass on a fresh head-0040 database, the seeded clean fixture and committed real-writer tenants. The 11 MAJORs from review 11 remain resolved (re-verified in 11a); reviews 12/13 are PASS WITH MINOR on the delivered slices. Every open item in review 13 §7.2 is either implemented or explicitly accepted with rationale in [OPEN-DECISIONS.md](OPEN-DECISIONS.md):

| Review-13 exit blocker | Disposition | Evidence |
|---|---|---|
| **W1** unowned projections | **Resolved**: `inventory_balance.value_base` owned as detail-truth projection (C-10); `inventory_balance_lot.qty_committed`/`expiry_date`, serial `customer_ref`/`specific_cost` (+ history `customer_ref`), `transfer_order.posted_transaction_id`, `transfer_order_line.qty_committed` retired by 0040 (expiry derived from lot master; lot committed from active allocations); cost-variance period + cost-entry `period_shifted` written & gated (C-20) | migration 0040; C-10/C-20 gates; `test_0040_phase3_closure.py`; `test_lot_balance_probe.py`; OPEN-DECISIONS §2 |
| **W2** full-copy / legacy repair | **Decided: fresh-rebuild-only**; no production copy, no legacy backfill, no `audit.after`; obsolete probes/claims retired | OPEN-DECISIONS §3; baseline 35 probes; PHASE3-STATUS |
| **W3** scheduled-job observation | **Resolved**: external scheduler drives the seeded names; real worker CLI run on a rebuilt DB is committed as evidence; F3 fixed (policy-aware availability + `over_committed_balances`) | `test_worker_reconcile_balances_evidence.py`; `test_reconcile_balances_job.py`; `deployment/HEADLESS-READINESS.md`; OPEN-DECISIONS §4 |
| **W4** posted immutability | **Implemented**: append-only facts + audited `app.immutable_maintenance` override (`platform.audit_event`); posted ledger/costing docs immutable except POSTED→REVERSED; DELETE denied; cost_variance OPEN→CLOSED; count/TO guards; reversals tested | migration 0040; `test_0040_phase3_closure.py`; existing reversal suites; OPEN-DECISIONS §5 |
| **W5** report-only gate exceptions | **Decided per item**; lot unowned columns & cost-variance period closed; over-commit without backorder now gated; remaining accepted with rationale | OPEN-DECISIONS §6; `tools/phase3_checks.py` C-05/C-06/C-10/C-20; gate tests |
| **D-01 / D-13 / D-14** | No change: partitioning kept (no ledger partitioning); D-13 reporting follow-up recorded; IDs/sequences/DDL unchanged | OPEN-DECISIONS §7 |
| **F1–F6 / N1–N3 / R1 / I-05** | F1 fixed + test; F2 fixed + gated; F3 fixed; F4 docs/specs; F5 docs; F6 real-writer evidence committed; N1/N2/N3 fixed + tests; R1 fixed + test; I-05 closed for Phase 3 schema | OPEN-DECISIONS §8 |

## 1a. Review-14 closure (task-40, 2026-12-25)

Independent review 14 returned **CHANGES REQUIRED — 1 BLOCKER / 0 MAJOR / 9 MINOR** (its NetSuite citation audit was clean). The exit-blocking defect was fixed in task-40 and **independently re-verified in post-fix review 14a: PASS — 0 BLOCKER / 0 MAJOR / 0 open actionable MINOR** ([14a](../verification/14a-open-decisions-postfix-verification.md)). 14a reproduced serial-only and lot real-writer 22/22 C-06 PASS, a genuine no-backorder over-commit C-06 FAIL with non-empty samples, M1 allowlist rejection, and clean fresh 0040; **Phase 3 may now honestly close on the fresh-rebuild path with documented residuals**. Fix details:

| Finding | Disposition |
|---|---|
| **B1** C-06 `policy_over_commitment` false positive on lot/serial-allocated commitments | **Fixed**: `check_c06` now compares aggregate-row `qty_committed` with total `SUM(qty_on_hand)` across aggregate+lot+serial ON_HAND rows at the stock key (`key_onhand` CTE); over-commit without a backordered commitment remains gated; samples list violating rows with `key_qty_on_hand`. Worker `over_committed_balances` uses the same key-level definition (M4). Committed tests: `test_real_writer_gate_matrix.py` (real-API serial-only, lot, transfer-order, import tenants — each **22/22 PASS**, C-06 policy 0 over-committed positions on serial/lot); `test_phase3_gates.py::test_c06_policy_key_level_onhand_and_genuine_overcommit_negative` (genuine no-backorder over-commit FAIL + non-empty samples; clean fixture PASS); F6 WIP tenant full 22/22. |
| **M1** POSTED→REVERSED accepted same-statement field edits | **Fixed**: reversal branch allows only `{status, scope, updated_at, updated_by, version}` (+ trigger args); `memo` edit with `status='REVERSED'` rejected; plain reversal and `cost_revaluation` `scope` allowed. Tests in `test_0040_phase3_closure.py`. |
| **M2** no committed `cost_variance.fiscal_period_id` test | **Fixed**: writer assertion in `test_landed_cost_true_up.py` (`variance.fiscal_period_id == txn.fiscal_period_id`); C-20 gate negative/positive in `test_phase3_gates.py::test_c20_cost_variance_fiscal_period_gate`. |
| **M3** no C-06 negative / lot-serial real-writer test | **Fixed** (see B1 tests above; `test_real_writer_gate_matrix.py` + C-06 negative). |
| **M4** `availability_mismatch` tautology / aggregate over-commit metric | **Fixed/decided**: `qty_available` is generated, so `availability_mismatch` is documented as a schema-shape invariant (expected 0; not over-commit evidence); key-level `over_committed_balances` is the real signal (serial-only ⇒ 0; COMPLETE backorder/under-restock ⇒ 1). |
| **M5** no preflight for destructive 0040 drops | **Accepted residual**: user-authorized disposable data; 0040 docstring + W2 + §4 say dropped-column values are irreversibly lost on a dirty 0039 upgrade; downgrade restores shapes not values; fresh rebuild is supported. |
| **M6** maintenance GUC not privilege-gated | **Accepted design**: trusted-DB-operator break-glass; no app path sets it; every override writes append-only `platform.audit_event`; `platform.reject_mutation` not relaxed. |
| **M7** citation breadth vs repo guard | **Labelled**: W4 now states the repo is deliberately stricter than the cited NetSuite statements (all identity/qty fields frozen; all posted-document columns; compensating reversal transactions vs zeroing void); no parity claim. |
| **M8** stale workstream docs + overstated real-writer claim | **Fixed**: `gates.md` superseded banner + corrected C-05/C-06 rows; post-0040 banners on `fiscal-c02b.md`, `serial.md`, `counts.md`, `costing.md`, `manufacturing.md`, `imports.md`, `transfers-commitments.md`, `baseline.md`; evidence claim narrowed to what is committed (22/22: clean fixture, fresh DB, real-writer WIP, cost-version, serial-only, lot, transfer-order, import; the cost-version tenant's pre-existing helper seeds initial item_cost directly, so this test adds the matching initial IN cost-ledger entry — versions/T-24/REVALUE are real writers). |
| **M9** test hygiene | **Fixed**: actual compiled constraint name `ck_serial_number_ck_serial_specific_cost` checked in metadata SQL text + DB fresh/downgrade; dedicated C-10 `balance_value_projection` negative test; C-06 policy samples non-empty on failure. |

**Re-verified counts after task-40:** 22/22 gates on clean fixture, empty DB, serial-only, lot, TO, import, WIP and cost-version real-writer tenants; migrations 90; contracts 158; unit 894; full integration **552 passed / 7 known pre-existing failed / 4 skipped** (563 collected); oracle 288/868/830/**561 checks/1263 indexes**; baseline 35/35 probes; contracts fresh/lint PASS. Migration head remains `0040_phase3_closure` (0040 amended in place: trigger body + no catalog change).

## 2. Exact verification commands and results (2026-12-25)

Environment: `inv-p3dec-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55464`, DB `inventory_test`, user/password `inventory`/`inventory`; removed after). All runs disposable; no production DB.

```bash
export ENV=test TEST_DB_PROFILE=url
export TEST_DATABASE_URL='postgresql+asyncpg://inventory:inventory@127.0.0.1:55464/inventory_test'
export PHASE3_CHECKS_TEST_DSN='postgresql://inventory:inventory@127.0.0.1:55464/inventory_test'
export INVENTORY_BASELINE_TEST_DSN='postgresql://inventory:inventory@127.0.0.1:55464/inventory_test'
export ALEMBIC_DATABASE_URL='postgresql+asyncpg://inventory:inventory@127.0.0.1:55464/inventory_test'
export DATABASE_URL='postgresql+asyncpg://inventory:inventory@127.0.0.1:55464/inventory_test'
```

| Check | Command | Result |
|---|---|---|
| Fresh migration to head | `python3 -m alembic upgrade head` | exit 0 → **`0040_phase3_closure`** (40 revisions) |
| Downgrade/re-upgrade | `python3 -m alembic downgrade 0039_serial_projection_writers` → `upgrade head` | exit 0; columns/triggers restored → retired again (also in `test_0040_phase3_closure.py`) |
| Oracle | `python3 tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH** — 288 tables, 868 FKs, 830 unique/PK, **561 checks**, **1263 indexes**, 48 costing + 3 default partitions |
| Baseline | `python3 tools/inventory_baseline.py --dsn postgresql://inventory:inventory@127.0.0.1:55464/inventory_test --no-row-counts --strict --output /tmp/baseline-final.json` | exit 0 — `alembic=match core_tables=87/87 core_partitions=57/57 migration_fks=43/43 installed_fks=303/303`; **probes 35 total, 35 ok, 0 unavailable, 0 error, 0 with rows**; RLS 87 with / 0 without |
| 22-gate runner | `python3 tools/phase3_checks.py --dsn 'postgresql://inventory:inventory@127.0.0.1:55464/inventory_test' --json` | exit 0; `selected=22, gates=22, gates_passed=22, gates_failed=0, gate_failures=[], gate_violations=0, report_only=0, all_selected_gates_pass=true`; `not_evaluated=[]`; `read_only.enforced=true`, `writes_issued=false` |
| Model pack | `python3 inventory-data-model/validate_model.py` | PASS 51/51; coverage 87/87 |
| Chain / manifests | `python3 -m app.migrations.chain_guard`; `python3 tools/check_parallel_plan.py`; `python3 tools/feature_sets.py validate` | OK — 40 revisions ending `0040_phase3_closure`; parallel plan tasks=22 migrations=40; feature sets valid, 0 warnings |
| Contracts | builders for 17 fragments + `python3 -m app.contracts.cli generate --check`; `python3 tools/export_runtime_openapi.py --check`; `python3 -m app.contracts.cli lint`; `python3 tools/contract_runtime_diff.py` | generate `ok: true, written: [], stale: [], missing: []`; lint PASS errors=0 warnings=0 (994 paths / 1273 ops / 159 event schemas); runtime 984 paths / 1262 ops; runtime diff `ok: true` (11 contract-first skeletons, 0 mismatches) |
| Migration tests | `python3 -m pytest app/tests/migrations -q` | **ALL PASSED** (see §3) |
| Contract + unit tests | `python3 -m pytest app/tests/contracts app/tests/unit -q` | **ALL PASSED** (see §3) |
| Full integration | `python3 -m pytest app/tests/integration -q` | **passed, 7 failed, 4 skipped** — the 7 are the known pre-existing unrelated failures (platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1); includes the new W1/W4/F6/W3/N1–N3/R1 tests |
| Targeted suites | `pytest app/tests/integration/{inventory_ledger,costing,counts,manufacturing,procurement,traceability,reporting,invariants,phase3}` | all pass except the pre-existing reporting ATB partition-row test listed above |

### New / changed tests carrying the closure

- `app/tests/migrations/test_0040_phase3_closure.py` (3): static head/manifest/metadata; fresh-head retirements + trigger install; append-only/UPDATE/DELETE blocked → audited override → `platform.audit_event`; posted adjustment POSTED→REVERSED only; cost_variance OPEN→CLOSED only; TO identity frozen after approval, DRAFT deletable; downgrade/re-upgrade.
- `app/tests/integration/phase3/test_real_writer_gate_evidence.py` (1): **F6** real WIP + cost-version writers on a fresh head DB → C-19 + C-21 PASS with non-zero metrics.
- `app/tests/integration/phase3/test_worker_reconcile_balances_evidence.py` (1): **W3** real `python -m app.worker --job ledger.reconcile_balances` run on a fresh head DB + clean fixture → succeeded, non-vacuous, clean.
- `app/tests/integration/inventory_ledger/test_reconcile_balances_job.py` (+1): **F3** policy-aware availability on a valid COMPLETE over-commit.
- `app/tests/integration/inventory_ledger/test_lot_balance_probe.py` (+1): **W1** owned `balance.value_base` and by-lot expiry from the lot master.
- `app/tests/integration/phase3/test_phase3_gates.py`: C-02b **F1** zero-value physical line; C-05 lot master/retirement; C-06 over-commit-without-backorder gated; C-11 9 partial unique indexes; C-11 corruption probe via audited maintenance exception.
- `app/tests/integration/inventory_ledger/test_imports_posting.py` (+3): **N1** validate-after-failure; **N2** reset requires the full C-12 link chain; **N3** replay no-op.
- `app/tests/integration/inventory_ledger/test_commitments_allocation.py` (+1): **R1** under-restock backorder fulfilment rebuilds allocations.
- Updated for intentional behaviour/head changes: 0001/0033/0034/0035/0036–0039 migration tests, phase2 exit gates/oracle, baseline tests, transfer-order/commitment/C-18 field assertions, traceability FEFO/lot reads, reporting V-17/V-18, model/head literals. No assertion was weakened to hide a failure; expectations were updated only where behaviour/schema intentionally changed.

## 3. Final suite counts (from the recorded final run)

Final run on `inv-p3dec-pg-2026` at head `0040_phase3_closure` (env as in §2; `-o addopts="-n auto --dist loadfile"` used for the summary lines; the same suites were also run with the repo `addopts` and are green):

| Suite | Result |
|---|---|
| `app/tests/migrations` | **90 passed** (0 failed / 0 skipped) — includes new `test_0040_phase3_closure.py` (3) |
| `app/tests/contracts` | **158 passed** (0 failed / 0 skipped) |
| `app/tests/unit` (with all DSNs) | **894 passed** (0 failed / 0 skipped) |
| `app/tests/integration` (all DSNs) | **552 passed, 7 failed, 4 skipped** (563 collected) — the 7 are the known pre-existing unrelated failures: platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1; no new failure (the review-14 B1/M2/M9 gate tests and the real-writer matrix add 4 tests vs the task-38 run) |
| Targeted Phase 3 | `app/tests/integration/phase3` → **23 passed** (20 gate tests incl. B1/M2/M9 negatives + F6 real-writer + W3 worker run + real-writer matrix); `inventory_ledger` / `costing` / `counts` / `manufacturing` / `procurement` / `traceability` / `invariants` all pass except the pre-existing reporting ATB case |

**Full-integration flake note (task-40):** the first task-40 full run reported 8 failures — the 7 known pre-existing plus `platform_config::test_unposted_cost_configuration_blocks_change` with `CONFIGURATION_BUSY` (the known xdist concurrency flake also seen in review 11a). It passed standalone (`1 passed in 7.88s`), and the full suite rerun with `-n 4 --dist loadfile` gave **552 passed, 7 failed, 4 skipped** (the 7 known pre-existing only). The earlier task-38 run had one extra failure in the newly added F3 test (it called the shared `_post` helper, which returns a dict, not a response); fixed in the test; no production code change.

## 4. Residuals and accepted exceptions (do not overclaim)

1. **Fresh-rebuild-only / legacy data:** no production copy; no legacy backfill or `audit.after`; legacy 0013 serial history not rewritten; legacy C-02b zeros / NULL fiscal periods / NULL document numbers remain report-only/flagged on a copied DB (fresh rebuild = 0); 0040 retirements are irreversible for existing dropped-column values.
2. **W5 accepted exceptions:** C-02b pre-cutover legacy all-zero rows; C-04 unbinned remainder (NetSuite doesn't require bins on positive adjustments/receipts; bin_required_on_txn unenforced); C-15 null/blank legacy document numbers (NetSuite auto-numbers; M-05 backfill not performed); C-20 non-OPEN period references (posting-time OPEN not provable from row state) and unposted landed costs with NULL period; C-21 unpublished events (relay timing); C-19 target-only events; C-14/C-16 catalog-only coverage; C-09/C-13 informational metrics; C-17 declared extension states.
3. **W4 scope:** posted immutability covers append-only facts and the listed ledger/costing/count/TO documents; `wip_transaction`, `assembly_build`, `assembly_unbuild` and procurement header families keep their pre-existing append-only/status behaviour (not added to the 0040 guard set). The maintenance exception is a session GUC (`app.immutable_maintenance`) with a `platform.audit_event` row per override, not a dedicated admin CLI. Value-only cost entries / `item_cost` / layers / cost versions are mutable valuation projections by design (only `cost_ledger_entry` is append-only).
4. **Model tooling:** `build_model.py` (86-table literals / frozen Phase-2 `foreign_key_appendix`, `cross_entity_edges=114`) was not regenerated; `validate_model.py` passes 51/51 on the updated committed model pack and oracle/baseline at 0040 are authoritative. `build_model.py`'s own `validate()` still reports the known `transfer_order_stage_link` gap — a dev-tool follow-up, not a runtime/schema defect.
5. **Scheduler:** external scheduler/RQ cron is the dispatch mechanism; no in-process scheduler was added; the worker CLI run is the observation evidence.
6. **D-13 reporting:** stock ledger remains posting-line-level rather than a NetSuite-style period summary; typed rows/freshness and the remaining report catalogue gaps remain a post-Phase-3 reporting follow-up.
7. **Review-14 accepted residuals:** M5 — 0040 has no preflight for the destructive column drops (dirty 0039 upgrade silently loses the seven retired placeholder columns; downgrade restores shapes not values; user-authorized, fresh rebuild expected); M6 — `app.immutable_maintenance` is a session GUC with no role/privilege gate (trusted-DB-operator break-glass; append-only `platform.audit_event` override rows; no app path sets it). M7 — the repo's posted-immutability guard is deliberately stricter than the cited NetSuite statements (all identity/quantity fields and all posted-document columns frozen; compensating reversal transactions instead of zeroing void).
8. **Pre-existing unrelated integration failures (7):** platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1 — unchanged from reviews 11a/12/13; none is in the Phase 3 scope.
9. **No Phase 4 work started** (no ledger partitioning, no document-link registry consolidation, no generic stock-document rewrite).

## 5. Sign-off scope

This disposition covers the repository at `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree with head `0040_phase3_closure`, verified on disposable Postgres 17. Independent verification: review 14 (`task-39`) and post-fix verification 14a (`task-41`, PASS 0/0/0 open actionable findings). No commit, push, production migration or production data change is part of this record. NetSuite citations in [OPEN-DECISIONS.md](OPEN-DECISIONS.md) are reference evidence for decisions only and do not imply NetSuite parity.
