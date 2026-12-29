# 11 — Independent review of Phase 3 (tasks 22–25) and the Phase 3 exit gate

**Reviewer:** `p3-reviewer` (task-26; independent of the four coders)
**Date:** 2026-12-24 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Scope:** independent, adversarial review of the Phase 3 workstreams in
[`../phase3/`](../phase3/) — counts/consigned (`counts.md`), transfers/commitments
(`transfers-commitments.md`), costing/value docs/group average/cost versions (`costing.md`) and manufacturing/WIP
(`manufacturing.md`) — plus migration `0037_transfer_stage_links`, test/invariant edits, the lead's contract
integration, and an honest Phase 3 exit assessment against `DECISIONS.md`, `GAP-REMEDIATION-PLAN.md` Phase 3,
C-01..C-21 and review 06/07.
**Authority read:** `phase3/DECISIONS.md` (all D-xx; NetSuite SCM sources listed there), `GAP-REMEDIATION-PLAN.md`
Phase 3 / C-01..C-21 / M-10/M-14/M-16/M-18/M-20/M-22/M-24/R-01/R-02/R-08, reviews `06`/`07`, and the five
handoff reports. External NetSuite wording was re-read only to adjudicate D-05/D-12; it is reference data.
**Write scope:** I wrote only this file. I did not fix anything; no commit/push, no production DB, `inv-s0-gate`
untouched. Disposable container `inv-p3rev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55460`, DB `inventory_test`)
was created for this review and removed afterwards.
**Data premise:** same as Phase 2/3 handoffs — SCM data is disposable, fresh rebuild is the supported path; dirty
upgrade paths were still exercised because the plan requires them.

---

## 0. Verdict

**CHANGES REQUIRED** — **1 BLOCKER, 5 MAJOR, 11 MINOR**.

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **1** | **Phase 3 exit is not met.** The four workstreams are a substantial Phase 3A writer slice, but `R-01`/`R-08`/`D-10` imports still mark rows/batches **POSTED without a real transaction**, `M-23`/`C-20` fiscal period and `M-18`/`C-08` serial projections were not implemented, `C-02b`/`C-04`/`C-05`/`C-17` gates were not delivered, and there is no legacy data repair/rebuild or full-copy evidence. This is unaddressed pre-existing scope (not a regression introduced by tasks 22–25), and no handoff claims otherwise — but the DECISIONS §"Phase 3 acceptance framing" condition "no POSTED row without a real transaction" is literally false in the current tree. |
| MAJOR | **5** | **M1** fulfilling a partially-allocated/backordered commitment after restock (without an explicit `reallocate`) returns a false `409 INVALID_STATE_TRANSITION`; **M2** the count approval guard blocks zero-variance counts on a current zero ON_HAND position, contradicting D-05's zero-variance POSTED promise; **M3** `inventory_balance.qty_backordered` / `AvailabilityOut.backordered` stay `0` while the commitment is backordered (unowned projection, M-08/D-03); **M4** `0037` dirty-upgrade backfills legacy `DESTINATION` in-transit rows as `DAP` at the source while the header becomes `EXW` (D-02 contradiction); **M5** `ledger.reconcile_balances_job` groups details without `qty_class` and is not a full join, so it reports false mismatches whenever IN_TRANSIT stock exists (C-03/G-16). |
| MINOR | **11** | Baseline tool/model stale (86/294 vs 87/299), baseline CNT-03/CNT-04 probes mis-scoped, remaining unowned projections, zero-residual WIP close/header-only CLOSE, T-19 COGS-only cost effect, `released_at` conflation, C-09(c) holder interpretation, costing grain/effective-date limits, counts/count-T-23 API & consignment-domain limits, commit idempotency, stale broad docs. Detailed in §1.3 / §6. |

The four workstreams' **golden paths are correct and unusually well tested**: I re-ran fresh `0037`, the installed
oracle, the full migration/unit/contract/invariant suites and the full integration suite, and independently
reproduced D-02/D-03/D-04/D-05/D-07/D-08/D-12/D-15 behaviour on real Postgres (details in §3/§5). All five MAJORs
are edge/consistency defects or placeholder projections — none is data corruption, a fake POSTED value document, or
a regression of the golden paths. The blocker is the **scope/exit claim**, not a regression.

**Phase 3 exit:** **NOT MET** (see §5). The four delivered workstreams satisfy their main decisions on **seeded
fixtures**, with the exceptions above; the plan's Phase 3 exit additionally requires imports, fiscal period, serial
projections, value-detail allocation decisions, the remaining C gates, legacy repair/rebuild and full-copy evidence.
`C-01/C-02a/C-14/C-16` (Phase 2 gates) and `C-06/C-07/C-09/C-10/C-11/C-13/C-18/C-21` (on fixtures, with the listed
exceptions) are the only C checks with positive evidence. Do not label Phase 3 "zero on all C-01..C-21".

---

## 1. Findings

### 1.1 BLOCKER

#### BLOCKER-1 — Phase 3 exit not met: imports still fake POSTED; fiscal period, serial projections, remaining C gates and repair/rebuild not done

**Evidence (current working tree, independent of handoffs).**
- **Imports (R-01/R-08, M-21, C-12, D-10) are unchanged.** `LedgerDocuments.post_import`
  (`app/modules/inventory_ledger/documents.py:2774-2838`) still calls `create_adjustment(...)` — which only inserts
  a **DRAFT** header (`:930-981`, `INSERT … 'DRAFT'`) — then marks the row `status='POSTED'` (`:2816-2819`) and the
  batch `status='POSTED', success_count=posted` (`:2828-2831`). The batch/row `inventory_transaction_id`/link is
  never written, `adjustment_source` stays `MANUAL`, no `import_batch_id` exists on adjustments (M-21), the
  per-row retry/count semantics of R-08 are unchanged, and all non-`OPENING_BALANCE` import types still become
  generic adjustments. There is **no test** for `/imports` posting in `app/tests/integration/inventory_ledger/`.
  Therefore a `POSTED` import row can exist with **no inventory transaction at all** — the exact R-01/D-10 state the
  plan says must not exist.
- **Fiscal period (M-23/C-20) has no writer.** `grep` over `app/modules` finds no write of
  `fiscal_period_id`, `is_backdated`, `backdated_original_date` or `period_shifted` outside table/schema
  declarations; `LedgerService.post` never resolves or checks a period. The only `fiscal_period_id=` occurrence is an
  uncalled helper parameter in `costing/service.py:1256-1266`. Closed/locked periods still do not block posting; the
  backdated/reversal fixtures do not exist.
- **Serial projections (M-18/C-08) have no writer.** `grep` over `app/modules/traceability` and
  `app/modules/inventory_ledger` finds no write of `serial_number.current_bin_id`, `serial_number_history.from_bin_id`
  or `to_bin_id`; IN_TRANSIT serial state/allocation-event handling was not added, and no C-08 gate was delivered.
