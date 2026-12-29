# FS-05 fix — multi-layer FIFO/LIFO outbound one-entry-per-line + layer persistence

**Date:** 2026-12-28 · **Head:** `0043_partition_defaults` (43 revisions; unchanged) · **Migration:** none
**Scope:** review 18 MAJOR-1 (pre-existing FS-05 defect: multi-layer FIFO/LIFO outbound fails
`409 COSTING_ERROR` on `costing.cost_ledger_entry.uq_entry_line_run`). The user decided to **fix** it.
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL 17.12 only
(`inv-fs05-fix-pg`, removed after runs); `inv-s0-gate` untouched. No contract/migration/head/count change.

> **Post-closure follow-ups (2026-12-28, user-directed):** review 19 M1 (5e-12 rounding on non-exact
> multi-layer transfers/reversals), M2 (C-10 underwater caveat), the §9.4 layered cost-object concurrency
> observation, and the deliberate worksheet LIFO/FIFO averaging deviation were subsequently fixed/implemented:
> see [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md) (zero-drift value carry + NetSuite worksheet
> averaging), [fs05-concurrency-lock.md](fs05-concurrency-lock.md) (explicit item-level advisory lock before
> balance locks), `inventory-data-model/phase3/gates.md` C-10 (underwater exception), and
> [verification/20-fs05-postclosure-fixes-review.md](../verification/20-fs05-postclosure-fixes-review.md).
> Residual notes that remain are recorded in the post-closure docs (e.g. reversal restores value not layer
> history, item-level lock coarseness). **Backlog tranche 1 (task-68, review 21) subsequently fixed the
> partial single-layer split rounding (FS-05 §5.4 ratio) and paired-transfer estimated-flag propagation
> (including header/line `cost_estimated`); see [verification/21-backlog-tranche-review.md](../verification/21-backlog-tranche-review.md).**

## 1. Root cause

`costing.cost_ledger_entry` has `uq_entry_line_run (tenant_id, inventory_transaction_line_id,
movement_type, cost_run_id, effective_date) NULLS NOT DISTINCT` (`app/modules/costing/tables.py:268-271`),
which is the schema expression of **INV-17 / FS-05 §5.3: one cost entry per ledger line per
movement/run**. `CostingEngine._value_layered` nevertheless emitted **one `OUT` `CostEntryDraft` per
consumed layer** (plus a possible `rounding_residual` OUT entry), so any FIFO/LIFO outbound that
spanned more than one open layer produced a second `OUT` entry for the same ledger line and violated
the unique key (`409 COSTING_ERROR`). This affected **any** multi-layer OUT line — T-08 worksheets,
T-07 adjustments, T-20/T-23 counts, transfers, etc. — not just worksheets.

Two further pre-existing persistence defects were exposed while fixing the writer (both fixed in the
same change, §4):

1. `CostingRepository.persist_value_result` wrote a CONSUME layer's **consumed action amounts**
   (`action.qty` / `action.value`) into `cost_layer.qty_remaining` / `value_remaining` with
   `status='EXHAUSTED' if action.qty == 0` (always false for a positive consumption). For a 50%
   consumption of a 10@4 layer this coincidentally produced the right remainder (5@20); for a full
   consumption it left the layer un-consumed (10@40, OPEN) and for a 3-of-10 consumption it left
   3@12 instead of 7@28 — corrupting layer state (DM-COST-02 / INV-11 / C-10).
2. The same method ignored `REVALUE` layer actions and `result.new_layers` entirely; and
   `_value_only` applied a `REVALUE` delta to layer values but **not** a `LANDED` delta. A FIFO/LIFO
   T-24/T-26 therefore changed `item_cost.value_base` while leaving layers stale, breaking
   `layer_projection_vs_item_cost` (DM-COST-02).

## 2. Design decision — aggregate outbound entry (no migration, INV-17 kept)

Keep `uq_entry_line_run` unchanged as the INV-17 enforcement. For a layered outbound movement
(`qty < 0`), `_value_layered` now emits **exactly one** `CostEntryDraft`:

