# Phase 3 — missing writers, data repair & rebuild: FINAL status (fresh-rebuild path)

**Status:** **CLOSED on the fresh-rebuild path** (2026-12-25, task-38 decision owner) · **Head:** `0040_phase3_closure` (40 revisions) · **Baseline:** `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree.
**Authority:** [GAP-REMEDIATION-PLAN.md](../GAP-REMEDIATION-PLAN.md) Phase 3 + C-01..C-21; NetSuite decisions in [DECISIONS.md](DECISIONS.md); **binding open-item decisions in [OPEN-DECISIONS.md](OPEN-DECISIONS.md)**; formal disposition in [PHASE3-EXIT.md](PHASE3-EXIT.md).
**No commit/push; no production DB; SCM data disposable (fresh rebuild path).**

## Verdict

**Phase 3 is closed on the approved fresh-rebuild path (the user waived a real copy).** All 22 C-01..C-21 gates pass on a fresh head-0040 database, the seeded clean fixture and committed **real-writer** tenants (WIP, cost-version, serial-only, lot, transfer-order, import — each 22/22); the 11 MAJORs from review 11 remain resolved; reviews 12/13 are PASS WITH MINOR on the delivered slices and **review 14's CHANGES REQUIRED (B1 C-06 policy false positive) is fixed in task-40 and independently re-verified **PASS (0 BLOCKER / 0 MAJOR / 0 open actionable MINOR) in review 14a / task-41**** (see [OPEN-DECISIONS.md](OPEN-DECISIONS.md) §8a, [PHASE3-EXIT.md](PHASE3-EXIT.md) §1a). Every open item from review 13 §7.2 is now either **implemented** (W1 field ownership/retirement, W3 worker-run evidence + F3, W4 posted immutability, F1/F2/F4/F5/F6, N1–N3, R1, I-05 schema) or **explicitly accepted with rationale** (fresh-rebuild-only W2, the W5 report-only exceptions, the frozen Phase-2 model-pack generator). The decision record is [OPEN-DECISIONS.md](OPEN-DECISIONS.md).

**Do not claim:** NetSuite parity; legacy-data remediation; a production-copy/full-copy `audit.after`; a long-running in-process scheduler; "all C gates have no exceptions". See [PHASE3-EXIT.md](PHASE3-EXIT.md) for the exact residual list.

## What landed (Phase 3A/3B, then closure 0040)

| Workstream | Delivered | Decisions |
|---|---|---|
| Counts / consigned | snapshot `uom_id` + `qty_class=ON_HAND` writer, ON_HAND-only positions, snapshot consistency, approval zero/negative guard, owned T-20 signed variance, zero-variance POSTED null txn, **consigned counts via T-23**, reject/recount/recalc, CYCLE scope, no public cancel | D-05/D-12/D-15 |
| Transfers / commitments | whole-line TO fulfillment/receipt (no partial line), DAP-source/EXW-destination in-transit, `inventory_in_transit` derived, dest on-order, stage links, multiple T-11 receipts, RECEIVED completion, close/receive guards, qty_closed; allocation writer, derived `qty_committed`/`qty_backordered`, release/reallocate/commit, over-release/over-fulfil guards; **R1 auto-reallocate after an over-allocated fulfilment** | D-02/03/04/09, R1 |
| Costing / value docs | `item_cost` canonical + group-average derived projection; group resolution by location membership/fallback; T-24..T-27 real txns + one cost ledger each; landed bridge idempotent; 7-method enum incl LOT; cost-version atomic supersede + T-24; **balance.value_base owned as detail-truth projection**; **cost-variance period + cost-entry `period_shifted` written & gated** | D-07/08, M-20/M-24, W1/F2 |
| Manufacturing/WIP | T-19 value-only close (0 qty + residual value) both paths; WO component commitments consumed/released; T-15..T-19 + lifecycle events; real-ledger fixture; C-19 | M-22 |
| Imports | real T-07 per valid row, deterministic numbers, batch/row→adjustment/txn links, savepoint/idempotency/retry, batch invariants, unsupported types 422, legacy fake-POSTED reset; **N1/N2/N3 fixed** | R-01/R-08/M-21/D-10/C-12 |
| Fiscal gate | resolves `platform.fiscal_period` by date; OPEN only; CLOSED/LOCKED/AMBIGUOUS/no-period 409; AUTO-YYYY-MM default calendar; closed-period shift; backdating frontier; reversal rules; writes period/backdate/period_shifted on txn + cost entries + landed + variance | M-23/C-20/F2 |
| Serial projections | 0039 triggers write bins, IN_TRANSIT at D-02 holder, T-11 destination, removal SCRAPPED, allocation COMMITTED/RELEASED, history from/to bins; C-08 helper wired | M-18/C-08 |
| 22-gate runner | `tools/phase3_checks.py`: C-01..C-21 all gated, read-only; C-08 wired; positive/negative fixtures; real-writer smoke; **F1 predicate fixed; C-05 lot master; C-06 over-commit-without-backorder gated; C-10 balance value; C-20 variance + period_shifted** | F1/F4, W5 |
| **Closure 0040** | **W1**: drop 7 unowned/legacy columns + 2 indexes + 1 check; V-17/V-18 recreated; **W4**: audited maintenance exception + append-only override + posted-doc guard (POSTED→REVERSED only, DELETE denied) + cost_variance/count/TO guards; downgrade restores shapes | W1/W4 |

## Phase 3 exit assessment (final)

- **Gates:** `tools/phase3_checks.py` → **22/22 PASS**, `not_evaluated=[]`, read-only enforced (`writes_issued=false`), on a fresh head-0040 DB, the clean fixture and real-writer tenants (WIP, cost-version, serial-only, lot, transfer-order, import). Gate integration tests: **23 passed** (20 gate tests incl. B1/M2/M9 negatives + F6 real-writer + W3 worker run + real-writer matrix).
- **W1 unowned projections:** resolved by ownership/retirement/derivation — `inventory_balance.value_base` owned & gated (C-10); `inventory_balance_lot.qty_committed`/`expiry_date`, serial `customer_ref`/`specific_cost` (+ history `customer_ref`), legacy `transfer_order.posted_transaction_id` / line `qty_committed` retired (0040) or derived (lot expiry from lot master; lot committed from active allocations); cost-variance period + cost-entry `period_shifted` written & gated (C-20).
- **W2:** fresh-rebuild-only; no production copy, no legacy backfill, no `audit.after` claim; obsolete baseline probes/claims retired.
- **W3/F3/M4:** seeded `ledger.reconcile_balances` executed through the real worker CLI on a rebuilt DB and committed as test evidence; F3 false positive fixed; `over_committed_balances` is key-level (B1/M4); `availability_mismatch` is a documented generated-column schema invariant; external-scheduler topology documented with the concrete worker command.
- **W4:** posted immutability implemented: append-only facts with an audited `app.immutable_maintenance` override (`platform.audit_event` row), posted ledger/costing docs immutable except `POSTED → REVERSED`, DELETE denied, cost_variance OPEN→CLOSED only, count/TO/TO-line guards; reversal suites pass.
- **W5:** per-item decisions in OPEN-DECISIONS §6; cost-variance period and lot unowned columns closed; over-commit without a backorder gated **at the stock key across aggregate+lot+serial ON_HAND rows (review-14 B1 fixed)**; remaining exceptions accepted with rationale.
- **D-01/D-13/D-14:** no change (partitioning kept; D-13 reporting follow-up recorded; IDs/DDL unchanged).
- **F1–F6, N1–N3, R1:** fixed; **I-05** closed for Phase 3 schema (oracle regenerated; metadata == installed; baseline strict), frozen Phase-2 model-pack generator accepted as dev-tool residual.

## Verification at head 0040 (fresh disposable Postgres 17)

Container `inv-p3dec-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55464`, DB `inventory_test`); removed after the run. Exact commands/results are in [PHASE3-EXIT.md](PHASE3-EXIT.md). Summary:

- `alembic upgrade head` → **`0040_phase3_closure`** (40 revisions); downgrade → 0039 → re-upgrade works.
- Oracle (`tools/phase2_oracle.py --check`): **ORACLE MATCH** — 288 tables / 868 FKs / 830 unique-PK / **561 checks** / **1263 indexes** / 48 costing + 3 default partitions.
- Baseline (`--no-row-counts --strict`): exit 0 — 87/87 tables, 57/57 partitions, 43/43 migration FKs, 303/303 installed FKs, **35/35 probes ok** (0 unavailable/error/rows), RLS 87 with / 0 without.
- `validate_model.py`: 51/51; coverage 87/87. `chain_guard`: OK 40; parallel plan/feature sets: OK.
- Contracts: builders + `app.contracts.cli generate --check` fresh, lint PASS (0/0), runtime 984/1262, aggregate 994/1273, runtime diff `ok`.
- Suites (final counts in PHASE3-EXIT): migrations **90**, contracts **158**, unit **894** all pass; full integration **552 passed / 7 known pre-existing failed / 4 skipped**; targeted Phase 3 **23 passed** (after review-14 B1/M1–M4/M7–M9 fixes).

## Residual / accepted (see OPEN-DECISIONS §6/§10 and PHASE3-EXIT §4)

Fresh-rebuild-only (no legacy data remediation); C-02b legacy all-zero rows, C-04 unbinned remainder, C-15 legacy null doc numbers, C-20 non-OPEN-period refs + unposted-landed NULL periods, C-21 unpublished events, C-19 target-only events, C-14/C-16 catalog-only tests, C-09/C-13 informational/C-17 declared extension states; W4 does not guard every non-ledger document family (wip/build/unbuild/procurement headers keep prior behaviour); maintenance override is a session GUC + audit_event (no admin CLI); frozen Phase-2 FK appendix/`build_model.py` regeneration is follow-up; D-13 reporting read-model follow-up. **Not a NetSuite parity claim; does not cover legacy data.**

## History (unchanged records)

- Review 11: CHANGES REQUIRED — 1 BLOCKER / 5 MAJOR / 11 MINOR; all 5 MAJORs fixed and re-verified in 11a (0 new MAJOR/BLOCKER).
- Review 12 (imports + baseline): PASS WITH MINOR (0 BLOCKER/MAJOR).
- Review 13 (final exit review, head 0039): PASS WITH MINOR for the delivered slice; literal exit NOT MET pending W1–W5 decisions. **Those decisions are now recorded/implemented in task-38** ([OPEN-DECISIONS.md](OPEN-DECISIONS.md)); reports: [review 11](../verification/11-phase3-review.md) · [11a](../verification/11a-phase3-postfix-verification.md) · [review 12](../verification/12-phase3b-imports-baseline-review.md) · [review 13](../verification/13-phase3-exit-review.md).
- Workstreams: [counts](counts.md), [transfers-commitments](transfers-commitments.md), [costing](costing.md), [manufacturing](manufacturing.md), [imports](imports.md), [fiscal-c02b](fiscal-c02b.md), [serial](serial.md), [gates](gates.md), [baseline](baseline.md).
- **Next:** Phase 4 not started; no commit/push/production DB. Closure independently verified by review 14 (`task-39`) and post-fix 14a (`task-41`, PASS).
