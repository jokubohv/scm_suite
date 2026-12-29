# 14a — Post-fix verification: review-14 B1 and actionable minors (task-41)

**Reviewer:** `p3-reviewer` (author of reviews 11/11a/12/13/14) · **Date:** 2026-12-25 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Head:** `0040_phase3_closure` (40 revisions; 0040 amended in place — trigger body only, catalog/oracle unchanged)
**Scope:** focused independent verification of the task-40 response to review 14
([`REVIEW14-FIXES.md`](../phase3/REVIEW14-FIXES.md), [`OPEN-DECISIONS.md`](../phase3/OPEN-DECISIONS.md) §8a/§9/§10,
[`PHASE3-EXIT.md`](../phase3/PHASE3-EXIT.md) §1a, [`PHASE3-STATUS.md`](../phase3/PHASE3-STATUS.md)): B1 (C-06),
M1 (POSTED→REVERSED allowlist), M2, M4, M8, M9, amended 0040, tests/regression, and the Phase 3 exit question.
**Write scope:** this file only. No edits/fixes, no commit/push, no production DB; `inv-s0-gate` untouched.
Disposable container `inv-p14a-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55466`, DB `inventory_test`) + probe DB
`inv_p14a_probe`; both removed after. Independent probes/scratch under `/tmp` only.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | Review-14 **B1 is fixed**: C-06 `policy_over_commitment` now compares aggregate-row `qty_committed` with key-level total ON_HAND across aggregate+lot+serial rows. My real-writer serial-only and lot tenants now **22/22 PASS**; a genuine no-backorder over-commit still **FAILs** with non-empty samples. |
| MAJOR | **0** | No other defect found. M1 allowlist, worker key-level metric, 0040 amendment, tests and regression all reproduce. |
| MINOR | **0 open actionable** | M1, M2, M3, M4, M7, M8, M9 verified fixed/labelled; **M5** (no preflight for the destructive 0040 drops) and **M6** (maintenance GUC is a trusted-DB-operator break-glass, audited) remain **accepted residuals** as recorded. No new minor found. |

**Phase 3 can now honestly close on the approved fresh-rebuild path**, with the documented residuals/waivers
(W2 fresh-rebuild-only; W5 accepted gate exceptions; W4 family scope; M5/M6; external-scheduler topology; D-13
reporting follow-up; frozen `build_model.py`; 7 pre-existing unrelated integration failures). Not a NetSuite
parity claim and not a legacy-data claim. One note for closure: 0040 was amended **in place** (no 0041), so any
environment that already ran the pre-amendment 0040 needs a fresh rebuild or `downgrade 0039` → `upgrade head`
(the approved fresh-rebuild path); no such environment exists in this task (disposable DBs only).

---

## 1. B1 — C-06 key-level over-commit — independently verified

**Fix read.** `tools/phase3_checks.py::check_c06` `policy_sql` / `policy_sample_sql` (`:1553-1633`) now build
`key_onhand` = `SUM(qty_on_hand)` over **all** ON_HAND rows at `(tenant,item,location,inventory_status_id,ownership)`
(aggregate + lot + serial) and join it to the ON_HAND aggregate row (`lot_id IS NULL AND serial_id IS NULL`); the
comparison is `b.qty_committed > k.key_qty_on_hand`; over-commit is allowed only when
`commitment_backorders.backordered_commitments > 0` at the same key; violating rows are returned by
`policy_sample_sql` (`qty_committed`, `key_qty_on_hand`, `backordered_commitments`). `IN_TRANSIT` is excluded (only
ON_HAND stock counts), status/ownership are part of the key, and the backorder count is key-scoped. The SQL is
correct for lot/serial + aggregate stock. The worker uses the same key-level definition (§3, M4).

**Independent real-writer probes** (my API scripts on `inv_p14a_probe`, fresh head-0040 DB; real ledger endpoints):

