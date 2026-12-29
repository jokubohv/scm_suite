# Phase 3B — fiscal period gate (M-23 / C-20) + C-02b detail value allocation, task-33

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.

**Status:** implemented + tested on a disposable Postgres 17; no commit, no production DB.
**Date:** 2026-12-24 · **Base:** `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree.
**Head:** unchanged **`0038_import_batch_links`** — **no migration / schema change** (all columns already
existed since 0008/0011: `inventory_transaction.fiscal_period_id`, `is_backdated`,
`backdated_original_date`, `period_shifted`; `costing.cost_ledger_entry.fiscal_period_id`;
`costing.landed_cost.fiscal_period_id`; `inventory_transaction_detail.value_base`). No table/FK/
constraint/index change → oracle, expected-head sets, manifests, baseline targets (0038 / 87 / 57 /
43 / 260 / 303) and contracts are unchanged. Authority: GAP Rev 2 **M-23 / C-20 / C-02b**, ARCHITECTURE
§2.6 + R-06, review-11/12 BLOCKER list.

Task-33 adds:
1. the **fiscal-period gate**: every posting resolves the tenant's `platform.fiscal_period` for its
   transaction date, writes `fiscal_period_id` + `is_backdated` / `backdated_original_date` /
   `period_shifted`, rejects CLOSED / LOCKED / missing periods with clear 409 errors, and reverses per
   R-06;
2. **C-02b**: every new physical `inventory_transaction_detail` row carries an allocated
   `value_base` whose sum equals the line `value_base` exactly (proportional to detail qty, rounding
   residual on the last detail; negative values included).

---

## 1. M-23 / C-20 fiscal-period gate

### 1.1 Resolution rules (implemented in `LedgerService._resolve_fiscal_period`)

The tenant's **explicit finance calendar** = `platform.fiscal_period` rows whose `period_key` does not
start with `AUTO-` (the repo-default rows from §1.5).

| Situation | Behaviour |
|---|---|
| Date falls in exactly one explicit period, `OPEN` | Post. `fiscal_period_id` = that period; `transaction_date` unchanged. |
| Date falls in a `CLOSED` explicit period, tenant flag off (default) | **Reject** `409 FISCAL_PERIOD_CLOSED`; nothing written (no txn, line, detail, balance, event, sequence). |
| Date falls in a `LOCKED` explicit period | **Reject** `409 FISCAL_PERIOD_LOCKED` always (the closed-correction flag never unlocks LOCKED). |
| No explicit period covers the date (calendar exists), or date falls in a gap | **Reject** `409 FISCAL_PERIOD_NOT_FOUND` ("no fiscal period covers <date>…"). |
| More than one explicit period covers the date | **Reject** `409 FISCAL_PERIOD_AMBIGUOUS` (lists the period keys). |
| `CLOSED`, tenant flag `inventory.post_to_open_period_when_closed` = true, at least one later `OPEN` period | Post with **period shift**: effective `transaction_date` = earliest `OPEN` explicit period with `start_date > requested` (its `start_date`), `fiscal_period_id` = that period, `is_backdated=true`, `backdated_original_date=requested`, `period_shifted=true`. Lines/details/costing use the shifted date. |
| `CLOSED`, flag on, no later `OPEN` period | **Reject** `409 FISCAL_PERIOD_CLOSED` ("…no later OPEN fiscal period exists…"). |
| Tenant has **no explicit calendar at all** | Repo-default **monthly** calendar `AUTO-YYYY-MM` (§1.5): an `OPEN` period covering the transaction month is materialised if absent; post with `period_shifted=false`. |

The tenant flag is read from `platform.tenant_setting` (namespace `inventory`; key
`inventory.post_to_open_period_when_closed`, also accepts `post_to_open_period_when_closed`; JSON
boolean or `"true"/"1"/"yes"/"on"`), default **false**.

Error codes are new (no schema/enum impact), HTTP **409**, via the existing `ledger_error` / problem
envelope; the message names the period key or the uncovered date. The check runs **after** idempotency
replay (a replay of an already-posted key still returns the existing transaction) and **before** any
valuation/lock/sequence/insert. A rejected posting consumes no ledger sequence (tested: following
successful post gets `ledger_sequence == 1`).

### 1.2 Fields written on `inventory_transaction`

`fiscal_period_id`, `is_backdated`, `backdated_original_date`, `period_shifted` are written at INSERT
(the table is append-only). They are exposed in:
* `GET /inventory-transactions/{id}` → `TransactionOut` (already had the four fields);
* `POST /inventory-transactions` and `/reverse` results (`ActionResult`, extra allowed) + the
  idempotent replay result: `fiscal_period_id`, `is_backdated`, `backdated_original_date`,
  `period_shifted` (additive keys, no contract change).

**Backdating definition (normal posting, target period OPEN)** — a posting is
`is_backdated=true` with `backdated_original_date = requested date` (and `period_shifted=false`) when
its `transaction_date` is **earlier than the tenant's latest existing ledger `transaction_date`**
(`max(inventory_transaction.transaction_date)` before the insert). Equal/later dates, and the first
transaction, are not backdated. This is a tenant-level ledger-frontier approximation of
ARCHITECTURE's per-item "`transaction_date < latest_effective_date(item, cost_object)`"; see §4
residual for the per-item/costing-recalc limit.

**Flag invariants (C-20 / baseline FISC-02)** — `is_backdated ⇒ backdated_original_date IS NOT NULL`;
`NOT is_backdated ⇒ backdated_original_date IS NULL`; `period_shifted ⇒ fiscal_period_id IS NOT NULL`.
A shifted posting is always `is_backdated=true` and keeps the requested date in
`backdated_original_date`; a normal backdated-in-open-period posting keeps `transaction_date` =
requested date and `backdated_original_date` = same date.

### 1.3 Reversal (R-06)

`reverse()` now passes the **original transaction date** (was `utc_now().date()`) and `post()` resolves
the reversal's date/period from the original transaction's `transaction_date`/period:

| Original period | Reversal |
|---|---|
| `OPEN` explicit period covering the original date | Reversal `transaction_date` = **original date**, `fiscal_period_id` = original period; `is_backdated=false`, `backdated_original_date=NULL`, `period_shifted=false`. (A normal reversal is not marked backdated even though the date is earlier than later postings.) |
| Original posted under an `AUTO-YYYY-MM` default period that exists and is `OPEN` | Same as above with the AUTO period (e.g. finance later configured an explicit calendar that does not cover the old date — the historical AUTO period still governs the original row). |
| Original date in a `CLOSED`/`LOCKED` explicit period, or uncovered by the explicit calendar (and no OPEN AUTO period for it), with a later `OPEN` explicit period | Reversal `transaction_date` = earliest `OPEN` explicit period **after** the original date (its `start_date`), `fiscal_period_id` = that period, `is_backdated=true`, `backdated_original_date` = original date, `period_shifted=true`. (R-06 runs regardless of the closed-correction tenant flag.) |
| No later `OPEN` period | **Reject** `409 FISCAL_PERIOD_CLOSED` ("cannot reverse a transaction dated … no later OPEN fiscal period exists"); nothing posted; original balance unchanged. |
| Legacy row with `fiscal_period_id NULL`, tenant has **no explicit calendar** and no AUTO row for that month | Materialise the repo-default `AUTO-YYYY-MM` for the original month; reversal uses the original date (not backdated, not shifted). |

Reversal `fiscal_period_id`/flags are written on the reversal transaction; `reversal_of_transaction_id`
unchanged. `_result` / fresh post results carry the fields.

### 1.4 Costing / other tables' `fiscal_period_id` (scoped, not over-reaching)

* `costing.cost_ledger_entry.fiscal_period_id` = the posting transaction's `fiscal_period_id`:
  * physical lines: `LedgerService.post` passes `fiscal_period_id` into
    `LedgerCostingAdapter.value_line(...)` → `CostingRepository.persist_value_result(...)` (the
    repository already had the parameter; the adapter previously never passed it);
  * value-only documents (T-19/24/25/26/27/28): `record_value_document` now selects
    `inventory_transaction.fiscal_period_id` and passes it to `persist_value_result` for every
    cost entry it writes;
  * `cost_ledger_entry.effective_date` = effective (possibly shifted) transaction date.
* `costing.landed_cost.fiscal_period_id` = the T-26 posting transaction's period, set in
  `CostingService.transition_landed_cost` on the `post` transition (read back from the transaction).
  `DRAFT`/unposted landed costs remain `NULL` (no posting period yet).
* Not changed (residual, §4): `costing.cost_variance.fiscal_period_id` (written by the procurement
  repository via `create_variance`, outside this task), `cost_ledger_entry.period_shifted` (repo
  signature has no flag; stays default false even for a shifted posting — its `fiscal_period_id` and
  `effective_date` already point at the shifted open period), `cogs_adjustment_line.adjusts_period_id`
  (separate period-adjustment concept).

### 1.5 Repo-default monthly calendar for tenants without an explicit finance calendar (deliberate extension)

`platform` exposes no fiscal-calendar provisioning hook for tenants, and every existing tenant/fixture
posts with no `fiscal_period` rows. C-20 requires every posted row to carry a real `fiscal_period_id`.
Decision: when a tenant has **no explicit (non-`AUTO-`) period rows**, the ledger materialises a real
`platform.fiscal_period` row `period_key='AUTO-YYYY-MM'`, `start_date`=first day, `end_date`=last day
of the transaction month, `status='OPEN'` (`INSERT … ON CONFLICT (tenant_id, period_key) DO NOTHING`
then select; same posting transaction, so it rolls back with a failed post), and assigns it. One
AUTO row per month used. Consequences:
* every posted row gets a real `fiscal_period_id` and the flag invariants hold; closed/locked
  rejection is exercised as soon as any explicit period exists;
* **explicit periods always win**: once a tenant has any non-AUTO row, AUTO rows are ignored — a date
  not covered by the explicit calendar is `FISCAL_PERIOD_NOT_FOUND` even if an AUTO row for that month
  exists; AUTO rows are left in place for historical rows (not deleted);
* this is a repo-level default calendar, **not** NetSuite/finance parity and not a finance-owned
  configuration. If finance/lead prefers strict "calendar must be provisioned by finance; unconfigured
  tenant ⇒ `FISCAL_PERIOD_NOT_FOUND`", remove the `_default_monthly_period` branch (and the legacy
  reversal fallback) and seed periods in tenant provisioning/fixtures — existing suites that post
  without periods would then need that seed (they currently all pass thanks to AUTO);
* AUTO rows are distinguishable by the `AUTO-` prefix; an AUTO period forced non-OPEN is rejected by
  the same `_period_block_error` path.

### 1.6 C-20 statements (asserted by `test_fiscal_period_gate.py`)

* every posting (incl. reversals, imports, documents, transfers, value-only, costed) writes a
  non-null `fiscal_period_id` whose period's `[start_date, end_date]` contains the transaction's
  effective `transaction_date` — or is rejected with a 409 and writes nothing;
* posting/reversal into a CLOSED/LOCKED period is rejected by default; missing period & overlap are
  rejected with explicit codes; no sequence/txn/balance/event is written on rejection;
* `is_backdated`/`backdated_original_date`/`period_shifted` invariants above (FISC-02 SQL passes);
* one backdated-open fixture (2026-10-20 after 2026-10-23) and one closed-period-shift fixture
  (CLOSED Oct → OPEN Nov 1, `period_shifted=true`, original preserved), plus one reversal-in-open and
  one reversal-with-shift fixture.

---

## 2. C-02b — detail `value_base` allocation

Implemented in `LedgerService.post` after costing has produced each line's final `value_base` and
before the inserts, via the DB-free pure function `allocate_detail_values(line_value, line_qty,
details)` (`app/modules/inventory_ledger/service.py`):

* **Physical lines (`qty_base != 0`)**: `detail.value_base = round_half_up(line_value * detail.qty_base
  / total_detail_qty, 12 dp)`; the **rounding residual** (`line_value − Σ allocated`) is added to the
  **last detail in line order**, so `Σ detail.value_base == line.value_base` exactly. Negative line
  values/quantities are allocated with the same signed arithmetic (e.g. `-10` over 3 × qty `-1` →
  `-3.333333333333`, `-3.333333333333`, `-3.333333333334`). The allocation uses the detail quantities
  validated to sum to the line qty; line qty 5 value 10 with details 2 + 3 → 4 + 6.
* **Value-only lines (`qty_base == 0`)**: **not** physical allocations — detail values are left as
  supplied. The default zero-qty/zero-value sentinel is still skipped at insert (unchanged), so a
  value-only line's value stays on the line and it is excluded from the C-02b gate. (A value-only
  line whose explicit detail carries a non-zero value keeps it.)
* **Reversal**: reversal movements are built with negated line values and negated detail values;
  re-allocation on the reversal produces the exact negated allocation (residual on the last detail),
  so both the original and reversal lines satisfy C-02b.
* **No UPDATE/backfill**: `inventory_transaction_detail` is immutable/append-only; rows posted before
  this change keep `value_base=0` (documented exception). A fresh rebuild / new postings satisfy
  C-02b; legacy rows are reported by the gate below, not rewritten.
* **C-02b report/gate** (`_c02b_mismatches` in `test_detail_value_allocation.py`): for physical lines
  of a tenant,
  `SELECT … FROM inventory_transaction_line l LEFT JOIN inventory_transaction_detail d … WHERE
  l.qty_base <> 0 GROUP BY … HAVING l.value_base <> COALESCE(SUM(d.value_base), 0)` → must be empty for
  new/fresh rows; an inserted legacy-shaped row (line value 50, detail value 0) is flagged. (Baseline
  `G-03`/C-02 value probe is owned by p3-counts/lead; on fresh postings it should now report 0. It was
  not edited here.)

---

## 3. Files

**Modified**
* `app/modules/inventory_ledger/service.py`: `allocate_detail_values`; `_explicit_fiscal_periods`,
  `_period_covers`, `_period_block_error`, `_post_to_open_period_when_closed`,
  `_default_monthly_period`, `_backdate_flag`, `_resolve_fiscal_period`; `post()` resolves the
  fiscal period before valuation, passes `fiscal_period_id` to `value_line`, allocates detail values,
  inserts the four fiscal columns, and returns the fiscal fields; `reverse()` passes the original
  date; `_result` exposes the fiscal fields (replay).
* `app/modules/inventory_ledger/costing.py`: `value_line(..., fiscal_period_id=...)` → persists
  `cost_ledger_entry.fiscal_period_id`; `record_value_document` reads the transaction's fiscal period
  and persists it.
* `app/modules/costing/service.py`: sets `landed_cost.fiscal_period_id` from the T-26 posting
  transaction on `POST`.

**New tests**
* `app/tests/integration/inventory_ledger/test_fiscal_period_gate.py` — **9 tests**: OPEN + backdated
  flags (and API/replay), CLOSED/LOCKED/missing rejection (parametrized 3) with nothing written /
  no sequence gap, overlapping-period ambiguity, closed-correction shift with tenant flag (+ LOCKED
  never shifts, flag-off rejection, no-later-open rejection), reversal-in-open + reversal-with-shift +
  no-open rejection, default monthly calendar + explicit-calendar precedence, legacy-row reversal
  fallback.
* `app/tests/integration/inventory_ledger/test_detail_value_allocation.py` — **5 tests**: pure
  allocation (positive/negative/rounding/unequal/value-only), costed receipt with lot-split details
  (20/30) + reversal (−20/−30) + C-02b gate, rounding-residual & negative allocation in DB (and
  residual on last detail), value-only line exclusion, legacy-row gate detection + new posting clean.
* `app/tests/integration/costing/test_posting_port_integration.py`: **+1 test**
  `test_cost_ledger_entries_carry_explicit_fiscal_period` (explicit OPEN period → txn + cost ledger
  entries carry it).
* `app/tests/integration/costing/test_costing_api.py`: landed-cost test now also asserts the T-26
  transaction has a fiscal period and that `landed_cost.fiscal_period_id` + both `LANDED`
  `cost_ledger_entry` rows carry the same period.

**No changes** to migrations/head (stays 0038), `design/DATA-MODEL.md`, feature-sets, parallel plan,
oracle snapshot, baseline tool/model (p3-counts/lead-owned), API schemas, contracts (regenerated
fragments remain current: `inventory_ledger --check` stale=false, runtime OpenAPI current).

---

## 4. Tests / evidence (disposable Postgres 17)

Container **`p3-ledger-pg`** (port **55451**, DB `inventory_test`, fresh DB `inv_p3_fresh`), removed
after the runs. `inv-s0-gate` untouched.

| Command (`TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@localhost:55451/inventory_test`, `-o addopts=''`) | Result |
|---|---|
| `pytest app/tests/integration/inventory_ledger/test_fiscal_period_gate.py -q` | **9 passed** |
| `pytest app/tests/integration/inventory_ledger/test_detail_value_allocation.py -q` | **5 passed** |
| `pytest app/tests/unit/inventory_ledger app/tests/integration/inventory_ledger app/tests/integration/costing app/tests/invariants app/tests/concurrency -q` | **268 passed, 1 skipped** |
| `pytest app/tests/integration -q` (final full run, after all changes) | **523 passed, 7 failed, 4 skipped** — the 7 are the same pre-existing unrelated failures (platform_admin, platform_artifacts, platform_boundary ×4, reporting; outbox-partition & 400-vs-422 class), none touch ledger/costing (earlier run before the last 2 tests: 515 passed, same 7 failed) |
| `pytest app/tests/unit -q` | **890 passed, 5 skipped** (882 before + 8 new unit tests) |
| `pytest app/tests/migrations -q` | **85 passed** (unchanged; no migration) |
| `python -m app.migrations.chain_guard --json` | ok=true, 38 revisions, head `0038_import_batch_links` |
| `python tools/check_parallel_plan.py` / `python tools/feature_sets.py validate` | OK (migrations=38, warnings 0) |
| `python tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` (fresh head 0038) | **ORACLE MATCH** 288 tables / 868 FKs / 830 unique-PK / 563 checks / 1265 indexes |
| `inventory_ledger` contract `--check` / `tools/export_runtime_openapi.py --check` | current (`stale=false`) |
| `ruff check` on changed files | all checks passed |

Note: `app/tests/unit/inventory_ledger` + integration ledger = **99 tests** (85 pre-existing + 14 new).
The final full integration run (523 passed) includes the last two additions (ambiguity + legacy-reversal
tests) and the reversal-fallback/auto-status tweaks; the targeted ledger+costing+invariants+concurrency
suite was also re-run afterwards (**268 passed, 1 skipped**).

---

## 5. Residuals / notes for lead

1. **Default AUTO calendar is a repo extension** (§1.5). It is the chosen answer to "missing-period
   behaviour": unconfigured tenant → monthly OPEN `AUTO-YYYY-MM` materialised (every posted row has a
   real period); explicit calendar → strict OPEN-only gate, CLOSED rejected (or shifted with the
   tenant flag), LOCKED always rejected, gaps NOT_FOUND, overlap AMBIGUOUS. If finance wants strict
   "no calendar ⇒ error", flip that branch and seed periods in provisioning/fixtures.
2. **Legacy / full-copy rows**: `inventory_transaction` is append-only → pre-change rows with
   `fiscal_period_id NULL` **cannot be backfilled**; they remain NULL until a fresh rebuild/repair
   (Phase 3 repair/full-copy is still open; baseline FISC-01 stays non-zero on an old copy). Likewise
   old detail rows with `value_base=0` stay 0 (C-02b exception; gate flags them) — no UPDATE/backfill.
   Reversing a legacy row in a no-calendar tenant materialises an AUTO month for its original date
   (tested); legacy rows in a tenant with an explicit calendar but no matching/OPEN period follow the
   R-06 shift / reject rule.
3. **Backdating granularity**: `is_backdated` compares against the tenant's latest ledger
   `transaction_date` (ledger frontier), not per-item `latest_effective_date(item, cost_object)`; the
   `costing.recalculate` job is **not** enqueued on a backdated posting (existing costing
   effective-date/ordering limit noted in review-11 residuals). Flags/period are written and tested;
   cost reordering remains costing's known limit.
4. **Costing tables**: `cost_ledger_entry.fiscal_period_id` and posted `landed_cost.fiscal_period_id`
   are written. `cost_variance.fiscal_period_id` remains NULL (writer is the procurement repository,
   out of scope); `landed_cost` in DRAFT remains NULL until POST; `cost_ledger_entry.period_shifted`
   stays default false for shifted postings (costing repository `persist_value_result` has no such
   parameter; `fiscal_period_id`/`effective_date` point at the shifted open period). Baseline
   FISC-04 (if variances exist) / FISC-05 (draft landed costs) may still report these.
5. **No new C-20/C-02b baseline probe or tool change** (owned by p3-counts/lead). Baseline C-20
   probes FISC-01/02 should be 0 on fresh rebuilds; C-02 detail-value report should be 0 for new
   physical rows. Models/baseline targets stay 0038 / 87 / 57 / 43 / 260 / 303.
6. `import`/document posting paths inherit the gate automatically (they call `LedgerService.post`);
   an import row dated in a CLOSED period fails that row's savepoint → `POSTING_FAILED` → batch
   PARTIAL/FAILED (no change to import code).
7. `period_shifted` correction posting moves the effective `transaction_date` to the target open
   period's `start_date`; the original requested date is in `backdated_original_date` (also on the
   lines/details' `transaction_date` = effective date). No separate GL-intent date column exists on
   the ledger transaction (`backdated_original_date` is the preserved original date).