| Field | Value |
|---|---|
| `movement_type` | `"OUT"` (unchanged as-built label for qty movements on layer/average paths) |
| `qty_delta` | `-require` (`require = abs(qty)`) |
| `value_delta` | `-consumed_total` = −(Σ layer consumption values + estimated remainder) |
| `unit_cost` | `q12(consumed_total / require)` — weighted average consumed cost (guard `require > 0`) |
| `estimated` | `True` if the remainder was estimated **or** any consumed layer is estimated |
| `layer_id` | the sole CONSUME layer's id **only** when exactly one CONSUME action and no estimated portion; else `None` |
| `rounding_residual` | `False` (removed the per-layer / residual OUT entries; aggregate value equals `consumed_total` exactly) |

Per-layer detail lives in `layer_actions` (CONSUME) and the `cost_layer_consumption` trail; it is no
longer duplicated in `cost_ledger_entry`. `ValueResult.unit_cost` for an outbound is now the
weighted average (previously `entries[0].unit_cost`, which for multi-layer would have been only the
first layer's cost). The transfer paired-leg adapter (`inventory_ledger/costing.py`
`_transfer_units`) stores `result.unit_cost`, so the destination layer is valued at the source's
weighted-average cost. `ValueResult.value_delta == Σ cost_entries.value_delta` still holds (INV-13),
and `CostingPort.assert_complete` passes.

Inbound, AVERAGE/GROUP_AVERAGE, STANDARD, value-only (`REVALUE`/`LANDED`/`VARIANCE`/`COGS_ADJUST`)
and estimated-cost/negative-position behaviour remain coherent:

* estimated remainder: the estimated qty × last purchase price is included in `consumed_total`,
  hence in the single OUT entry's value/weighted-average unit cost, with `estimated=True` and
  `layer_id=None`; the consumption trail records only the actual layer portion;
* consuming an estimated layer sets `estimated=True` on the aggregate entry and clears `layer_id`
  (single CONSUME action but estimated portion);
* `qty == 0` layers are never created; average/standard/value-only paths are untouched except
  LANDED on layer methods (§4).

## 3. Engine change (`app/modules/costing/engine.py`)

* `_value_layered` outbound branch: replaced the per-CONSUME-layer loop, the `estimated and est_unit >
  ZERO` special case and the `rounding_residual` fallback with the single aggregate `OUT` entry
  described in §2. `ValueResult.estimated` reflects "any portion estimated" (remainder or consumed
  layer); `ValueResult.unit_cost` is the weighted average from that entry.
* `_value_only`: `revalue_layers(layers, delta)` now runs for **`REVALUE` and `LANDED`** on layer
  methods (`ctx.uses_layers and layers`), so T-26/T-27 landed cost adjusts layer value (not qty)
  proportionally to remaining layer value, exactly like T-24; negative landed cost (reversal) reduces
  proportionally and refuses to drive any layer negative (`LAYER_VALUE_NEGATIVE`). The error message
  is generic (`"{movement_type.lower()} could not be fully applied to layers"`).

## 4. Repository change (`app/modules/costing/repository.py::persist_value_result`)

Order of persistence inside the caller's transaction (no commits, no updates/deletes of
`cost_layer_consumption` or `cost_ledger_entry`):

1. **Create layers** from `CREATE` actions (first), using the final `LayerState` from
   `result.new_layers` when present; build `layer_ids` map engine in-memory id → persisted id
   (returned `row["id"]`); map `derived_from_layer_id` through the same map when applicable.
2. **Update existing touched layers**: collect layer ids referenced by `CONSUME`/`REVALUE`/`CLOSE`
   actions; for each touched layer that was not just created, update its DB row to the final state
   from `result.new_layers`: `qty_remaining`, `value_remaining`, `unit_cost`, `status`,
   `version + 1` (with `RETURNING id`; error if the row is missing). Untouched layers are not
   rewritten; created layers are inserted already-final. `LayerState` validation + DB CHECKs guarantee
   `0 <= qty_remaining <= qty_original`, `value_remaining >= 0`, and `status='EXHAUSTED'` iff
   `qty_remaining=0` (so full exhaustion now persists `EXHAUSTED`, not `OPEN`).