| Tenant (real writers) | C-06 | Full runner | Worker `ledger.reconcile_balances` |
|---|---|---|---|
| **Serial-only** `053ec969-…`: T-01 receipt 1 serial in a bin, value 5 → sales commitment qty 1 (ACTIVE, allocated to the serial, backordered 0) | **PASS**, `policy_over_commitment` violations 0, `{over_committed_positions:0, with_backorder:0, without_backorder:0}` | **22/22 PASS**, exit 0, `not_evaluated=[]` | `balances=2, over_committed_balances=0, availability_mismatch=0, detail_balance_mismatch=0` |
| **Lot** `5fbe2434-…`: T-07 lot adjustment qty 3 (L1=2 @2027-01-15, L2=1 @2026-12-31, value 30) → commitment qty 1 allocated to L1; plus T-01 2 serials/bin, TO DAP serial fulfil+receive, value-only T-24, zero-value line (reverted) | **PASS**, violations 0, metrics 0/0/0 | **22/22 PASS**, exit 0 | `balances=9, over_committed_balances=0, availability_mismatch=0, detail_balance_mismatch=0` |
| **Genuine no-backorder over-commit** (serial-only tenant, then SQL `qty_committed=2` on both the ACTIVE commitment and its aggregate balance row; key on-hand 1, backordered 0, allocation 1; C-06 projection/bounds still clean) | **FAIL** exit 1; only `policy_over_commitment` violates: `{over_committed_positions:1, with_backorder:0, without_backorder:1}`; **samples non-empty**: `{qty_committed:'2', key_qty_on_hand:'1', backordered_commitments:0, …}`; projection violations 0, bounds violations 0 | — | — |
| **Fresh head-0040 DB, no tenant** | — | **22/22 PASS**, `not_evaluated=[]`, read-only enforced (`observed_transaction_read_only='on'`, `writes_issued=false`) | — |
| **Clean fixture / matrix / F6 / W3** (committed tests, my targeted run): `test_clean_fixture_all_gates_pass` 22/22; `test_real_writer_gate_matrix` (serial-only, lot, TO DAP, import — each 22/22); `test_real_writer_gate_evidence` (WIP + cost-version, full 22 each); `test_worker_reconcile_balances_evidence` | passed | phase3 dir **23 passed** | worker evidence asserts `over_committed_balances >= 1` on the COMPLETE-backorder clean fixture |

**Worker key-level check:** serial-only 0 and lot 0 (above); on the old under-restock probe (real R1 flow) the worker
reports `{balances:1, over_committed_balances:1, availability_mismatch:0, detail_balance_mismatch:0}` where the key
has on-hand 2 / committed 4 / backordered 2 — i.e. only genuine key-level over-commit is counted. The COMPLETE
backorder clean fixture worker evidence and `test_reconcile_balances_job.py` both assert `over_committed_balances == 1`.
`test_phase3_gates.py::test_c06_policy_key_level_onhand_and_genuine_overcommit_negative` covers clean PASS + genuine
no-backorder FAIL with samples (`qty_committed=11`, `key_qty_on_hand=10`, `backordered_commitments=0`) — passed.

**B1 closed.** The root cause line (aggregate-row `qty_on_hand`) is gone; my exact review-14 serial-only and lot
scenarios now pass, and the negative still fails with actionable samples.

---

## 2. M1 — POSTED→REVERSED allowlist — verified

**Fix read.** `0040` `guard_posted_document` reversal branch (`0040:180-197`) now computes `v_changed` and allows only
`{status, scope, updated_at, updated_by, version}` (+ trigger args); otherwise raises
"POSTED -> REVERSED may only change status/scope/audit columns…". `scope` is required by `cost_revaluation` reversal.
Terminal rows remain frozen; non-status edits while POSTED are blocked by the existing allowlist; DELETE denied;
maintenance override path unchanged.

**Independent probe** (fresh tenant, real adjustment create→submit→post via API, then direct SQL):

