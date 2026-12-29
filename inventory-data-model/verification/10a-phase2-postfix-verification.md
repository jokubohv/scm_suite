# 10a — Focused post-fix verification of Phase 2 review 10 (MAJOR-1, MINOR-1/2)

**Reviewer:** `phase2-reviewer` (task-21; independent of the coder)
**Date:** 2026-12-24 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2 working tree
**Scope:** focused re-verification of the fixes for `10-phase2-slice3-exit-review.md`: `0035` negative-`snapshot_qty`
preflight, the regression tests, and the `PHASE2-EXIT.md` / `PHASE2-STATUS.md` / `SLICE-3.md` wording; confirm whether
Phase 2 structural exit may close on the approved fresh-rebuild path with the lead-accepted I-05 exception.
**Write scope:** I wrote only this file. No other edits, no commit, no production DB/credentials.

---

## 0. Verdict

**PASS — review 10 findings are resolved; the Phase 2 structural exit may close on the approved fresh-rebuild path
with the lead's explicit I-05 exception recorded.**

| | Count |
|---|---:|
| Open BLOCKER / MAJOR / MINOR from this verification | **0 / 0 / 0** |
| Review-10 MAJOR-1 | **RESOLVED** |
| Review-10 MINOR-1 | **RESOLVED** |
| Review-10 MINOR-2 | **RESOLVED** |

Remaining is only the explicitly accepted residual: pre-existing I-05 0010/0009 metadata↔DDL drift
(missing/extra checks, generated `qty_available`, names/column order) — correctly documented in `PHASE2-EXIT.md`
§3 #7 and now requiring the lead's recorded sign-off. With that exception, all Phase 2 structural exit criteria that
are claimed for the fresh-rebuild path are met; C-03..C-13/C-18..C-21, writer population, real data and scheduling
remain unclaimed Phase 3/residual work.

---

## 1. Changed files and what I verified

Only 5 coder files changed since review 10 (mtimes after 23:34; no writer/service/Phase 3 files; HEAD still `8058075`):

| File | Change | Verified |
|---|---|---|
| `app/migrations/versions/0035_fields_fks_identity.py` | Negative preflight now queries `counts.inventory_count_line` (`:425-432`), with a comment that `counts.inventory_count_snapshot` has no such check and is not blocked | Correct table; message names `counts.inventory_count_line` |
| `app/tests/migrations/test_0035_fields_fks_identity.py` | Dirty test now seeds a negative **count line** (`:1180-1194`) and asserts `counts.inventory_count_line: 1 negative snapshot_qty row(s)` (`:1209`); new regression `test_dirty_0034_negative_count_line_fails_preflight_before_ddl` (`:1236-1290`) seeds a negative count line only, asserts preflight, no `CheckViolationError`, version 0034, tautology intact, no new columns | 21 passed with DB; new test is real and targets the constrained table |
| `inventory-data-model/phase2/PHASE2-EXIT.md` | Verdict qualified ("pending … lead acceptance of the I-05 residual"); exit row changed to "Met for 0033–0036 additions + FK/unique/PK/index semantics; exact-name/column-order parity NOT met" (`:34`); §3 #7 expanded (`:84-102`) with generated `qty_available`, missing/extra checks, 4 FK names, 6 PK/unique names, 19/20 check-name mismatches, 2 column-order diffs; "11 new checks + 1 replaced" (`:50-51`); stale-doc list and non-exhaustive FK residual list updated (`:72-77`, `:112-120`) | Matches my independent audit in review 10 exactly; no remaining overstatement |
| `inventory-data-model/phase2/PHASE2-STATUS.md` | Slice-3 status: MAJOR-1 fixed, MINOR-1/2 addressed, I-05 lead sign-off pending, exit wording qualified | Consistent with EXIT |
| `inventory-data-model/phase2/SLICE-3.md` | Review-10 follow-up section; tests 76 / 0035 21; residual metadata drift expanded | Consistent; no conflicting claim |

No new findings introduced by the fixes. The only difference in reported test counts is environmental: my earlier
independent integration run was 437 passed / 7 failed / 0 skipped vs the coder's 433/7/4 (the 4 conditional skips
executed here); the 7 failures are the same pre-existing, unrelated 400-vs-422/outbox-partition tests. No new failures.

---

## 2. Independent verification evidence

### 2.1 Negative count-line scenario (fresh disposable Postgres 17.12, `inv-p2pf-pg-4b9c`, port 51720)