3. **Append cost entries** for all `result.cost_entries` (one per draft; per the engine there is now
   exactly one for a layered outbound). `layer_id` uses the persisted-id map.
4. **Append `cost_layer_consumption` rows** (one per CONSUME action, append-only): `qty=action.qty`,
   `value=action.value`, `consuming_transaction_line_id=inventory_transaction_line_id`,
   `consumption_seq` = **next per-layer sequence** (`SELECT coalesce(max(consumption_seq),0) WHERE
   tenant_id AND cost_layer_id` + 1, incremented per action for that layer) — **not** `action.layer_seq`.
   `cost_ledger_entry_id` is the id of the single persisted negative-qty outbound cost entry
   (identified from drafts with `qty_delta < 0` and movement type in `OUT`/`ADJUST`/`TRANSFER`;
   error if not exactly one when CONSUME actions exist). Consumption requires a ledger line id.
5. **Update `item_cost`** state and **emit outbox events** as before.

Because `cost_layer_consumption` is partitioned by `created_at` and `now()` is constant within a
transaction, using the layer's own `layer_seq` could collide under repeated consumption of the same
layer; per-layer max+1 makes repeated consumptions distinct and monotonic (`1,2,3…`), including
multiple postings in the same DB transaction.

## 5. Other pre-existing layer defects found and fixed (explicit)

| Defect | Effect before fix | Fix / evidence |
|---|---|---|
| CONSUME persistence used action amounts as remaining values and `status` from `action.qty == 0` | Full consumption left layer unchanged/OPEN; 3-of-10 left 3@12 instead of 7@28; C-10 `layer_projection_vs_item_cost` mismatch / DM-COST-02 | Persist `qty_remaining/value_remaining/unit_cost/status` from `result.new_layers`; tests: `test_fifo_lifo_partial_consumption_leaves_remaining_not_consumed_amount`, full-exhaustion test |
| `REVALUE` layer actions ignored by repository | T-24 on FIFO/LIFO changed `item_cost.value_base` but not layers (stale layer values/unit costs) | Touched-layer update from `new_layers`; `test_revalue_and_landed_cost_persist_layer_values_for_fifo`; C-10 gate |
| `LANDED` not applied to layers by engine `_value_only` | T-26/T-27 on FIFO/LIFO changed `item_cost.value_base` but not layers | `_value_only` revalues layers for `LANDED` too (value-only, qty unchanged); positive + negative landed tested; C-10 gate |
| `consumption_seq = action.layer_seq`, no `cost_ledger_entry_id` | Duplicate `(layer, seq, created_at)` collisions on repeated same-layer consumption (constant `now()`); no ledger-entry link | Per-layer max+1 sequence; link to aggregate OUT entry; `test_consumption_sequence_is_per_layer_and_monotonic_in_one_transaction` |
| Old consumption rows inserted before cost entries (no entry id available), new layer ids unmapped for consumptions | — | Entries inserted before consumption trail; persisted-id mapping used for layers and entries |
| Estimated outbound old special case used `est_unit` as whole-entry unit cost while value included layer portion | Unit cost inconsistent with value; `estimated` not reflected on ValueResult | Weighted-average unit cost + `estimated` any-portion; unit tests `test_layered_estimated_remainder_*`, `test_layered_outbound_consuming_estimated_layer_*`, integration estimated test |

## 6. Tests added / changed (no weakening)

**Replaced** `test_fifo_lifo_multi_layer_worksheet_outbound_hits_cost_entry_uniqueness_limit[FIFO|LIFO]`
in `app/tests/integration/phase4/test_phase4_worksheet_residual.py` with positive real-Postgres tests:

* `test_fifo_lifo_multi_layer_worksheet_outbound_posts_one_aggregate_entry[FIFO|LIFO]` — receipts
  10@4 + 10@6, worksheet target 5 (Δ−15): one OUT entry (−15 / −70 FIFO, unit 4.666666666667; −15 /
  −80 LIFO, unit 5.333333333333; `layer_id NULL`, not estimated, no residual), item cost 5 / 30 / avg 6
  (FIFO) or 5 / 20 / avg 4 (LIFO), layer states (FIFO 0/0 EXHAUSTED + 5@6=30 OPEN; LIFO 5@4=20 OPEN +
  0/0 EXHAUSTED), two `cost_layer_consumption` rows (qty/value 10/40 + 5/30 FIFO; 10/60 + 5/20 LIFO)
  both seq 1 and linked to the OUT entry, one T-08.