| Attempt | Result |
|---|---|
| `UPDATE inventory_adjustment SET status='REVERSED', memo='silent-edit'` | **rejected**: "…POSTED -> REVERSED may only change status/scope/audit columns…"; row still POSTED |
| `UPDATE … SET status='REVERSED', updated_at=now(), version=version+1` | **allowed** (plain reversal status+audit) |
| `UPDATE costing.cost_revaluation SET status='REVERSED', scope='{"reversal_transaction_id":"abc"}'` on a POSTED row | **allowed**; scope written |
| `UPDATE cost_revaluation SET status='REVERSED', reason='silent-edit'` | **rejected** (same message) |
| `UPDATE cost_revaluation SET scope=…` while staying POSTED | **rejected** ("immutable after posting: only POSTED -> REVERSED…") |

I re-ran my full review-14 W4 probe at this head: adjustment API PATCH 409, POSTED update/delete blocked, maintenance
override allowed + audit row, API reverse 200 → status REVERSED, cost_variance OPEN→CLOSED only, append-only override
+ audit, TO identity frozen after approval, identity override allowed, whitespace GUC blocked — all still pass, so the
allowlist did not break the real reversal/scope writers. `test_0040_phase3_closure.py` (3 tests) passes in the
migrations suite. (DB-level note unchanged: a bare status flip at SQL level is still possible without a compensating
transaction — triggers cannot verify the ledger reversal; the API writer is the enforcement point. This is the same
documented boundary as before, not a new finding.)

---

## 3. M2, M4, M8, M9 — verified

- **M2 (cost_variance period):** `test_landed_cost_true_up.py::test_actual_higher_posts_positive_t06_variance` now
  asserts `row["fiscal_period_id"] is not None` and `== txn["fiscal_period_id"]` (`:128-129`); passed in targeted run.
  `test_phase3_gates.py::test_c20_cost_variance_fiscal_period_gate` covers clean 0, a NULL-period inserted variance →
  C-20 FAIL (`variance_total=1, null_period=1`, sample = the row), and a fresh fixture with a correctly-written row →
  PASS; passed. (My earlier independent T-06 writer probe and NULL→2-violation probe remain consistent.)
- **M4 (availability note / key-level worker):** `handlers.py` docstring + SQL now state `qty_available` is a generated
  column and `availability_mismatch` is a schema-shape invariant (always 0 on a healthy DB; not over-commit evidence);
  the meaningful metric `over_committed_balances` is key-level (reads `key_onhand` over ON_HAND aggregate+lot+serial).
  My worker runs: serial-only 0, lot 0, under-restock/backorder 1; clean-fixture worker evidence asserts ≥1; job test
  asserts `over_committed_balances == 1` on the COMPLETE over-commit. The test asserts `availability_mismatch == 0`
  still (documented as the invariant). Good.
- **M8 (docs):** `gates.md` has a "HISTORICAL SNAPSHOT (head 0039) — superseded by OPEN-DECISIONS" banner and its C-05
  row now says `qty_committed`/`expiry_date` retired + lot-master expiry, C-06 row says key-level gate; `fiscal-c02b.md`,
  `serial.md`, `counts.md`, `costing.md`, `manufacturing.md`, `imports.md`, `transfers-commitments.md`, `baseline.md`
  carry post-0040 banners ("historical statements … superseded"). I found no unqualified stale "C-06 report-only" /
  "C-05 unowned" claim outside the labelled historical sections; `PHASE3-STATUS`/`PHASE3-EXIT` now say 22/22 only on
  clean fixture, fresh DB and committed real-writer tenants (WIP, cost-version, serial-only, lot, TO, import).
- **M9 (test hygiene):** `test_0040` now checks the actual compiled name `ck_serial_number_ck_serial_specific_cost`
  in metadata SQL text and on the fresh/downgrade DB (grep confirms at `:129-131` and `:200`); dedicated
  `test_c10_balance_value_projection_detects_balance_value_corruption` corrupts a balance value (+7) → C-10 FAIL with
  non-empty sample, restores → PASS; C-06 policy failure samples asserted non-empty. All passed in my targeted /
  migrations runs.