- **C-02b/C-04/C-05/C-17 not delivered.** Detail `value_base` is still `0` on costed receipts (details are inserted
  before/without the computed line value; `service.py:470-495`), so C-02b remains report-only with no allocation
  implementation. There is no new bin-conservation gate (C-04), no lot-projection gate (C-05; `inventory_balance_lot`
  `qty_committed`/`expiry_date` remain unwritten), and no explicit C-17 legal-state gate beyond the Phase 2 CHECKs.
  `test_balance_equals_sum_lines.py` is still **line-grain** (`:21-50`), not the corrected detail grain.
- **No legacy repair/rebuild or full-copy evidence.** The handoffs are fixture/API-level writer tests only; there is no
  R-02 legacy-POSTED-document inventory, no repair/reset script, no `audit.after`, and no fresh-full-copy run
  (the plan's Phase 3 exit requires "seeded fixtures **and a full copy**"). The final decision/acceptance in
  `DECISIONS.md:89` ("no POSTED row without a real transaction, no orphan/unowned projection") is therefore not
  satisfied by the current tree.

**Why BLOCKER.** This is the Phase 3 **exit** condition, not a nice-to-have. The four handoffs only claim their four
slices ("writer repairs"), and they are honest about that; the review is of "Phase 3 team work **and the exit gate**",
so an exit claim cannot be signed while R-01/D-10 remains live. The lead should either (a) explicitly re-scope and
name "Phase 3 exit = not attempted; delivered Phase 3A + remaining Phase 3B" and keep the exit open, or (b) assign the
imports/fiscal/serial/remaining-C work before closing. Do not present the four workstreams as Phase 3 exit.

---

### 1.2 MAJOR

#### MAJOR-1 — A backordered commitment cannot be fulfilled after restock without an explicit `reallocate`

**Independent reproduction** (throw-away probe on real Postgres, using the same API as
`test_commitments_allocation.py`; 5 on-hand, `AVAILABLE` commit 4 at priority 100, `COMPLETE` commit 4 at priority 1
→ 1 allocated / 3 backordered; post 3 more stock → on-hand 8/committed 8; then `POST /fulfillments` for the
high-priority commitment qty 4 **without** calling `reallocate`):

```
HIGH BEFORE: status=ACTIVE qty_committed=4 qty_allocated=1 qty_backordered=3
ON_HAND=8 committed=8 available=0
POST /api/v1/fulfillments -> 409
{"code":"INVALID_STATE_TRANSITION","message":"commitment allocation is short by 3.000000000000:
 cannot consume/release 4.000000000000"}
```

The on-hand and commitment are both sufficient (8 ≥ 4 outstanding); the fulfilment should succeed per D-03 and
NetSuite's Complete-Qty/backorder flow ("unavailable qty becomes backordered", then fulfilled when stock arrives).

**Root cause.** `post_fulfillment` posts T-12 **first** (`documents.py:2298`), then calls
`_consume_commitment_row` (`:2312`). Inside `_consume_commitment_row`, when `allocated < qty` it tries to top up
allocations (`:653-661`) — but the T-12 has already decremented the on-hand row, so `_free_positions` sees
`qty_on_hand − already_allocated` = 5 − 5 = 0 for the additional 3 units. `_release_allocations(qty, strict=True)`
(`:662`) then releases only the 5 active units and raises "short by 3". The intended top-up runs against the
post-decrement balance instead of the pre-decrement balance.

**Why the suite missed it.** `test_complete_mode_backorders_and_reallocate_moves_allocations`
(`test_commitments_allocation.py:367-398`) always calls `reallocate` after restock — which rebuilds the allocations
to 8/8 — and only then fulfils. The natural "stock arrives, ship the backorder" path without a prior `reallocate`
is untested. (A related latent risk: repeated automation that consumes commitments after a T-12/T-17 in the same
transaction shares this ordering.)

**Suggested fix.** Top up allocations **before** posting T-12 (validate/allocate against pre-posting on-hand), or
compute the top-up free quantity as `qty_on_hand + movement`/skip the top-up and release against outstanding
directly; add a regression test that restocks and fulfils a `COMPLETE` commitment without `reallocate`, and one for
a partially-released commitment.

#### MAJOR-2 — Zero-variance count on a current zero ON_HAND position is blocked by the approval guard

**Independent reproduction** (counts API; `seeded` world with ITEM_A ON_HAND set to 0, balance row retained as after
a sale; manual count of ITEM_A; `counted_qty=0`):

```
line: ownership=OWNED snapshot_qty=0E-12
POST submit -> 200 PENDING_REVIEW
POST approve -> 409 COUNT_RESULT_NOT_POSITIVE
details: current_on_hand=0, variance_qty=0, resulting_on_hand=0
```

There is **no variance and no adjustment**; the count is a truthful zero count, yet it can never be approved. Since
`load_positions` includes zero-qty balance rows for manual counts (`counts/service.py:403-414`; the no-op
`if qty == 0 and not include_bins: pass` at `counts/repository.py:377-381`), any tenant that depletes items to zero
will have such lines, and every count covering them gets stuck in `PENDING_REVIEW`/`APPROVED` (recount/reject cannot
help; only entering phantom positive stock or a non-public cancel could). This contradicts D-05's
"zero-variance count posts no T-20 and can finish POSTED with a NULL posted txn" and the zero-variance policy.

**Root cause.** `_assert_positive_result` (`counts/service.py:784-841`) applies `resulting = on_hand + variance;
if resulting <= 0: violation` to **every** counted line (`:823-826`), including lines whose variance is zero and
whose current on-hand is already zero. It is called both in `approve` (`:620`) and in `post_variance` (`:874`), so
the separate `/post` path is also blocked.

**Adjudication note.** NetSuite's wording ("You cannot approve a count that results in zero or negative inventory",
[section_N2299731](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2299731.html)) is about the
count *resulting* in zero/negative inventory; a zero-to-zero line changes nothing. The strict literal reading
("resulting on-hand <= 0 for all lines") is defensible only if the product also excludes zero-on-hand positions from
manual count scope — which it does not. Either (a) skip lines with `variance == 0` in the guard (retain blocking for
any variance that makes the result ≤ 0), or (b) explicitly document that zero-on-hand positions are out of count
scope and filter them, and record the stricter policy in DECISIONS as a deliberate deviation. Today it is neither.

#### MAJOR-3 — `inventory_balance.qty_backordered` and `AvailabilityOut.backordered` remain unowned placeholders

**Independent reproduction** (5 on-hand, `commit_mode=COMPLETE` commit 10 → 5 allocated / 5 backordered):

```
COMMITMENT: qty_committed=10 qty_allocated=5 qty_backordered=5
GET /inventory/availability -> {on_hand: 5, committed: 10, available: 0, backordered: 0}
GET /inventory/balances     -> qty_backordered: 0
```