* `test_fifo_lifo_multi_layer_full_exhaustion_then_receipt_and_outbound[FIFO|LIFO]` — target 0
  (Δ−20): both layers EXHAUSTED 0/0, item cost 0/0, one OUT −20/−100, consumption rows sum 20/100,
  then a receipt 5@7 creates layer seq 3 and a worksheet target 2 posts one OUT −3/−21 with
  `layer_id` set to the new layer.
* `test_fifo_lifo_partial_consumption_leaves_remaining_not_consumed_amount[FIFO|LIFO]` — receipt
  10@4, worksheet target 7 (Δ−3): layer 7@28 OPEN (catches old action.qty bug), entry −3/−12 with
  `layer_id`, consumption 3/12 seq 1 linked.

**New** `app/tests/integration/costing/test_fs05_multilayer_outbound.py` (12 real-Postgres tests):

* T-07 adjustment multi-layer FIFO/LIFO (`test_multi_layer_outbound_via_adjustment_posts_one_aggregate_entry`);
* T-20 count variance multi-layer FIFO/LIFO (`test_multi_layer_outbound_via_count_variance_posts_one_aggregate_entry`);
* T-09 transfer with multi-layer source FIFO/LIFO: receipts 10@2 + 10@8, transfer 15 → source
  −60 (FIFO, unit 4) / −90 (LIFO, unit 6), destination layer 15@4=60 / 15@6=90, transaction total
  value 0, two source consumption rows linked to the source OUT entry, destination IN entry linked
  to the destination layer, layer projections match both item costs;
* reversal of a multi-layer T-08 (−20/−100, avg 5) via `PostingPort.reverse`: posts without unique
  collision, reversal IN +20/+100 + new layer 20@5, first two layers EXHAUSTED, item cost 20/100/avg 5,
  all entries replay to item cost/layers (INV-10), original consumption trail append-only (2 rows);
* partial multi-layer reversal (worksheet target 5, −15/−70, avg 4.666666666667): reversal restores a
  single layer 15@4.666666666667 = 70.000000000005; item cost/layers/entries all carry the same
  5e-12 12-dp rounding (`100.000000000005`) so INV-10 holds;
* per-layer `consumption_seq` monotonic: repeated same-layer consumption 1,2,3 in one DB transaction,
  single-layer `layer_id` retained on subsequent outbounds;
* T-24 REVALUE +20 then T-26 LANDED +10 then LANDED −10 on FIFO: layer values 48/72 → 52/78 → 48/72
  and unit costs 4.8/7.2 → 5.2/7.8 → 4.8/7.2, layer sum == item_cost value at every step;
* estimated remainder: FIFO receipts 5@4 + 5@10, adjustment −12 with `negative_inventory_policy=WARN`
  → one OUT −12/−90 unit 7.5 `estimated=true`, `layer_id NULL`; consumption trail only layer portion
  5/20 + 5/50; layers both EXHAUSTED; item cost −2/−20 UNDERWATER.

**Unit / invariant additions:**

* `app/tests/unit/costing/test_costing_engine_units.py`: aggregate entry + weighted-average for
  FIFO/LIFO multi-layer; single-layer `layer_id`; non-terminating 12dp rounding (9.999999999999
  consumed + 23.333333333331 remaining = 33.333333333330); estimated remainder weighted average
  (5@4 + est 5@6 = 50/10 = 5.00, estimated, layer_id NULL); consuming an estimated layer
  (estimated, layer_id NULL); REVALUE/LANDED layer value/unit-cost adjustments.
* `app/tests/invariants/test_costing_methods_golden.py`: weighted-average outbound unit costs
  (FIFO 5.333333333333 / LIFO 5.833333333333) + new `test_layered_outbound_emits_one_aggregate_cost_entry`.