**M5/M6** remain accepted as recorded: no preflight for the destructive 0040 drops (dirty 0039 loses the 7 retired
values; downgrade restores shapes not data; user-authorized/fresh rebuild); `app.immutable_maintenance` is a
trusted-DB-operator session GUC with every override written to append-only `platform.audit_event`
(`platform.reject_mutation` not relaxed) and no application path setting it. **M7** is labelled: OPEN-DECISIONS §5/§8a
and PHASE3-EXIT §1a now state the repo guard is deliberately stricter than the cited NetSuite statements
(transfer quote = Use Item Cost as Transfer Cost; void quote = GL-impact changes; repo freezes all identity/qty
fields and all posted-document columns; compensating reversal transactions instead of zeroing void); no parity claim.

---

## 4. Amended 0040 and regression

**0040 amended in place** (trigger body only — M1 allowlist; no catalog change): fresh `alembic upgrade head` →
`0040_phase3_closure` (40 revisions); oracle unchanged **288 tables / 868 FKs / 830 unique/PK / 561 checks / 1263
indexes / 48+3 partitions**; baseline counts unchanged: `core_tables=87/87 core_partitions=57/57
migration_fks=43/43 installed_fks=303/303`, **35/35 probes ok**, FK 260+43=303, RLS 87 with/0 without, 174 policies;
`validate_model.py` 51/51; chain 40 ending 0040; parallel plan migrations=40. Contract artifacts **unchanged** from
review 14 (sha256 match: runtime OpenAPI, openapi json/yaml, contract-runtime-diff.json): export current, generate
`--check` fresh, lint PASS 0/0, diff `ok: true` (live ops 1262, aggregate 1273, 11 declared-not-mounted). New 0040
trigger bodies are active on my fresh DB (M1 probe above).

**Suites (my runs, head 0040, own container; `-o addopts=''` where noted):**

| Run | Result |
|---|---|
| `pytest app/tests/migrations` alone, sequential | **90 passed**, 0 failed, 0 skipped (186s) |
| `pytest app/tests/unit` alone, sequential | **894 passed**, 0 failed, 0 skipped |
| `pytest app/tests/migrations app/tests/contracts app/tests/unit` (repo default `-n auto --dist loadfile`), twice | **1141 passed, 1 skipped, 0 failed** both times; the single skip is `test_0001_0002_0003.py::test_upgrade_downgrade_roundtrip_on_empty_database` ("Postgres unavailable or role cannot CREATE DATABASE") — a transient temp-DB `CREATE DATABASE` failure under xdist concurrency; it passes in the migrations-only run (90/90). Not a test weakening. |
| Targeted: `integration/phase3`, `integration/inventory_ledger`, `integration/procurement`, `invariants`, `unit/core_services/jobs`, `unit/inventory_ledger` | **314 passed, 1 skipped, 0 failed**; skip is the known `invariants/test_append_only_privileges.py` "runtime DB roles not bootstrapped" (pre-existing, role env) |
| `integration/phase3` | **23 passed** (20 gate tests incl. C-06/C-10/C-20 negatives + F6 WIP/cost-version full-22 + W3 worker + real-writer matrix) |
| Full `app/tests/integration`, `-n 4 --dist loadfile` | **552 passed, 7 failed, 4 skipped** (563 collected) — exactly the 7 known unrelated failures: platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1 |
| Full `app/tests/integration`, default `-n auto` | 551 passed, 8 failed, 4 skipped — the 7 known + `platform_config::test_history_blocks_even_zero_or_reversed_balances` failing with `CONFIGURATION_BUSY`; that test (and `test_unposted_cost_configuration_blocks_change`) passed standalone (`2 passed`). Same known xdist tenant-config concurrency flake recorded in REVIEW14-FIXES; no code defect. |

