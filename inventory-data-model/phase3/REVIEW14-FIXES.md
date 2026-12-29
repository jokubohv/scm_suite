# Review 14 — fix response (task-40, 2026-12-25)

**Input:** [review 14](../verification/14-open-decisions-review.md) — CHANGES REQUIRED, **1 BLOCKER / 0 MAJOR / 9 MINOR** (citation audit clean).
**Fix owner:** `p3-decision-owner` (task-40). **Head:** `0040_phase3_closure` (40 revisions; 0040 amended in place — trigger body only, catalog/oracle unchanged). No commit/push, no production DB; disposable Postgres 17 only.
**Authoritative state:** [OPEN-DECISIONS.md](OPEN-DECISIONS.md) §8a, [PHASE3-EXIT.md](PHASE3-EXIT.md) §1a; this file is the concise fix/evidence index.

## B1 — C-06 `policy_over_commitment` false positive on lot/serial stock (FIXED)

**Cause:** `qty_committed` is projected on the ON_HAND aggregate row (lot/serial NULL) while lot/serial stock's `qty_on_hand` lives on lot/serial rows → aggregate `qty_on_hand` 0 → any allocation flagged over-commit without backorder.

**Fix (`tools/phase3_checks.py::check_c06`):** new `key_onhand` CTE = `SUM(qty_on_hand)` over ON_HAND rows at `(tenant,item,location,status,ownership)` across aggregate+lot+serial; aggregate-row `qty_committed` is compared with that key total. Over-commit is allowed only when a backordered commitment exists at the key; otherwise gated. `policy_sample_sql` returns violating rows (`qty_committed`, `key_qty_on_hand`, `backordered_commitments`). CheckSpec/note updated.

**Same definition in the worker (M4):** `ledger_reconcile_balances_job.over_committed_balances` is now key-level (aggregate committed vs total ON_HAND across aggregate+lot+serial). `availability_mismatch` is documented as a generated-column schema-shape invariant (always 0 on a healthy DB; not over-commit evidence).

**Tests (committed):**
- `app/tests/integration/phase3/test_real_writer_gate_matrix.py` — real ledger API on a fresh head DB for four tenants, each **22/22 gates PASS**:
  - serial-only: T-01 receipt 1 serial → commitment qty 1 allocated to serial → C-06 policy 0 over-committed;
  - lot: T-07 adjustment 2+1 across two lots → commitment qty 1 allocated to a lot → C-06 policy 0 over-committed;
  - transfer order: stock → TO approved → fulfilled → received (DAP) → 22/22;
  - import: ADJUSTMENT import batch → real T-07 → 22/22.
- `test_phase3_gates.py::test_c06_policy_key_level_onhand_and_genuine_overcommit_negative` — clean fixture PASS; genuine no-backorder over-commit (committed 11 > key on-hand 10, backordered 0) → C-06 FAIL with `over_committed_without_backorder=1`, projection/bounds clean, non-empty samples (`qty_committed=11`, `key_qty_on_hand=10`, `backordered_commitments=0`).
- `test_real_writer_gate_evidence.py` (F6) now runs the **full 22** on the WIP tenant and the **full 22** on the cost-version tenant (initial `item_cost` + matching `IN` cost-ledger entry seeded for the pre-existing direct seed; versions/T-24/REVALUE real writers).

## Minors