* `app/tests/invariants/test_value_conservation.py`: new
  `test_multi_layer_outbound_conserves_value_with_one_aggregate_entry` (INV-02/10/11/17: one entry,
  Σ entries == value_delta, layer actions sum == −value_delta, remaining + consumed == prior layer
  value, one OPEN + one EXHAUSTED layer).

## 7. Evidence

Disposable container `inv-fs05-fix-pg` (`postgres:17-alpine`, `127.0.0.1:55498`, DB `inventory`,
fresh `alembic upgrade head` → `0043_partition_defaults`; separate `inventory_gate` DB for the
committed gate tenant). Baseline at head 0043: contracts 159, unit 977/5 env skips, migrations 103,
integration 637, invariants 136/1 skip.

| Command | Result |
|---|---|
| `pytest app/tests/integration/costing/test_fs05_multilayer_outbound.py -o addopts='' -q` | **12 passed** |
| `pytest app/tests/integration/phase4/test_phase4_worksheet_residual.py -o addopts='' -q` | **14 passed** (was 10; replaced 2 pinned 409 tests with 6 positive tests) |
| `pytest app/tests/integration/costing app/tests/integration/phase4/test_phase4_worksheet_residual.py app/tests/integration/phase4/test_phase4_worksheet_count_policy.py -o addopts='' -q` | **75 passed** (32.03s) |
| `pytest app/tests/integration/inventory_ledger -o addopts='' -q` | **88 passed** (52.23s) |
| `pytest app/tests/integration/phase3 -o addopts='' -q` | **23 passed** (59.75s) |
| `pytest app/tests/unit -o addopts='' -q` (with disposable DB) | **984 passed, 5 skipped** (107.00s; baseline 977/5, +7 new unit tests) |
| `pytest app/tests/invariants -o addopts='' -q` (with disposable DB) | **138 passed, 1 skipped** (13.32s; baseline 136/1, +2 new invariant tests) |
| `pytest app/tests/contracts -o addopts='' -q` | **159 passed** (87.80s; unchanged) |
| `pytest app/tests/migrations -o addopts='' -q` | **103 passed** (301.00s; unchanged) |
| `pytest app/tests/integration -o addopts='' -q` (full) | **649 passed, 4 skipped** (595.76s; 653 collected = baseline 637 total + 16 new tests: +4 net in `test_phase4_worksheet_residual.py`, +12 in `test_fs05_multilayer_outbound.py`) |
| `ruff check` on changed Python files | clean |
| `mypy app/modules/costing/engine.py app/modules/costing/repository.py` | Success — no issues in 2 source files |
| `python3 tools/phase3_checks.py --dsn postgresql://inventory:...@127.0.0.1:55498/inventory_gate --tenant e55453ba-8e71-4b1d-8d07-ba81456927f5 --checks C-10,C-11 --json` | exit 0: **C-10 PASS** (item_costs_checked=4, item_cost_vs_cost_ledger_entries 0, layer_projection_vs_item_cost 0 layer_sum_mismatches / 0 nonlayer_open_layers, balance_value_projection 0, method grain 0); **C-11 PASS** (all posting-link components 0) |
| same gate DB, full runner `--tenant e55453ba-8e71-4b1d-8d07-ba81456927f5 --json` | exit 0: **22/22 gates PASS**, gate_violations=0, report_only=0, selected=22 |

Committed gate tenant (seeded by real writers via `PostingPort` on `inventory_gate`): FIFO item
receipts 10@4 + 10@6 → T-24 +20 → T-26 +10 → T-08 worksheet Δ−15 → T-07 adjustment −2 → T-09 transfer
2 to a destination location → ledger reversal of the T-08; LIFO item receipts 10@4 + 10@6 → T-08 Δ−15
→ T-07 −5 → receipt 5@9 → T-09 transfer 5. C-10 checks 4 item_costs (FIFO source/destination, LIFO
source/destination) with zero layer/value/entry mismatches.

## 8. Contract / head / count impact