DB `inv_p2pf_dirty`: `alembic upgrade head` → `downgrade 0034_posted_link_headers` → seed core + one count + one
`counts.inventory_count_line` with `snapshot_qty = -1` (**snapshot table has 0 rows**) → `upgrade head`:

- exit 1; `Phase 2 structural preflight failed` present; **`counts.inventory_count_line: 1 negative snapshot_qty row(s)`**
  named; `no DDL was executed` present;
- **no `CheckViolationError`**, no `ck_inventory_count_line…` ADD-CHECK failure text;
- `alembic_version` stays `0034_posted_link_headers`; **full `pg_dump --schema-only` byte-identical** to the pre-upgrade
  legacy dump; tautology `snapshot_qty = snapshot_qty` still installed; no new snapshot/worksheet columns;
- the negative count-line row was accepted by the legacy 0034 catalog (tautology) before the upgrade.

No over-blocking: after setting the count line to 0 and adding a negative row **only** in
`counts.inventory_count_snapshot`, `upgrade head` **succeeded** to `0036_default_partitions`; the negative snapshot row
was left untouched (no such constraint/check exists on that table). This matches the fixed code comment.

### 2.2 Tests / validators after the fix

| Command | Result |
|---|---|
| `pytest app/tests/migrations/test_0035_fields_fks_identity.py -q` (DB) | **21 passed** in 36.62 s |
| `pytest app/tests/migrations -q` (DB) | **76 passed** in 121.27 s (0033 23, 0034 24, 0035 21, 0036 3, exit gates 2, chain 3) |
| `python tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH** (287 tables, 859 FKs, 827 unique/PK, 551 checks, 1257 indexes, 48 costing partitions, 3 default partitions) |
| `python tools/inventory_baseline.py …` (fresh head `inv_p2pf_head`) | alembic **match**, core tables **86/86**, partitions **57/57**, migration-only FKs **43/43**, FKs **294/294**, probes **38 ok / 0 unavailable / 0 error** |
| `python -m app.migrations.chain_guard --require-complete` | **OK** (36 revisions) |
| `tools/feature_sets.py validate` / `tools/check_parallel_plan.py` | OK, 0 warnings / OK |
| `ruff check app/migrations/versions/0035_fields_fks_identity.py app/tests/migrations/test_0035_fields_fks_identity.py` | **All checks passed** |
| `git rev-parse --short HEAD`; staged files | `8058075`; 0 staged; no commit |

The fixed `0035` preflight was also re-read in source: `:425-432` queries `counts.inventory_count_line`; the message is
`counts.inventory_count_line: N negative snapshot_qty row(s)`; `counts.inventory_count_snapshot` is no longer checked
for negative `snapshot_qty` (correct: no new check targets it). The dirty test and new regression test both seed the
count line, and the regression asserts the absence of `CheckViolationError` and of DDL outcomes.

### 2.3 Documentation accuracy (I-05 exception)

I re-compared `PHASE2-EXIT.md` §3 #7 with the review-10 independent audit; it now states exactly:

- `inventory_balance.qty_available` is generated in `0010_ledger_balances.py:39` vs plain metadata;
- metadata `ck_balance_on_hand` absent from 0010 DDL; installed `ck_balance_lot_committed` (`0010:96`) and
  `ck_commitment_released_qty` (`0009:46`) absent from metadata;
- 4 FK names (3 balance tenant FKs + 1 63-char truncated), 6 PK/unique names on the three balance tables, 19 metadata
  check names absent / 20 installed check names extra, 2 column-order diffs;
- the oracle pins installed names and the reconciliation test compares **semantics** (plus new check names) only;
- closing I-05 requires a follow-up regenerating 0010/metadata from one source.

This is accurate and no longer overstates "installed expected schema/FKs match". The exit table row is explicitly
qualified, and the verdict says "pending … lead acceptance of the I-05 residual". The "11 new checks + 1 replaced"
wording, the added stale references (`00-CONSOLIDATED.md:61`, `STATUS.md:54`, `README.md:30`), and the expanded
non-exhaustive FK list all match what I found in review 10.

---

## 3. Disposition of review 10 findings

| Finding | Status | Evidence |
|---|---|---|
| **MAJOR-1** negative `snapshot_qty` preflight targeted `counts.inventory_count_snapshot`; test seeded wrong table | **RESOLVED** | `0035:425-432` now `counts.inventory_count_line`; dirty test seeds line (`:1180-1194`) and asserts line message (`:1209`); new regression test (`:1236-1290`); independent repro in §2.1: clean preflight, no `CheckViolationError`, no DDL, version 0034, identical schema dump; snapshot-table-only negative row does not block upgrade |
| **MINOR-1** exit said "installed expected schema/FKs match — Met" while 0010/0009 drift was under-described | **RESOLVED** | `PHASE2-EXIT.md:34` qualified; §3 #7 (`:84-102`) lists generated column, missing/extra checks, FK/PK/name and column-order drift; verdict and status qualify lead acceptance; accurate against my audit |
| **MINOR-2** "12 new checks" wording; incomplete stale-doc and residual-FK lists | **RESOLVED** | `PHASE2-EXIT.md:50-51` "11 new checks + 1 replaced"; stale list now includes `00-CONSOLIDATED.md:61`, `STATUS.md:54`, `README.md:30`; FK residual list says "not exhaustive" and adds `inventory_adjustment.reason_code_id` + costing links |

No mandatory code fix remains.

---

## 4. I-05 exception and Phase 2 exit recommendation

**Is the exception acceptable?** Yes, as an **explicit, lead-recorded risk acceptance**, not as silent parity:

- The drift is **pre-existing** (0010 hand-written balance DDL / 0009 check), not introduced by 0033–0036; all new
  objects (fields, 11 checks + replacement, 33 FKs, 3 doc-number indexes, allocation identity, defaults/functions) exist
  in metadata and catalog with exact names/definitions.
- What matches: FK **semantics** (815 metadata + 44 migration-only = 859; 294 core; 43/43 by name/definition),
  unique/PK **semantics** (827), explicit indexes (all metadata indexes installed + exactly 28 known extras), tables
  and column sets. What does not: exact names/column order, the generated `qty_available` definition, and the balance/
  commitment check set (3 semantic check differences) — all enumerated in §3 #7.
- The user approved a disposable-data fresh rebuild; the plan's literal "installed expected schema/FKs match" is
  therefore **not literally met by name/column order** but the structural gate and all new schema are. That is exactly
  the kind of residual a lead can accept as a documented exception, provided (a) the acceptance is recorded in
  `PHASE2-EXIT.md`/`PHASE2-STATUS.md` next to the exit verdict, and (b) a follow-up (I-05) is opened to regenerate
  0010/metadata from one DDL source (and add `ck_balance_on_hand` / reconcile `ck_balance_lot_committed`,
  `ck_commitment_released_qty`, `qty_available`).
- I recommend recording acceptance with wording such as: "Phase 2 structural exit is closed for the approved
  fresh-rebuild path, with pre-existing I-05 0010/0009 exact-name/column-order/check/generated-column drift accepted as
  a documented deferred exception (follow-up I-05); it is not a claim of exact metadata↔installed parity, real-data
  zero checks, or Phase 3 completion."

**Exit conclusion:** with MAJOR-1 fixed, MINOR-1/2 addressed, and the lead's I-05 exception recorded, **Phase 2
structural exit may close on the approved fresh-rebuild path**. Keep unclaimed: C-03..C-13/C-18..C-21, writer-side
population, real-copy data checks (waived), partition-maintenance scheduling, non-C-14 FKs, posted-immutability
triggers (explicitly deferred per plan, `GAP-REMEDIATION-PLAN.md:266-267`), and I-05 itself as a follow-up.

---

## 5. Coverage / limits

Checked: the 5 changed files; fixed preflight query + message; both dirty/regression tests; independent 0034
negative-count-line and snapshot-only-negative scenarios; 0035 21 + full migration 76; oracle/baseline/chain/
feature_sets/parallel-plan/ruff; exit/status/slice-3 wording vs my review-10 audit; git hygiene. Not re-run: full
unit+contracts/integration suites (unchanged code; prior independent runs 1018/1 and 437/7/0 stand), real data
(waived), C-03..C-13/C-18..C-21, Phase 3 writers. Container `inv-p2pf-pg-4b9c` and DBs were removed; `inv-s0-gate`
and other stacks untouched.

**Bottom line: PASS — review 10 MAJOR-1 and MINOR-1/2 resolved; no new findings. Phase 2 structural exit may close
for the approved fresh-rebuild path once the lead records the explicit I-05 0010/0009 drift exception (and a
follow-up for I-05).**