| # | Disposition | Evidence |
|---|---|---|
| **M1** | **Fixed** — `guard_posted_document` POSTED→REVERSED now allows only changed keys ⊆ `{status, scope, updated_at, updated_by, version}` + trigger args. Same-statement `memo` edit rejected; plain reversal allowed; `cost_revaluation` `scope` write allowed. | `test_0040_phase3_closure.py`: `UPDATE … SET status='REVERSED', memo='silent-edit'` raises; plain `status='REVERSED'` OK; `scope` update on cost_revaluation OK; terminal rows frozen. |
| **M2** | **Fixed** — writer assertion + gate negative. | `test_landed_cost_true_up.py::test_actual_higher_posts_positive_t06_variance`: `variance.fiscal_period_id == txn.fiscal_period_id`; `test_phase3_gates.py::test_c20_cost_variance_fiscal_period_gate`: NULL period → C-20 FAIL (`null_period=1`), correctly-written row → PASS. |
| **M3** | **Fixed** — C-06 negative + lot/serial real-writer positive tests (see B1). | matrix + C-06 negative tests. |
| **M4** | **Fixed/decided** — honest generated-column note; key-level `over_committed_balances`. | handler docstring/SQL; serial-only ⇒ 0; COMPLETE backorder/under-restock ⇒ 1; `test_reconcile_balances_job.py`, `test_worker_reconcile_balances_evidence.py`. |
| **M5** | **Accepted residual** — no preflight for destructive 0040 drops; dirty 0039 loses the 7 placeholder columns; downgrade restores shapes not data; user-authorized/fresh rebuild. | 0040 docstring; OPEN-DECISIONS W2/§8a; PHASE3-EXIT §4. |
| **M6** | **Accepted design** — `app.immutable_maintenance` is a trusted-DB-operator session GUC, no role gate; every override writes append-only `platform.audit_event`; no app path sets it. | 0040; `test_0040_phase3_closure.py` audit assertions. |
| **M7** | **Labelled** — repo guard is deliberately stricter than the cited NetSuite statements (all identity/qty fields + all posted-document columns frozen; compensating reversal transaction vs zeroing void); no parity. | OPEN-DECISIONS §5 / §8a; PHASE3-EXIT §1a. |
| **M8** | **Fixed docs** — `gates.md` superseded banner + C-05/C-06 rows; post-0040 banners on `fiscal-c02b.md`, `serial.md`, `counts.md`, `costing.md`, `manufacturing.md`, `imports.md`, `transfers-commitments.md`, `baseline.md`; evidence claims narrowed to committed tests. | banners; OPEN-DECISIONS §8a; PHASE3-EXIT §1a. |
| **M9** | **Fixed tests** — actual compiled constraint name `ck_serial_number_ck_serial_specific_cost` checked (metadata SQL text + fresh/downgrade DB); dedicated C-10 `balance_value_projection` negative; C-06 policy samples asserted non-empty. | `test_0040_phase3_closure.py`; `test_c10_balance_value_projection_detects_balance_value_corruption`; C-06 negative. |

## Re-verification after task-40 (fresh `inv-p3dec2-pg-2026`, Postgres 17, 127.0.0.1:55464; removed after)

| Check | Result |
|---|---|
| `alembic upgrade head` | `0040_phase3_closure` (40 revisions) |
| `phase2_oracle.py --check` | **ORACLE MATCH** — 288 tables / 868 FKs / 830 unique-PK / **561 checks** / **1263 indexes** / 48+3 partitions (0040 amended: trigger body only, catalog unchanged) |
| `inventory_baseline.py --no-row-counts --strict` | exit 0 — 87/87 tables, 57/57 partitions, 43/43 migration FKs, 303/303 installed FKs, **35/35 probes ok** |
| `validate_model.py` / `chain_guard` / parallel plan | 51/51; chain OK 40; parallel plan tasks=22 migrations=40 |
| `phase3_checks` fresh DB / clean fixture | **22/22 PASS**, `not_evaluated=[]`, read-only enforced |
| Real-writer tenants (full 22/22 each) | WIP (F6), cost-version (F6, seeded initial item_cost+IN entry), serial-only, lot, transfer-order, import (matrix) |
| `pytest app/tests/migrations` | **90 passed** |
| `pytest app/tests/contracts` | **158 passed** |
| `pytest app/tests/unit` | **894 passed** |
| Targeted (`integration/phase3`, `inventory_ledger`, `procurement`, `invariants`) | **267 passed, 1 skipped** |
| Full `app/tests/integration` | **552 passed / 7 known pre-existing failed / 4 skipped** (563 collected) — the 7: platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1; see note below |
| Contracts | unchanged by task-40 (no schema/API change): generate `--check` fresh, lint PASS 0/0, runtime 984/1262, aggregate 994/1273; oracle/baseline unchanged |

**Full-integration note:** the first task-40 full run showed 8 failures — the 7 known ones plus `platform_config::test_unposted_cost_configuration_blocks_change` with `CONFIGURATION_BUSY` (the known xdist concurrency flake, also seen in review 11a). Rerun standalone → **1 passed in 7.88s**; the full suite was rerun with `-n 4 --dist loadfile` → **552 passed, 7 failed, 4 skipped** (the 7 known pre-existing only; flake did not recur). See `PHASE3-EXIT.md` §3.

**Exit:** review-14 B1 is closed; on re-verification the exit statement stands — **Phase 3 closed on the fresh-rebuild path** with the documented W2/W5/W4/M5/M6 residuals, no NetSuite parity claim, no legacy-data claim. Independent re-review is `task-39`/follow-up.