None: **no migration**, no change to `alembic` head (`0043_partition_defaults`, 43 revisions), no
table/column/index/constraint change (`uq_entry_line_run` kept as INV-17), no API/route/scope/DTO or
contract-fragment change (contracts 159 unchanged; runtime OpenAPI untouched). `cost_layer_consumption`
and all existing columns are reused; no new tables. Model count unchanged (24 costing tables).

## 9. Residual / notes

1. **Reversal representation:** ledger reversal of a multi-layer OUT (e.g. T-08 reverse) posts an
   inbound `ADJUST` movement and creates **one new layer at the weighted-average cost** (20@5 for the
   −20/−100 case), rather than restoring the original per-layer split. Value/qty are conserved exactly
   for exact weighted averages; for a non-exact weighted average (e.g. 15 units at 70/15 =
   4.666666666667) the destination layer value is `q12(15 × 4.666666666667) = 70.000000000005`, a
   12-dp rounding drift of 5e-12 that is reflected consistently in item_cost, layers, ledger entry and
   physical line. `CostingEngine.value_reverse` / `CostingRepository.persist_reversal` remain unused
   (pre-existing); FS-05 §5.4's "restores original cost via new layer/adjustment representation"
   wording matches the value-conserving single-layer behaviour, not a layer-split restore.
2. **Non-exact multi-layer transfer rounding:** the transfer paired leg stores only the 12-dp
   weighted-average unit cost (`_transfer_units`), so a transfer spanning layers whose weighted
   average is non-terminating (e.g. 15 units, 70/15) yields destination value 70.000000000005 and a
   T-09 header total of 5e-12 instead of 0. Our transfer test uses a case with exact weighted average
   (FIFO 60/15=4, LIFO 90/15=6). This is the pre-existing 12-dp unit-cost design, not introduced by
   the fix; review 19 independently reproduced it and accepts it as documented residual M1 (consistent
   across ledger/entry/item_cost/layers; 22/22 gates pass; optional zero-drift follow-up).

3. **Negative-position C-10 caveat (pre-existing):** a WARN-policy FIFO/LIFO outbound beyond available
   layers leaves layers 0/0 while `item_cost.qty_on_hand`/`value_base` are negative (estimated
   UNDERWATER position). C-10's `layer_projection_vs_item_cost` has no underwater exception, so it
   flags a layer_sum_mismatch for that legitimate state (review 19 reproduced: FIFO 5@4+5@10, −12 →
   item_cost −2/−20, layers 0/0, C-10 FAIL 1). Not introduced by this fix; documented residual M2.
   Follow-up: add a C-10 underwater exception/note or accept explicitly.

4. **Layered cost-object concurrency observation (pre-existing, flagged by review 19):** the module
   docstring mentions a cost-object advisory lock, but the live path serializes same-position postings
   with the balance-row `FOR UPDATE`; two postings for the same layered cost object via different
   balance rows (status/ownership/qty_class) could race layer updates and per-layer
   max(consumption_seq)+1. Not introduced by this fix; owner = costing workstream; not fixed here.
3. **Negative positions on layer methods:** layers are never negative (FS-05 §5.4; INV-15) while
   `item_cost.qty_on_hand/value_base` can go negative (UNDERWATER) with estimated entries. C-10's
   `layer_projection_vs_item_cost` compares layer sums to `item_cost` for layer methods without an
   underwater exception, so a FIFO/LIFO cost object in a negative position would show a layer-sum
   mismatch if C-10 were run on it. The gate tenant has no negative position; this is a pre-existing
   gate/accounting caveat, not a regression from this fix.
4. Worksheet LIFO/FIFO averaging was deliberately unimplemented in review 19 (normal layer costing
   retained as decided in `worksheet-count-audit.md` §13.3); **implemented post-closure 2026-12-28
   (review 20)** per NetSuite *Creating an Inventory Worksheet* — see
   [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md) and `worksheet-count-audit.md` §13.3.
5. Not edited here (lead-owned): `PHASE4-STATUS.md`, `RESIDUAL-REGISTER.md`, `RELEASE-READINESS.md`,
   `design/DATA-MODEL.md`, `design/ARCHITECTURE.md`, `feature-sets/FS-05.md`, contracts/migrations.