**No test weakening found.** Counts only increased (phase3 19→23; `test_phase3_gates.py` 17→20; full integration
548→552; new matrix test; F6 upgraded from targeted checks to full 22; C-06/C-10/C-20 negatives added). Changed
expectations reflect the intentional allowlist/worker/C-06 semantics and the schema retirements; no assertions were
removed to hide a failure, no new xfail/skip; the only skips are the pre-existing roles skip and the xdist
temp-DB-creation flake above.

---

## 5. Exit assessment

**Phase 3 exit: can now honestly close on the approved fresh-rebuild path** — B1 is closed and independently
reproduced; all 22 C-01..C-21 gates pass on fresh DB, clean fixture, serial-only, lot, transfer-order and import
real-writer tenants and on the WIP/cost-version tenants (committed tests), with the genuine no-backorder over-commit
still failing. The review-13 W1–W5 items remain implemented/decided as verified in review 14; review-14 B1/M1–M4/M7–M9
are fixed/labelled and M5/M6 accepted.

**Accepted residuals / waivers (unchanged; not blockers):**
- W2 fresh-rebuild-only: no production copy / legacy backfill / `audit.after`; legacy 0013 serial history, legacy
  C-02b zeros, NULL fiscal periods, NULL doc numbers not repaired; 0040 dropped-column values irreversibly lost on a
  dirty 0039 upgrade; 0040 amended in place (fresh rebuild or 0039→head re-upgrade for any pre-amendment DB).
- W5 accepted gate exceptions: C-02b pre-cutover all-zero rows; C-04 unbinned remainder; C-15 null legacy document
  numbers; C-20 non-OPEN period refs + unposted landed NULL; C-21 unpublished events; C-19 target-only events;
  C-14/C-16 catalog-only coverage; C-09/C-13 informational metrics; C-17 declared extension states.
- W4 family scope: append-only facts + listed ledger/costing/count/TO documents; `wip_transaction`, `assembly_build`,
  `assembly_unbuild` and procurement header families keep prior behaviour; maintenance GUC trusted-DB-operator,
  audited.
- M5 (no preflight for destructive drops), M6 (GUC not privilege-gated); external scheduler/RQ topology (worker CLI
  run is the observation evidence); D-13 reporting follow-up; frozen `build_model.py` dev residual; 7 pre-existing
  unrelated integration failures; DB-level status flip cannot enforce a reversal transaction (API writer is the
  authority).
- Do not claim NetSuite parity or legacy-data coverage.

---

## 6. Hygiene

Container `inv-p14a-pg-2026` (`127.0.0.1:55466`, `inventory_test`) + `inv_p14a_probe` removed; scratch under `/tmp`
only (`p14a_w1_probe.py`, `p14a_w4_probe.py`, `p14a_c06_serial_probe.py`, `p14a_m1_probe.py`, logs/JSON). `HEAD`
`8058075`; `git status --short` = 187 entries before/after (report inside existing untracked tree); **no
commit/push**; no production DB; `inv-s0-gate` and `audit.before.json` untouched. Contract hashes re-verified unchanged
after the diff run. Only this file was written by me.

**Bottom line:** review-14 B1 is fixed and independently confirmed (serial-only and lot real-writer tenants 22/22,
genuine no-backorder over-commit FAIL with non-empty samples, worker key-level `over_committed_balances` 0/0/1 as
expected); M1 allowlist is real (memo edit on reversal rejected, plain reversal + `scope` allowed); M2/M4/M8/M9 are
fixed/tested/documented; 0040's amendment keeps catalog/oracle/baseline unchanged; suites reproduce (90/158/894,
phase3 23, targeted 314 pass/1 skip, full integration 552/7 known/4 skip with `-n 4`). **Phase 3 can close on the
fresh-rebuild path with the documented residuals; no blockers or open actionable minors remain.**