**Evidence.** `_sync_balance_committed` (`documents.py:116-170`) derives only `qty_committed`; it never writes
`qty_backordered`. The insert at `:157-162` hard-codes `qty_backordered=0`; the only real writers set
`inventory_commitment.qty_backordered` (`:344`, `:842`). `availability_summary` reads
`inventory_balance.qty_backordered` (`service.py:798-804`) and returns it as `backordered`
(`schemas/inventory.py:842`). The C-06/C-07 gate does not select the balance `qty_backordered` column
(`test_phase3_c06_c07_c09_c18.py:167-194`), so the placeholder is not noticed.

This is an explicitly open M-08 item ("`inventory_balance.value_base`/`qty_backordered` no writer") that Phase 3's
commitments row ("backordered/on-order owners") was supposed to close. `qty_backordered` now has an owner on the
commitment row, but the balance/availability projection still always reads 0 → D-03's "unavailable qty becomes
backordered" is not exposed consistently and the exit condition "no orphan/unowned projection" remains false.
**Fix:** derive `inventory_balance.qty_backordered` in `_sync_balance_committed` from
`Σ qty_backordered` of outstanding commitments at the key (or compute `availability.backordered` from commitments)
and add it to the C-06 gate; or retire the column/field with a decision.

#### MAJOR-4 — `0037` dirty upgrade mis-maps legacy `DESTINATION` in-transit rows

**Independent reproduction** (fresh DB → `alembic downgrade 0036_default_partitions` → insert a legacy TO with
`in_transit_ownership='DESTINATION'` and a whole in-transit line/projection row → `alembic upgrade head`):

```
upgrade rc: 0 ; head: 0037_transfer_stage_links
header ownership: EXW
projection ownership: DAP ; holder==from: true ; holder==to: false
```

**Evidence.** The projection back-fill at `0037_transfer_stage_links.py:308-310` uses
`CASE WHEN o.in_transit_ownership = 'EXW' THEN 'EXW' ELSE 'DAP' END` and the matching holder choice — it does **not**
map the legacy `DESTINATION` value. The header canonicalisation later (`:326-330`) correctly maps
`DESTINATION → EXW`. Result: header says EXW (destination-owned at shipping), projection says DAP (source-owned,
holder=source), and the holder CHECK still passes because it only ties holder to the projection's own ownership.
No preflight or test catches it: `test_0037_transfer_stage_links.py`'s dirty path only seeds legacy `SOURCE`
(`:482`), and the new API test treats `DESTINATION` as a supported legacy input (`test_transfer_order_flow.py:331-335`).
**Fix:** use the same `SOURCE→DAP / DESTINATION→EXW` mapping (and `EXW`/`DESTINATION` → destination) in the back-fill,
add a dirty test for `DESTINATION`, or reject legacy `DESTINATION` rows in preflight with a clear message.

#### MAJOR-5 — `ledger.reconcile_balances_job` still reports false mismatches under IN_TRANSIT and cannot detect missing balances

**Independent reproduction** (DAP TO: 10 on-hand, order 6; approve + fulfil → source ON_HAND 4, source IN_TRANSIT 6;
detail truth per `qty_class` is exactly 4 ON_HAND / 6 IN_TRANSIT; balance rows are 4 / 6):

```
BALANCES: [('IN_TRANSIT','6'), ('ON_HAND','4')]
DETAIL TRUTH PER QC: [('IN_TRANSIT','6'), ('ON_HAND','4')]
C-01 mismatches: 0   C-02a mismatches: 0
ledger.reconcile_balances_job SQL -> JOB MISMATCHES: 2
```

**Evidence.** `app/core/jobs/handlers.py:174-201`: `detail_totals` groups by
`(tenant, item, location, status, ownership, lot, serial)` and **omits `l.qty_class`**, and the comparison is a
`LEFT JOIN` from `inventory_balance` (no `FULL JOIN` / no missing-balance arm). A balance row is per `qty_class`, so
each of the ON_HAND and IN_TRANSIT rows is compared to the combined 10 → two false mismatches on a consistent
ledger. Conversely, detail totals with no balance row can never be reported. This is exactly the G-16/C-03 job fix
("detail grain, `qty_class`, full join") that Phase 3's "Existing jobs/tests" row required; the job was not touched
in this tree (only `guard_job_posting` lines were added to `handlers.py`). `test_balance_equals_sum_lines.py` also
remains line-grain (`:21-50`), so there is no corrected runtime/invariant gate for C-03. **Fix:** add
`l.qty_class` to the CTE and join, use `FULL JOIN`/both arms, exclude `qty_base=0` lines, and add a test with
IN_TRANSIT + a missing balance.

---

### 1.3 MINOR

1. **MINOR-1 — Baseline tool/model is stale for head 0037 (known, but it makes the opt-in gate fail).**
   `tools/inventory_baseline.py` TARGETS and `inventory-data-model/inventory-data-model.json` still encode
   86 core tables / 294 installed FKs / 43 migration-only FKs. My read-only run at head 0037:
   `alembic=match core_tables=87/86 core_partitions=57/57 migration_fks=43/43 installed_fks=299/294` (the 0037
   stage-link table adds one table / 4 FKs; installed migration-only extras = 44 as before vs model 43).
   `INVENTORY_BASELINE_TEST_DSN=… pytest app/tests/unit/tools/test_inventory_baseline_integration.py` fails at
   `diffs["core_tables"]["status"] == "match"` (87/86). `test_inventory_baseline.py` was only updated for the head
   prefix (`0037_`), not the model/tool. Lead explicitly left this stale; it must be refreshed (or explicitly waived)
   before a Phase 3 `audit.after` can be evidence.
2. **MINOR-2 — Baseline probes CNT-03/CNT-04 are mis-scoped for the new decisions.**
   `CNT-03` (`tools/inventory_baseline.py:1405-1424`) flags any count line at a position that also has non-zero
   IN_TRANSIT stock, even though the line was snapshotted from ON_HAND and IN_TRANSIT is never adjusted (M-17) —
   false positives with any in-transit stock during a count. `CNT-04` (`:1458-1476`) requires a T-20 for every
   non-zero-variance POSTED count, so a valid consigned-only **T-23** POSTED count is flagged (D-15). Rescope both
   before treating a baseline run as a Phase 3 gate.
3. **MINOR-3 — Remaining unowned projections (M-08/M-18).** `inventory_balance.value_base` still has no writer
   (read by `BalanceOut.value_base`); `inventory_balance_lot.qty_committed`/`expiry_date` still unwritten; serial
   `current_bin_id` and history bin columns still unwritten (M-18). These are declared residuals in the handoffs, but
   the exit condition "no orphan/unowned projection" is not met; retire them from DTOs/model or assign owners.
4. **MINOR-4 — Zero-residual WIP close is status-only (no T-19, no `wip.closed`).** C-19(a) literally says a WIP close
   produces a T-19 value-only txn through both paths; the implementation (correctly, given the ledger's non-zero
   value-only rule) skips T-19 at zero residual and emits only `work_order.closed` (`manufacturing.md` §Residual 1,
   `test_wip_close_c19.py:335`, `test_wip_reconciliation.py`). This is a reasonable documented exception (analogous to
   D-05 zero-variance) but C-19 must be reported as "non-zero residual only", not zero.