## 10. Files changed

* `app/modules/costing/engine.py` — aggregate outbound entry; LANDED layer revaluation.
* `app/modules/costing/repository.py` — final layer-state persistence from `new_layers`; touched-layer
  updates; consumption trail with per-layer sequence and aggregate-entry link.
* `app/tests/integration/phase4/test_phase4_worksheet_residual.py` — replaced 409 test with positive
  multi-layer worksheet/full-exhaustion/partial tests + helpers.
* `app/tests/integration/costing/test_fs05_multilayer_outbound.py` — new T-07/T-20/transfer/reversal/
  sequence/revalue-landed/estimated real-Postgres tests.
* `app/tests/unit/costing/test_costing_engine_units.py` — new engine unit tests.
* `app/tests/invariants/test_costing_methods_golden.py`,
  `app/tests/invariants/test_value_conservation.py` — aggregate-entry/weighted-average/conservation
  invariants.
* `inventory-data-model/phase4/worksheet-count-audit.md` — §13 updated (limitation fixed; historical
  note retained; new evidence).
* `inventory-data-model/phase4/fs05-multilayer-fix.md` — this document.

## 10. Independent review 19 (2026-12-28; task-60, p3-reviewer)

Review 19: [verification/19-fs05-multilayer-fix-review.md](../verification/19-fs05-multilayer-fix-review.md) —
**0 BLOCKER / 0 MAJOR / 3 MINOR; review 18 MAJOR-1 CLOSED; FS-05 open release risk removed.**

- Reviewer own environment: disposable PG17.12 `inv-fs05-rev-pg-2026` (removed), fresh head `0043`; 8 own
  DB probes + pure-engine probes independent of author tests; real-writer multi-layer gate tenant
  (FIFO/LIFO receipts, T-24/T-26, T-08, T-07, T-09, reversal) → **22/22 gates PASS, C-10 PASS
  (4 item_costs, 0 layer/value/entry mismatches), C-11 PASS**; non-exact T-09 tenant also 22/22 +
  C-10/C-11 PASS; negative FIFO tenant fails C-10 as expected (pre-existing caveat M2).
- Reviewer suites: contracts 159, unit 989, invariants 138/1 skip, migrations 103, full integration
  653 passed / 0 failed / 0 skipped (with `DATABASE_URL` set); targeted costing+worksheet 75;
  inventory_ledger+phase3 111. Total **2,043 collected** (2,042 pass + 1 pre-existing role skip).
- Reviewer verdict on residuals: M1 5e-12 rounding on non-exact multi-layer T-09 transfer/partial
  reversal — **accept as documented residual** (pre-existing 12-dp design; consistent; gates pass);
  M2 pre-existing C-10 negative-position caveat — **confirmed, accept/documented**; M3 lead docs still
  showing FS-05 open — **fixed by lead rebase** (STATUS/README/INVENTORY-DATA-MODEL/RELEASE-READINESS/
  PHASE4-STATUS/PLAN/residuals/RESIDUAL-REGISTER/design docs). Additional pre-existing observation
  about layered cost-object concurrency locking (balance-row serialization, no per-cost-object
  advisory lock) flagged for the costing owner, not counted.
- Lead verification after the fix: contracts 159, unit 989, migrations 103, integration 653,
  invariants 138 pass/1 skip → **2,043 collected, 0 failures**; fresh 0043 oracle
  288/865/828/561/1260 + 92 partitions, baseline 86/57/43/300 + 35/35, chain 43, `phase3_checks`
  22/22, validate 52/52, runtime==contract 988/1,266 (0 skeletons, 276 deprecated, 1,247 scoped),
  ruff/mypy clean (294 files). No migration/head/contract change.
- **Release:** review 18's FS-05 open release risk is removed. Release remains CONDITIONAL GO for the
  fresh-rebuild path; commit/PR/full CI (explicit authorization), PG16 CI, P4-4a ops, P4-5a/P4-3b/D-13/
  Phase 1 residuals, fresh-rebuild ops/UAT/sign-offs remain as in `RESIDUAL-REGISTER.md` §7.