5. **MINOR-5 — CLOSE is header-only.** No `wip_transaction_line` exists for CLOSE because
   `ck_wip_transaction_line_qty (qty > 0)` was not changed; the WIP transaction header + T-19 ledger line are the
   audit record (`manufacturing.md` §Residual 2). Acceptable for this slice; document in C-19 evidence and consider a
   follow-up migration if a value-only audit line is wanted.
6. **MINOR-6 — T-19 cost entry is COGS-only; WIP/ledger value sources are not reconciled.**
   `record_value_document` records a qty-0 `COGS_ADJUST` entry for T-19 and intentionally does **not** change
   `item_cost` (`costing.md` §Residual 1; `inventory_ledger/costing.py` `VALUE_DOCUMENT_MOVEMENTS["T-19"]`).
   `work_order_wip_balance.value_issued/value_completed` are caller-supplied and not reconciled with the ledger's
   costing (the real-ledger fixture issues 20 component units at cost 2 = 40 while passing `value_issued=100`, then
   writes off 60). C-19 only asserts residual = `wip_value`; the canonical cost store is untouched by the close.
7. **MINOR-7 — `released_at` conflates allocation release and consumption.** A fully consumed allocation keeps its
   qty and gets `released_at`; there is no `consumed_at`/`released_qty` (`transfers-commitments.md` §Residual 2).
   Audit for partial consumption relies on commitment quantities; add explicit columns if allocation-level audit is
   required.
8. **MINOR-8 — C-09(c) holder interpretation is a deviation from the GAP wording.** GAP C-09(c) says "destination
   `qty_class=IN_TRANSIT` balances"; D-02 says "source location owned in transit for DAP", so DAP holds the
   IN_TRANSIT balance at the **source** and EXW at the destination. The implementation and C-09 gate reconcile
   per-line `holder_location_id`; this is coherent with D-02 and documented (`transfers-commitments.md` §5.1), but it
   is not a destination-only model and must not be reported as literal GAP C-09(c) parity. Any consumer assuming
   destination in-transit balances needs the holder rule.
9. **MINOR-9 — Costing grain / effective-date limits.** T-25 COGS adjustments and T-24 revaluations are
   location/group grain (no lot/serial target on `cogs_adjustment_line`); group membership / `include_in_transit_value`
   changes are read at posting time and not retroactive; cost-version activation uses the activation day as
   `standard_cost.effective_from` (ignores a future `version.effective_from`) and shifts same-day windows to one-day
   history; single-ACTIVE is enforced by a tenant advisory lock + row locks only (no DB partial unique). All are in
   `costing.md` §5 but should stay visible in the exit record (C-10/C-21 evidence is fixture-level).
10. **MINOR-10 — Counts / commitment API and domain limits.** A mixed count's secondary T-23 is not exposed on
    `CountOut`/`CountActionOut` (only `posted_transaction_id` = primary T-20, `document_link`, the event payload and
    `source_doc_id`); a count-sourced T-23 creates no `consignment_ownership_transfer` doc, `consigned.adjusted`
    event or `CONSADJ` finance intent (`counts.md` §Residual 1–2); group-average items remain prohibited from count
    variance (worksheet rule retained for T-23 too); `commit` does not persist its idempotency key (replay is by
    outstanding source line only — a retry with a different qty silently returns the existing commitment,
    `documents.py:396-405`).
11. **MINOR-11 — Stale broad model pack / status docs.** `inventory-data-model/STATUS.md:3,66-67` still says
    "Phase 3 not started"; `README.md` and `phase2/PHASE2-EXIT.md` still describe 0033–0036 / 287 tables / 294 FKs;
    `inventory-data-model/inventory-data-model.json`, ENTITY-CATALOGUE/INVENTORY-DATA-MODEL were not refreshed for
    the 0037 stage-link table (288 metadata tables / 23 ledger tables). The coders correctly kept these outside their
    scope, but the lead's integration should update at least the status/model-pack wording (or explicitly mark them
    pre-Phase-3 snapshots).

---

## 2. Decision compliance (as implemented vs DECISIONS / NetSuite)

| Decision | Verdict | Evidence / limits |
|---|---|---|
| **D-02** in-transit authority (EXW/DAP) | **Compliant on new flows; MAJOR-4 on dirty upgrade** | T-10 posts source ON_HAND −qty + IN_TRANSIT +qty at holder, T-11 posts IN_TRANSIT −qty + destination ON_HAND +qty; DAP holder=source, EXW holder=destination (`documents.py:1619-2050`; `test_transfer_order_flow.py:156-371`; C-09 gate). `inventory_in_transit` derived per line with value, holder, ownership, RECEIVED; destination `qty_on_order` raised at approval, lowered at receipt, released on close/cancel (`_adjust_on_order`). No COGS on transfers (C-09 gate `:389-402`). D-09: stage links are the provenance authority; `transfer_order.posted_transaction_id` never written (asserted C-18 `:502-503`). **Deviation:** C-09(c) holder interpretation (MINOR-8); `inventory_balance.value_base` unowned; legacy `DESTINATION` back-fill wrong (MAJOR-4). |
| **D-03** commitment source / derived balance | **Partial — MAJOR-1, MAJOR-3** | `inventory_commitment` + `inventory_commitment_allocation` are the source; `inventory_balance.qty_committed` re-derived as `Σ GREATEST(committed−fulfilled−released,0)` over ACTIVE/PARTIALLY_FULFILLED (`_sync_balance_committed`, `:116-170`), never independently mutated; allocation writer/release/reallocate real; release arithmetic uses outstanding (over-release 422, terminal no-op; `test_release_uses_remaining_and_never_over_releases`); COMPLETE/AVAILABLE/NONE modes. C-06/C-07 gate passes on the mixed fixture. **But** backordered fulfilment fails without reallocate (MAJOR-1) and `balance.qty_backordered`/availability backordered remain 0 (MAJOR-3). Legacy commitment data repair not done. |
| **D-04** whole-line TO | **Compliant (verified)** | Partial-line qty rejected 422 before posting (`documents.py:1660-1675`, `:1905-1915`); DB CHECKs `qty_fulfilled/qty_received ∈ {0,qty_requested}`, `qty_in_transit = fulfilled−received`, `qty_closed` bounds; header-level partial across different lines; multiple T-10/11 across lines; `qty_fulfilled/qty_received` facts only 0/full. Tests + fresh `0037`; legacy partial rows blocked by 0037 preflight (dirty test). `test_0037` fresh DB CHECK-violation tests pass. |
| **D-05** count variance | **Partial — MAJOR-2** | One atomic signed-lines T-20 for owned non-zero variance (`test_owned_signed_variance_posts_one_t20` asserts one T-20, −3/+3, DB balances); zero-variance count POSTED with NULL txn and no transaction (2 tests); approval guard blocks current 10 → counted 0 and stale-snapshot negative with no partial state (`test_approval_blocks_*`), re-checked at `/post`; one T-20 is a documented simplification vs NetSuite "up to two". **But** the guard over-blocks zero-variance zero-on-hand lines (MAJOR-2). Negative inventory policy remains `BLOCK` (documented deviation, not parity). |
| **D-07** canonical cost store / group average | **Compliant on fixtures; known limits** | `item_cost` canonical per cost-object; `cost_ledger_entry`/layers value facts; `group_average_balance` derived mirror refreshed from canonical, reads derive from `item_cost`, drift counter (deliberately corrupting the mirror does not affect reads; next posting refreshes; reconciliation drift 0). Group resolved via location membership; single group cost object `(item, group)`; out-of-group falls back to AVERAGE at location grain; group average arithmetic `30 qty / 210 value / 7` asserted; transfer legs carry outbound unit cost; in-transit excluded by default (staging object) and included only via group flag or tenant setting (all four tests). Worksheet guard raises before T-08. **Limits:** T-19 COGS-only (MINOR-6), membership/flag changes not retroactive, no group-average rebuild job, location-grain only (MINOR-9). |
| **D-08** 7 costing methods | **Compliant** | Shared `CostingMethod` enum AVERAGE/FIFO/GROUP_AVERAGE/LIFO/LOT/SPECIFIC/STANDARD with LOT ↔ "Lot Numbered", AVERAGE default; imported by costing engine/tables, item master validation/default, item-master CHECK, and API DTO enums; 0037 guarded drop/re-add of `ck_item_inventory_item_inventory_costing_method` (7 values; oracle/0037 tests; downgrade refuses while LOT rows exist); lowercase `lot` normalised; invalid rejected before insert; immutable after save via service + trigger (tests). LIFO AU restriction not enforced (no subsidiary/country dimension; documented, not claimed parity). |
| **D-09** provenance / stage links | **Compliant** | `transfer_order_stage_link` (one row per line+role FULFILL/RECEIPT), unique `(tenant,line,role)`, FKs to order/line/txn/tenant, role/qty CHECKs; written in the same txn; read endpoint `GET /api/v1/transfer-orders/{id}/stage-links` + `TransferOrderOut.stage_links`; `posted_transaction_id` not authority and no writer; C-18 gate verifies 6 links ↔ T-10/T-11, source doc, qty, per-stage; legacy column remains nullable (documented). |
| **D-10** imports | **NOT MET (BLOCKER-1)** | `post_import` still marks rows/batch POSTED while adjustments stay DRAFT and no row→txn link exists; all non-opening types still generic adjustments; no idempotency link. |
| **D-11** vendor consignment seam | **Mostly pre-existing; counts T-23 added** | Ownership first-class on balances/counts; D-15 consigned count variance T-23 with `CONSIGNED_ADJUST`, source `INVENTORY_COUNT`; T-20 guard kept; T-23 count creates no consignment domain docs/events (documented extension gap). No assembly/manufacturing for consigned (pre-existing guard). Costing `item_cost` has no ownership dimension → consigned and owned value share the item cost object (pre-existing; not introduced by this slice, but "separate consigned/all values" is not fully achieved). Worksheet exclusion stays. |
| **D-12** counts create/cancel/negative | **Compliant; public cancel absent by design** | `CYCLE` accepted for create (manual/calculated/CYCLE), plan-generated CYCLE honours plan scope; Start→record→Complete→Approve/Reject; reject → REJECTED → recount → COUNTING; recalc snapshot on reject creates a new revision per position (`recalculated_from_id` per position, strictly newer `snapshot_at`, lines updated, consistency asserted); `CANCELLED` only via internal stale-DRAFT cleanup, no cancel route (`test_no_public_cancel_...`); explicit repo state labels documented as deviation. Approval zero/negative guard present (with MAJOR-2 qualification). |
| **D-15** consigned counts | **Compliant on fixtures** | CONSIGNED ownership included in count scope, kept distinct from OWNED (position key/unique; 10 owned/2 consigned fixture); approved consigned variance posts T-23 (`CONSIGNED_ADJUST`, ownership CONSIGNED, source_doc_type INVENTORY_COUNT, `consigned_inventory_transaction_id` link), never T-20; T-20 owned path raises for CONSIGNED; mixed count posts one T-20 + one T-23 in a savepoint, links both; consigned-only count uses T-23 as primary; zero-variance consigned count POSTED NULL txn; `ConsignedService.balances` shows owned 7 / consigned 1. Limits: secondary T-23 not in `CountOut`, no consignment domain artifact/finance intent for count T-23, group-average exclusion retained (MINOR-10). |

---

## 3. Test-edit integrity review

I inspected every modified/added test file and ran the suites. **No test was weakened to hide a bug.** The one
case where an old expectation conflicted with a decision was replaced by a stronger DB-level assertion; the
remaining edits are head/count updates or fixture corrections required by new constraints.

| Existing test / file | Change | Verdict |
|---|---|---|
| `app/tests/integration/counts/test_counts_api.py` — old `test_consigned_position_is_prohibited_from_t20` → `test_consigned_count_posts_t23_not_t20` | Old D-15 default (exclude/prohibit consigned) replaced by the D-15 override: asserts 200 POSTED, both T-20 and T-23, consigned lines on T-20 = 0, both ownership lines present. | **Legitimate & stronger** (DB assertions). |
| `app/tests/integration/counts/conftest.py` | `seed_balance(qty_class=)` + `is_default` param (default True, preserving old behavior). | Legitimate fixture support. |
| `app/tests/integration/costing/test_costing_api.py` (revaluation/landed/COGS) | R-02 old status-flip tests now seed on-hand `item_cost`, pass location/status, and assert real T-24/T-25/T-26 rows, cost entries, `posted_transaction_id`, line link, item_cost 50→60/12→36 and COGS value unchanged. | **Legitimate & much stronger**; no assertion removed. |
| `app/tests/integration/costing/conftest.py` | Seeds default inventory status (needed by value-only postings). | Legitimate. |
| `app/tests/unit/costing/test_costing_state_machines.py` | `validate_version_activation(..., active=[ACTIVE])` no longer raises. | Matches M-24 supersede; supersede covered by integration test. |
| `app/tests/invariants/test_commitment_le_onhand.py` | Old as-built oracle `Σ(qty_committed − released_qty)` replaced by C-06 target `Σ greatest(committed−fulfilled−released,0)` over ACTIVE/PARTIALLY_FULFILLED, plus partial fulfilment, release, re-release, bound checks. | **Legitimate; stronger**; retains on-hand/availability bounds. Gap: does not cover backordered fulfilment (MAJOR-1) or balance `qty_backordered` (MAJOR-3). |
| `app/tests/invariants/test_wip_reconciliation.py` | Fixture completes 40 + **30** (residual 30) instead of 40 + 60; asserts T-19 qty 0 / value 30; adds `test_zero_residual_wip_close_is_status_only` (no T-19, commitments FULFILLED). Docstring updated. | **Legitimate rewrite** under value-only T-19; old "closes only through T-19" invariant narrowed to non-zero residual and the exception is now explicitly tested. Not hiding a bug, but C-19 must be read with this exception (MINOR-4). |
| `app/tests/unit/manufacturing/test_manufacturing_pure.py` | Adds `IN_PROCESS→CLOSED` to the documented transition list + `wip_close_movement`/`commitment_outstanding` tests. | Legitimate documented deviation (partial WIP close); no existing assertion removed. |
| `app/tests/unit/inventory_ledger/test_commitment_rules.py` | Adds pure tests for outstanding/status/backordered/incoterm normalisation. | Additive. |
| `app/tests/integration/inventory_ledger/test_ledger_api.py` | Adds `base_uom_id`/`value_currency` assertions + new cursor pagination test. | Additive/strengthening. |
| `app/tests/integration/inventory_ledger/test_dto_migration.py` | 74→75 ledger routes, `checked >= 75`, adds `TransferOrderStageLinkPage`, `CommitmentAllocationOut`. | Matches the new stage-link route; correct. |
| `app/tests/integration/platform_data/test_platform_schema_live.py`, `test_0001_0002_0003.py` | Allowed head += `0037_transfer_stage_links`. | Required head update. |
| `app/tests/migrations/test_0033…0037`, `test_phase2_exit_gates.py` | Head 0037; FK totals 284 at 0033/34 (holder FK compiled by metadata), 299 at head; 0036 explicitly upgrades to `0036` and asserts its position before 0037; 0035 in-transit fixture extended for NOT NULL/RECEIVED-iff-qty-0; oracle/counts 288/864/830/561/1262. | Required by 0037; I re-ran the migration suite (80 passed) and the oracle matches. No assertion relaxed; the 0037 preflight tests block on partial line/qty-0 non-RECEIVED/bogus ownership with no DDL. |
| `app/tests/unit/tools/test_inventory_baseline.py` | Real-head prefix `0036_`→`0037_` only. | Legitimate head update; model/tool stale (MINOR-1). |
| `app/tests/contracts/test_fs00_provider_contract.py` | Adds `api-key` to allowed allowlists; removes an unused `fragment_ops` variable. | **Phase 1 change, not Phase 3**; matches runtime `x-allowlist=api-key` on 19 operations and the contract builder. Not a weakening of scope coverage (the test still rejects no-scope/no-allowlist and both-declared); the 1243 scoped ops remain checked by `test_phase1_contract_hardening.py:190`. |

**New tests reviewed** (all assert real DB/ledger/cost rows, not tautologies): `test_counts_phase3.py` (16) +
unit counts phase 3 (8); `test_transfer_order_flow.py` (6), `test_commitments_allocation.py` (6),
`test_phase3_c06_c07_c09_c18.py` (1 mixed C-06/C-07/C-09/C-18 gate); `test_group_average.py` (5),
`test_value_documents.py` (3), `test_cost_versions.py` (2), `item_master/test_costing_methods.py` (7);
`test_wip_close_c19.py` (8, recording port) + `test_wip_close_real_ledger.py` (3, real Postgres + real `PostingPort`,
asserts T-19 row/line, commitments, component projection, FS-09 event JSON-schema validation).
**Coverage gaps found:** backordered fulfilment after restock without reallocate (MAJOR-1); zero-variance count on a
zero on-hand position (MAJOR-2); `balance.qty_backordered`/availability (MAJOR-3); legacy `DESTINATION` dirty
upgrade (MAJOR-4); IN_TRANSIT reconcile job / detail-grain invariant (MAJOR-5); no import-posting test (BLOCKER-1).

---

## 4. Independent evidence (commands I ran, disposable Postgres)

Container `inv-p3rev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55460`, DB `inventory_test`, user/password
`inventory`/`inventory`); `ENV=test TEST_DB_PROFILE=url
TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55460/inventory_test`; container removed
afterwards.

| Check | Result |
|---|---|
| Fresh `alembic -c alembic.ini upgrade head` | exit 0, runs 0001…**`0037_transfer_stage_links`** |
| `python3 tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH: 288 tables, 864 FKs, 830 unique/PK, 561 checks, 1262 indexes, 48 costing partitions, 3 default partitions** |
| Catalog partitions (SQL `pg_inherits`) | `cost_ledger_entry` 25, `cost_layer_consumption` 25, `serial_number_history` 7 = **57** (24+24+6 months + 3 defaults) |
| `python3 -m app.migrations.chain_guard --json` | `ok=true`, 37 revisions, tail 0036→0037; max revision id length 29 ≤ 32 |
| `python3 tools/feature_sets.py validate` | OK: 16 feature sets, 116 edges, 21 contracts, 10 waves, 0 warnings |
| `python3 tools/check_parallel_plan.py` | OK: tasks=22, migrations=37 |
| `pytest app/tests/migrations -q` | **80 passed** (0033 23, 0034 24, 0035 21, 0036 3, 0037 4, exit gates 2, chain 3); fresh + dirty 0034/0035/0036/0037 paths + downgrade/re-upgrade pass |
| `pytest app/tests/unit -q` (with DB) | **880 passed, 1 skipped** |
| `pytest app/tests/contracts -q` | **158 passed** |
| `pytest app/tests/invariants -q` (with DB) | **135 passed, 1 skipped** |
| `pytest app/tests/integration -q` (full) | **489 passed, 8 failed, 4 skipped** (501). 7 deterministic failures are the known pre-existing unrelated class: `platform_admin/test_platform_admin_api.py::test_create_validation_and_currency_rules`, `platform_boundary/test_finance_reference.py` ×2, `platform_boundary/test_outbox_jobs.py` ×2, `platform_artifacts/test_attachments_api.py::test_attachment_validation_errors_are_problem_json`, `reporting/test_available_to_build_passthrough.py::test_v21_projects_latest_fs09_atb_event`. The 8th, `platform_config/test_tenant_configuration.py::test_admin_changes_only_own_currency_and_audits`, is a **concurrency flake** under xdist: it returned `409 CONFIGURATION_BUSY` after the test's own 60-retry wrapper; rerun alone → **5 passed**. No inventory/counts/costing/manufacturing/item-master failures. |
| Lead integration | `python3 tools/export_runtime_openapi.py --check` → current; `python3 -m app.contracts.cli generate --check` → exit 0, `written: []`; `python3 -m app.contracts.cli lint` → **PASS errors=0 warnings=0** (16 FS, 21 contracts, 1273 ops, 994 paths, 159 event schemas); `python3 tools/contract_runtime_diff.py` → `ok: true`, live 1262, aggregate 1273, 11 contract-first skeletons, mounted-not-declared 0; runtime **984 paths / 1262 ops**, aggregate **994 / 1273**; runtime `x-required-scopes` **1243** + `x-allowlist` 19 = 1262; stage-links route present in both runtime and aggregate (`GET /api/v1/transfer-orders/{id}/stage-links`); runtime/aggregate artifact hashes unchanged by checks. |
| Baseline (read-only) | `tools/inventory_baseline.py` at head: `alembic=match core_tables=87/86 core_partitions=57/57 migration_fks=43/43 installed_fks=299/294`, probes 38 ok / 0 with rows on a fresh migrated DB with no fixture rows; opt-in `test_inventory_baseline_integration.py` **fails** (`core_tables status mismatch`). Known stale model/tool (MINOR-1). |
| Adversarial probes (own throw-away scripts, same fixtures as the integration suites) | Confirmed MAJOR-1 (`409 allocation short by 3` on backordered fulfil), MAJOR-2 (`409 COUNT_RESULT_NOT_POSITIVE` with `variance_qty=0`, `current=0`, `resulting=0`), MAJOR-3 (`commitment.qty_backordered=5`, availability/balance backordered 0), MAJOR-4 (dirty `DESTINATION`: header EXW / projection DAP / holder=from), MAJOR-5 (reconcile job 2 mismatches on consistent IN_TRANSIT; C-01 and C-02a 0 mismatches on the same fixture). Also probed a manual bin-scoped count (`scope.bins=[bin]`): 1 line only (aggregate row correctly excluded by `bins` filter) — **no double-count bug**. |

**Not verified / limitations:** no production or full-copy data (premise); no load/concurrency rehearsal beyond the
advisory-lock code read; no full-copy C-06/C-09/C-10/C-18 gate run; e2e browser suite not run; R-01/R-08, C-12,
C-20, C-08 have no implementation to test (assessed by code/grep). Baseline tool/model stale as above.

---

## 5. Phase 3 exit assessment (C-01..C-21, honest not overclaiming)

Legend: **Met on fixture** = positive DB assertion exists in tests I ran (or my probe); **Partial** = implemented with
the listed gap; **Not delivered** = no implementation/gate in this tree.

| Check | Status | Evidence / what remains |
|---|---|---|
| C-01 header totals | **Met** | Phase 2 fixture test passes; my TO fixture probe: 0 mismatches. |
| C-02a detail qty | **Met (fixtures)** | Phase 2 fixture; my TO probe 0 mismatches; no value comparison (correct). Not re-gated across all new writers in the committed suite. |
| C-02b detail value | **Not gated** | Detail `value_base` still 0 on costed receipts; no allocation/backfill implemented. Report-only; must be labelled a known gap, not a pass. |
| C-03 balance quantity | **Partial** | My TO probe: detail truth per `qty_class` == balances (4 ON_HAND/6 IN_TRANSIT). But the runtime job omits `qty_class` and is not a full join (MAJOR-5), invariant test is line-grain, no full-copy gate. |
| C-04 bin conservation | **Not delivered** | No bin writer change, no corrected bin-conservation gate/tests (`bin_required_on_txn` still unenforced). |
| C-05 lot projection | **Not delivered** | `inventory_balance_lot.qty_committed`/`expiry_date` still unowned; no lot-projection gate. |
| C-06 commitments | **Partial** | Derived balance == `Σ outstanding` and bounds hold on the mixed fixture (10 commitments); release math/over-release/no negative available verified. **MAJOR-1** (backordered fulfil) and **MAJOR-3** (balance/API backordered) remain; no legacy data repair. |
| C-07 allocations | **Met on fixture** | Allocation writer/release/reallocate real; active allocation sum ≤ outstanding; serial active uniqueness; `qty_backordered == outstanding − allocated` for the non-backordered rule. `released_at` semantics limited (MINOR-7); no legacy repair. |
| C-08 serial | **Not delivered** | M-18 untouched (no `current_bin_id`/history bin writer, IN_TRANSIT state never set, COMMITTED/RELEASED handling unchanged); no C-08 gate executed. |
| C-09 in-transit | **Partial** | DAP/EXW holder rule, projection ↔ per-line qty/value, ledger IN_TRANSIT at holder, RECEIVED iff qty 0, close/cancel no-in-transit, no COGS: all asserted on the mixed fixture and reproduced. **MAJOR-4** (dirty upgrade legacy DESTINATION), C-09(c) interpretation documented (MINOR-8); `inventory_balance.value_base` unowned; no full-copy gate. |
| C-10 cost | **Partial** | Group arithmetic/fallback/canonical item_cost/mirror derived/no drift/in-transit flag pass on fixtures (D-07). T-19 leaves item_cost untouched (COGS-only), group membership/flag changes not retroactive, balance `value_base` unowned, no rebuild job; no full-copy C-10. |
| C-11 posting links | **Partial** | Real T-24/T-25/T-26/T-27 + failed post stays APPROVED with no txn + reversals + landed `VENDOR_BILL`/`ITEM_RECEIPT` bridge + idempotent replay verified; T-19 entry COGS-only; no legacy R-02 status/link repair; imports still produce fake POSTED links (BLOCKER-1); no posted-immutability. |
| C-12 imports | **Not met** | BLOCKER-1: POSTED rows/batches with DRAFT adjustments / no real txn; no row↔txn link; retry semantics unchanged; INVALID-row/type rules unchanged; no tests. |
| C-13 counts | **Partial — Met on fixtures with MAJOR-2** | Snapshot UoM non-empty + `qty_class=ON_HAND`; IN_TRANSIT excluded (snapshot/line/balance unchanged); one signed T-20; zero-variance POSTED NULL txn (owned/consigned/multiple); approval zero/negative guard with no partial state; reject/recalc per-position revision; CYCLE plan scope; mixed/consigned-only T-23 + links; no public cancel. **MAJOR-2** over-guard on zero-on-hand zero-variance lines; no legacy snapshot/backfill; secondary T-23 not in `CountOut`; group-average exclusion retained. |
| C-14 orphans | **Met** | Phase 2 33 FKs + 0037 stage-link/holder FKs; oracle/metadata reconcile; migration tests pass. |
| C-15 identity | **Partial** | Phase 2 CHECKs + 0037 ownership/whole-line/in-transit-state checks installed and tested; legacy duplicate/backfill repair not performed. |
| C-16 partitions | **Met** | 57 partitions (48 costing + 6 serial + 3 default), oracle + migration tests pass; maintenance CLI exists from Phase 2. |
| C-17 legal state | **Partial** | Explicit status CHECKs + state machines from Phase 2/3; no dedicated C-17 gate over reachable-vs-declared states; imports/CANCELLED wording handled. |
| C-18 TO stage links | **Met on fixture** | Stage links resolve to T-10/T-11 by role/source/qty/line; multiple T-11s across lines (distinct txns/links); FULFILLED/received imply T-10/T-11; closed/cancelled no in-transit and `qty_fulfilled+qty_closed=qty_requested`; `posted_transaction_id` stays NULL. `inventory_in_transit.status='PARTIALLY_RECEIVED'` unreachable under whole-line (documented). |
| C-19 manufacturing/WIP | **Partial** | Non-zero residual: value-only T-19 (qty 0, value 60/25/40) via both `close_work_order` and `/wip-transactions/{id}/post` on real Postgres; WO component commitments consumed/released (partial 8+12→RELEASED, void→RELEASED, FULFILLED; balance committed 0); T-15..T-19 events emitted and FS-09 schema-validated. Zero-residual close posts **no** T-19 (status-only, no `wip.closed`; MINOR-4); CLOSE header-only (MINOR-5); T-19 cost effect COGS-only (MINOR-6); reversal/reopen gaps; no `IN_PROCESS→CLOSED` model-doc update (unit test documents deviation). |
| C-20 fiscal period | **Not met** | No fiscal-period resolution/writer, closed-period rejection, backdate flags or reversal fixture anywhere in the ledger/costing posting path; `fiscal_period_id` only an uncalled helper argument. |
| C-21 cost versions | **Met on fixture** | Atomic supersede: prior ACTIVE→SUPERSEDED, new ACTIVE, one ACTIVE; T-24 for on-hand STANDARD cost objects with REVALUE entry and item_cost 50→60; no on-hand/non-STANDARD→no T-24; state machine allows supersede; `standard_cost.revalued` emitted. Limits: activation-day effective date, single-ACTIVE via advisory lock/service only (no DB partial unique), no concurrent test (MINOR-9). |

**Overall exit verdict: NOT MET.** The delivered four workstreams are a coherent **Phase 3A** (writer repairs on
seeded fixtures) with the five MAJOR defects above and no legacy data repair/rebuild/full-copy evidence. The
remaining Phase 3 scope — imports R-01/R-08, fiscal period M-23/C-20, serial projections M-18/C-08, C-02b value
allocation, C-04/C-05/C-17 gates, posted-immutability and the actual repair/rebuild with an `audit.after` — is not
started. The handoffs themselves only claim their slices; the lead should not sign Phase 3 exit on this tree.

---

## 6. Prioritized residual (for the lead's disposition)

**Must fix before this slice can be accepted (from §1):**
1. BLOCKER-1 — keep Phase 3 exit open and assign imports/fiscal/serial/remaining-C/repair; at minimum fix R-01
   (`post_import` must post the row's transaction or never mark POSTED) and add an import-posting test.
2. MAJOR-1 — backordered-commitment fulfilment ordering (top-up before T-12 / release against outstanding); add
   restock→fulfil-without-reallocate test.
3. MAJOR-2 — adjudicate D-05 zero-on-hand policy; skip zero-variance lines in the guard or exclude zero-qty
   positions; add both a zero-on-hand zero-variance test and keep the zero-result-from-variance block.
4. MAJOR-3 — derive `inventory_balance.qty_backordered`/`availability.backordered` from commitments or retire the
   field; extend C-06 gate to the balance/API.
5. MAJOR-4 — fix `0037` legacy `DESTINATION` back-fill (projection ownership/holder) or preflight-reject; add dirty
   test.
6. MAJOR-5 — fix `ledger_reconcile_balances_job` (`qty_class`, FULL JOIN, zero-qty exclusion); make
   `test_balance_equals_sum_lines` detail-grain; add IN_TRANSIT + missing-balance cases.

**Known/accepted residuals to record explicitly (do not count as zero):** baseline tool/model stale + CNT-03/CNT-04
(MINOR-1/2); unowned `value_base`, lot committed/expiry, serial bins (MINOR-3); zero-residual WIP close/CLOSE
header-only/T-19 COGS-only and caller-supplied WIP values (MINOR-4/5/6); `released_at` conflation (MINOR-7); C-09(c)
holder interpretation (MINOR-8); costing grain/effective-date/single-ACTIVE enforcement (MINOR-9); counts secondary
T-23/consignment artifacts/commit idempotency (MINOR-10); stale model pack/status docs (MINOR-11); posted-immutability
deferred (plan says after Phase 3 repair); no public cancel (intentional D-12); no T-10/T-11/T-19 reversal.

**Follow-ups (non-blocking for the four slices):** rebuild job for group average / cost objects after membership
changes; allocation `consumed_at`/`released_qty`; count-sourced T-23 consignment event/finance intents; consigned vs
owned value separation in costing; cost-version effective-dating by `version.effective_from`; DB partial unique on
one ACTIVE version; `IN_PROCESS→CLOSED` in FS-09/DATA-MODEL text; refresh `inventory-data-model.json` /
ENTITY-CATALOGUE / INVENTORY-DATA-MODEL to 288 tables/23 ledger tables.

---

## 7. Hygiene / scope

- `git rev-parse HEAD` = `8058075`; `git status --short` = 160 entries before and after my work; **no commit/push**.
  Only this file was written; all probes/scratch files were under `/tmp`; the `contract_runtime_diff.py` output file
  hash was unchanged after my run (`sha256sum -c` OK).
- **No production DB, no `inv-s0-gate`**: only my own `inv-p3rev-pg-2026` container on `127.0.0.1:55460`, removed.
  No data from production; all fixtures were rollback-isolated or temp DBs.
- **Scope reasonableness of outside-scope edits:** `app/tests/invariants/test_commitment_le_onhand.py` and
  `test_wip_reconciliation.py` are the two invariant tests the plan/lead explicitly asked to fix — reasonable and
  reviewed above; `app/api/schemas/items.py` + `app/modules/item_master/{service,tables}.py` are the D-08 shared-enum
  change (costing scope, reasonable); `app/tests/unit/tools/test_inventory_baseline.py` prefix-only head update
  (reasonable, but model/tool left stale — MINOR-1); `design/{DATA-MODEL,feature-sets,parallel-plan}` updated for
  0037; `app/tests/contracts/test_fs00_provider_contract.py` api-key allowlist is a Phase 1 contract change, not
  Phase 3. `app/core/jobs/handlers.py` only gained posting-freeze guards (Phase 2). No Phase 4 reorganisation
  (group store merge, source registry, ledger repartition, table renames) was attempted.
- **Not mine / not done:** I did not fix any finding; I did not touch `tools/`, migrations, contracts, models or
  tests. The lead's contract regeneration, scope metadata and oracle refresh were independently re-checked (§4) and
  are current; the lead explicitly did not refresh the 86-table baseline model/tool (MINOR-1).

**Bottom line:** the four delivered workstreams are strong, reproducible Phase 3A writer work; fix the five MAJOR
defects (two are clear functional bugs with reproducible 409s), then treat Phase 3 exit as still open until imports
(R-01/R-08/D-10), fiscal period (M-23/C-20), serial (M-18/C-08), the remaining C gates and a full-copy repair/rebuild
are delivered and evidenced. Do not present C-01..C-21 as all zero on the current tree.
