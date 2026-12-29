# FS-05 post-closure fixes — exact value carry (review 19 M1) + NetSuite-style worksheet LIFO/FIFO averaging

**Date:** 2026-12-28 · **Head:** `0043_partition_defaults` (43 revisions; **unchanged**) · **Migration:** none
**Task:** `task-61` (`fs05-costing-2`) · **Write scope:** `app/modules/costing/engine.py`,
`app/modules/costing/repository.py`, `app/modules/inventory_ledger/costing.py`, `app/tests/unit/costing/`,
`app/tests/invariants/`, `app/tests/integration/costing/`, `app/tests/integration/phase4/test_phase4_worksheet_residual.py`,
this document.
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL 17.12 only (`inv-fs05-fix2-pg`,
`127.0.0.1:55502`, fresh `alembic upgrade head` → `0043_partition_defaults`, removed after runs);
`inv-s0-gate` untouched. No edits to other agents' files (`inventory_ledger/service.py`, `costing/locks.py`,
`tools/phase3_checks.py`, lead-owned docs) — recommended wording for those docs is in §7.
No contract/API/DTO/route/migration/head change.
> **Backlog tranche 1 update (2026-12-28; task-68 + follow-up; review 21):** two residual notes listed in this document are now **fixed**: (1) partial single-layer split rounding — `consume_layers` partial take uses FS-05 §5.4 `q12(value_remaining × take / qty_remaining)` (15/70 take 3 → 14 + 56 exact); (2) estimated-flag propagation on paired transfers — destination layer/entries inherit `estimated=true` for FIFO/LIFO + AVERAGE/GROUP_AVERAGE/STANDARD, and `inventory_transaction.cost_estimated` + line `cost_estimated` now persist the costing result. Remaining notes: reversal restores value via a compensating entry (not original layer history); reversal of an estimated transfer keeps `estimated=true` on the OUT leg consuming the estimated destination layer (and thus the header), while the source inbound reversal leg is false — pinned by `test_reversal_of_estimated_transfer_keeps_layer_estimated_semantics` — see [review 21](../verification/21-backlog-tranche-review.md); **new non-blocking residual note R-21-1:** reversing an estimated WARN T-09 leaves source `item_cost` 10/70 but layers `12/90` (exhausted original layers + compensating layer 12@7.5), which fails C-10's positive-position layer projection on such a tenant (21/22 gates, only C-10; pre-existing exact reversal carry of the estimated remainder; values/totals exact; clean fixtures/averaged tenants unaffected; owner costing); restored positive 10/70 row keeps `status=UNDERWATER` (pre-existing secondary observation); item-level lock coarseness/direct-repo/import-savepoint/config/READ COMMITTED; first-receipt fiscal-period insert nuance.

**NetSuite authority (external reference data only):** [Creating an Inventory Worksheet](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_161981128590.html) —
"When you use the Adjust Inventory Worksheet with LIFO or FIFO costing, the cost of any item you adjust is
averaged. NetSuite ignores LIFO or FIFO, and your costing history is lost."

---

## 0. Outcome

| Item | Result |
|---|---|
| **Part A — review 19 M1** (5e-12 drift on non-exact multi-layer T-09 transfer + partial multi-layer reversal) | **FIXED.** Exact outbound consumed value is carried into the paired transfer inbound leg and into reversals of outbound lines. Non-exact FIFO 10@4+10@6 transfer 15: source −15/−70, dest +15/+70, **header `total_value_base == 0` exactly**, dest layer value **70 exact**; partial T-07 FIFO −15/−70 reversed restores item/layers/entries to **100 exactly** (not 100.000000000005). |
| **Part B — worksheet LIFO/FIFO averaging** (replaces the deliberate P4-5a deviation) | **IMPLEMENTED** per NetSuite authority: T-08 `WORKSHEET` on FIFO/LIFO cost objects averages current on-hand cost, consumes **all** open layers in full (history lost), creates **one** new layer at the average (target > 0), and posts **one** aggregate IN/OUT cost entry. T-07/T-20/T-23/transfers and AVERAGE/STANDARD/GROUP_AVERAGE keep normal costing. |
| Head / migrations / contracts | unchanged: `0043_partition_defaults`, 43 revisions, no migration; contracts 159 unchanged; no route/scope/DTO change. |
| Other workstreams | `fs05-locking` (service.py/locks.py/locking tests), `c10-underwater` (phase3_checks.py/tests/gates), lead doc rebase — **not edited here**. |

---

## 1. Part A — zero-drift value carry (review 19 M1)

### 1.1 Root cause

The ledger adapter (`LedgerCostingAdapter.value_line`) stored only the 12-dp weighted-average unit cost
for the outbound leg of a paired transfer, and a reversal inbound movement (`raw_type=REVERSAL`, qty > 0)
was valued by the engine from `unit_cost` alone. The engine therefore recomputed
`value = q12(qty × unit_cost)`. For a non-exact weighted average (e.g. 15 units consumed for 70 →
`unit_cost = 4.666666666667`), `q12(15 × 4.666666666667) = 70.000000000005` instead of the exact consumed
value `70`. Symptoms reproduced by review 19 M1: T-09 header `total_value_base = 0.000000000005`;
destination layer/item cost `70.000000000005`; partial multi-layer T-08 reversal restored
`100.000000000005` instead of `100`.

### 1.2 Design (minimal explicit API)

* **`ValueMovement.exact_inbound_value: Decimal | None = None`** (`engine.py`): exact value of an inbound
  leg whose outbound counterpart was already valued. Validated in `__post_init__`: only for inbound
  movements (`qty_delta > 0`) and non-negative (INV-15); quantized with `q12`. It is honoured **only**
  in `_value_layered` and `_value_average` inbound branches. `_value_standard` deliberately ignores it
  (see §1.4). Physical inbound receipts never set it from an arbitrary `value_base`; only the adapter's
  paired-transfer and reversal paths do.
* **`create_layer(..., exact_value: Decimal | int | str | None = None)`** (`engine.py`): overrides the
  derived `q12(qty × unit_cost)` so a layer can hold an exact `value_remaining` while its `unit_cost`
  remains the 12-dp derived unit (`q12(value/qty)`). Negative override rejected (INV-15). Without the
  override, behaviour is unchanged.
* **`_value_layered` inbound** (`engine.py`): when `exact_inbound_value` is set:
  `value = q12(exact_inbound_value)`, `unit = q12(value/qty)`, `estimated = False`; the new layer is
  created with `exact_value=value`, `unit_cost=unit`; the CREATE action and the single IN cost entry use
  the exact qty/unit/value; `new_state` adds the exact value (avg recomputed from item_cost);
  `last_purchase_price = unit if unit > 0 else current.last_purchase_price` (unchanged rule);
  `ValueResult.unit_cost = entry.unit_cost = q12(value/qty)`. Identity methods (SPECIFIC/LOT) keep their
  one-unit rule.
* **`_value_average` inbound** (`engine.py`): same exact value/unit override; IN entry value exact;
  `new_state` value exact; `avg_cost = new_state.value/new_qty`; `last_purchase_price = unit` when > 0
  (unchanged rule). GROUP_AVERAGE (which falls back to AVERAGE) is covered by the same branch.
* **`_value_standard`** (`engine.py`): unchanged. Standard receipts/reversals value at `qty × standard`
  and are exact by construction for paired transfer/reversal legs (same standard at both ends); applying
  an arbitrary exact hint would change PPV `(actual − standard) × qty` semantics. Documented in code and
  pinned by `test_standard_inbound_ignores_exact_inbound_value_and_keeps_ppv`.
* **Adapter `_transfer_units`** (`inventory_ledger/costing.py`): value type changed from `Decimal` to
  `tuple[Decimal, Decimal]` = `(weighted_unit_cost, exact_consumed_value)`.
  * Transfer outbound (`qty < 0`, `mapped_type == TRANSFER`): after posting, when `result.unit_cost > 0`
    store `(result.unit_cost, abs(result.value_delta))`. (The `unit_cost > 0` guard is the existing
    pairing condition; zero-cost outbounds keep their previous fallback behaviour.)
  * Paired transfer inbound (`qty > 0`, `unit_cost is None`): pop the existing key
    `(transaction_id, item, lot, serial)`, set both `unit_cost` and `exact_inbound_value` from the tuple.
    Matching key/semantics are unchanged; exact-average transfers keep identical numbers (existing
    exact T-09 test unchanged).
  * Ledger reversal (`raw_type == "REVERSAL"`, `qty > 0`, `value_delta is not None`):
    `exact_inbound_value = q12(abs(value_delta))`, `unit_cost = q12(exact_inbound_value/qty)`.
    `LedgerService.reverse()` already sets `value_base = -original_line.value_base` and `post()` already
    passes `value_delta=movement["value_base"]` to `value_line` at the real posting boundary (no edit to
    service.py needed).
  * Outbound reversals (`raw_type == "REVERSAL"`, `qty < 0`) keep normal layer consumption: consuming a
    whole layer is exact (`value_remaining`); partial consumption of a layer with a non-exact unit cost
    keeps the pre-existing `q12(take × unit_cost)` split rounding (§5.1). `value_delta` is not used as an
    arbitrary inbound value for normal physical receipts.
  * All paired transfer raw types mapped to `TRANSFER` (T-09 `TRANSFER`, T-10 `TO_FULFILLMENT`, T-11
    `TO_RECEIPT`, `BIN_TRANSFER`, `STATUS_CHANGE`, T-21-23 ownership/consigned moves) use this same
    keyed adapter path; the integration tests exercise it through T-09.
* **`sync` path note:** `CostingEngine.value_reverse` / `CostingRepository.persist_reversal` remain unused
  by the live path (pre-existing); live reversals are `LedgerService.reverse` → `post` → `value_line`.

### 1.3 Resulting invariants

* Transfer: source OUT entry value = −consumed; destination IN entry value = +consumed exactly; T-09
  header `total_value_base == 0`; destination layer `value_remaining == consumed`; destination
  `item_cost.value_base` = consumed; `unit_cost = q12(consumed/qty)`; source OUT entry unit = weighted
  average; layer projection == item_cost (INV-10/11/13/17, C-10).
* Reversal of an outbound: reversal IN entry/layer/item value = exact reversed `abs(value_delta)`; exact
  restoration of the pre-outbound item value for `10@4 + 10@6` (70/80 and 100 back to 100/100).
* Reversal of a transfer (both legs): source restored exactly (20/100), destination zeroed (0/0),
  reversal header `total_value_base == 0` exactly.
* AVERAGE non-exact transfer: source out = `q12(-require × avg_cost)`, dest in = exact same value, header
  0 exact (already numerically equal to the old recomputation, now carried explicitly). Pinned by
  `test_average_method_non_exact_transfer_pairs_exact_value_with_zero_header`.
* Standard: unchanged (PPV intact; see §1.2).
* SPECIFIC/LOT: inbound exact carry supported for qty 1; no change to one-unit validation.

---

## 2. Part B — NetSuite-style worksheet LIFO/FIFO averaging

### 2.1 Authority and scope

Oracle NetSuite Help, *Creating an Inventory Worksheet*
(<https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_161981128590.html>): "When you
use the Adjust Inventory Worksheet with LIFO or FIFO costing, the cost of any item you adjust is
averaged. NetSuite ignores LIFO or FIFO, and your costing history is lost."

**Applies ONLY to T-08 `WORKSHEET` movements on FIFO/LIFO cost objects.**
* `ValueMovement.worksheet_average_layers: bool = False` (`engine.py`). The adapter
  (`LedgerCostingAdapter.value_line`) sets it **only** when `raw_type == "WORKSHEET"` and
  `ctx.costing_method in {"FIFO", "LIFO"}` (cost-object method, after any group fallback).
* Unchanged normal layer/costing paths: T-07 `ADJUSTMENT`, T-20 `COUNT_VARIANCE`, T-23
  `CONSIGNED_ADJUST`, T-09/T-10/T-11/T-29/T-30 transfers, T-21/T-22 ownership moves, T-24/T-25/T-26/T-27/
  T-28 value documents, receipts/returns/builds, reversals (reversal lines are `REVERSAL` → normal
  inbound/outbound; see §2.5). `AVERAGE`, `GROUP_AVERAGE` and `STANDARD` are not routed to the layered
  branch at all; `SPECIFIC`/`LOT` never get the flag (and worksheets reject lot/serial lines under P4-5a
  guards). The existing group-average worksheet prohibition is untouched (post-time `409 COSTING_ERROR`).

### 2.2 Engine semantics (`CostingEngine._value_worksheet_average`)

The worksheet target is absolute; the ledger posts `qty_delta = target − live on-hand`.

1. **Average basis:** `qty_old = current.qty_on_hand`, `value_old = current.value_base`.
   * `qty_old > 0`: `avg = q12(value_old / qty_old)` (not estimated).
   * `qty_old <= 0`: fallback in order `current.avg_cost` if > 0 (not estimated) → `last_purchase_price`
     (`estimated = True`) → caller `movement.unit_cost` (not estimated) → `ZERO` (`estimated = True`).
2. **Target:** `new_qty = q12(qty_old + qty_delta)`; engine guard rejects `new_qty < 0` (worksheet
   document validation already rejects negative targets). `new_value = q12(new_qty × avg)` when
   `new_qty > 0` else `0`; `delta_qty = qty_delta`; `delta_value = q12(new_value − value_old)`.
3. **Layers (history lost):** every layer with remaining qty (all OPEN layers) gets a
   `LayerAction("CONSUME", layer_id, layer_seq, layer_date, qty=layer.qty_remaining,
   value=layer.value_remaining, unit_cost=layer.unit_cost, estimated=layer.estimated)` and is persisted
   as `qty_remaining=0, value_remaining=0, status="EXHAUSTED"`. If `new_qty > 0`, ONE new layer is
   created at `avg` (`qty_original=qty_remaining=new_qty`, `value_remaining=new_value` exact via
   `create_layer(exact_value=new_value)`, `unit_cost=avg`, `layer_date = movement.layer_date or
   transaction_date`, `layer_seq = max(old seqs)+1`, `estimated` = fallback flag) with a
   `LayerAction("CREATE", ...)`; `new_layers = exhausted old layers + new layer`. If `new_qty == 0` no
   new layer is created (all old layers exhausted).
4. **One aggregate cost entry (INV-17):**
   * `delta_qty > 0` → `CostEntryDraft("IN", delta_qty, q12(delta_value/delta_qty), delta_value,
     layer_id=None, estimated=estimated)`;
   * `delta_qty < 0` → `CostEntryDraft("OUT", delta_qty, q12(abs(delta_value)/abs(delta_qty)),
     delta_value, layer_id=None, estimated=estimated)`.
   `ValueResult.unit_cost = entry.unit_cost`; `value_delta = delta_value`; `qty_delta = delta_qty`.
   Note `layer_id` is intentionally `None` even for a single old layer: layer detail is in the
   consumption trail / CREATE action, and the entry is the net rollover.
5. **State / GL / events:** `new_state = current.with_qty_value(new_qty, new_value, avg_cost=avg,
   status="UNDERWATER" if new_qty < 0 else current.status)`; `last_purchase_price` is preserved (a
   worksheet average is not a purchase). Positive net qty: RCPT GL intents via `_gl("RCPT", ...)` (debit
   asset / credit offset; none when value 0). Negative net qty: COGS/XFROUT intents identical in shape to
   the normal layered outbound branch. Events come from `_events(...)` (entry IN on a layer method emits
   `cost.layer.created`, OUT emits `cost.layer.updated`, plus `cost.engine.status`).
6. **Invariants:** item_cost value == Σ all entries since inception (INV-10); remaining layer value ==
   item_cost value (DM-COST-02 / C-10 layer projection); Σ actions CONSUME values == prior layer total
   value (history recorded as fully consumed); CREATE value == new layer value; `new_value ==
   value_old + delta_value`; INV-13/INV-17 hold. Consumption trail is append-only.

Examples (receipts 10@4 + 10@6 → 20 / 100, avg 5):

| Target (Δqty) | Entry | New layer(s) | item_cost | Consumption trail |
|---|---|---|---|---|
| 5 (−15) | OUT −15 / −75, unit 5, `layer_id=NULL` | 10@4 → EXHAUSTED 0/0; 10@6 → EXHAUSTED 0/0; seq3 OPEN 5@5=25 | 5 / 25 / avg 5 | 2 rows: 10/40 + 10/60, both linked to OUT entry, seq 1 |
| 0 (−20) | OUT −20 / −100, unit 5 | both old EXHAUSTED; no new layer | 0 / 0 | 2 rows: 10/40 + 10/60 linked |
| 25 (+5) | **IN +5 / +25**, unit 5, `layer_id=NULL` | both old EXHAUSTED; seq3 OPEN 25@5=125 | 25 / 125 / avg 5 | 2 rows: 10/40 + 10/60, both linked to the **positive IN** rollover entry |
| 5 single layer 10@4 | OUT −5 / −20, unit 4 | old 10@4 EXHAUSTED 0/0; seq2 OPEN 5@4=20 | 5 / 20 / avg 4 | 1 row 10/40 linked |
| 7 single layer 10@4 | OUT −3 / −12, unit 4 | old 10@4 EXHAUSTED 0/0; seq2 OPEN 7@4=28 | 7 / 28 / avg 4 | 1 row 10/40 linked |
| 5 empty item (no basis) | IN +5 / 0, unit 0, `estimated=true` | seq1 OPEN 5@0=0, estimated | 5 / 0 / avg 0 | none |

Non-exact average example: 2@3 + 1@4 → 3 / 10, avg `3.333333333333`; target 2 (Δ−1) → OUT −1 /
−3.333333333334, unit 3.333333333334; old two layers EXHAUSTED; new seq3 2 @ 3.333333333333 =
6.666666666666; item 2 / 6.666666666666 / avg 3.333333333333; trail 2/6 + 1/4; layer sum == item_cost
exactly. Target 5 (Δ+2) → IN +2 / +6.666666666665, unit 3.333333333333, layer 5 @ 3.333333333333 =
16.666666666665, item 5 / 16.666666666665 / avg 3.333333333333.

### 2.3 Repository consumption-link rule (`CostingRepository.persist_value_result`)

For `CONSUME` actions the trail is still append-only and per-layer `consumption_seq` is still next
per-layer max+1. The cost-entry link now accepts the worksheet rollover:
* if there is exactly **one** negative-qty entry with movement type in `{OUT, ADJUST, TRANSFER}`, link
  to it (all normal layered outbounds; strict existing rule);
* else if the result has exactly **one** cost entry and it is a positive-qty `IN` entry, link to it
  (FIFO/LIFO worksheet averaging rollover when target > current on-hand);
* else raise `CostingValidationError("a layered outbound must persist exactly one negative-quantity cost
  entry (INV-17)")`.
So normal outbound still requires exactly one negative entry; only the single-entry positive IN rollover
is additionally accepted. CREATE layers are inserted first and the old CONSUME-touched layers are
updated from `new_layers` (same as review 19 fix), so old layers are persisted `EXHAUSTED 0/0` and the
new layer persisted with its exact value.

### 2.4 Reversal of an averaged worksheet

Reversal lines carry `movement_type="REVERSAL"` (qty > 0, `value_base = −original.value_base`), so the
adapter does **not** set `worksheet_average_layers`; Part A carries the exact reversed value into the
normal FIFO/LIFO inbound path: one new compensating layer is created at the average; old/worksheet
layers remain as history (EXHAUSTED old layers + the OPEN worksheet layer); the original layer split is
**not** restored (costing history was already lost).
* 20/100 → T-08 target 5 (−15/−75) → reverse (+15/+75) ⇒ item 20/100/avg5; layers: 0/0, 0/0, 5@5=25,
  15@5=75; entries Σ = 20/100 (INV-10); 2 original consumption rows unchanged.
* 3/10 avg 3.333333333333 → T-08 target 2 (−1/−3.333333333334) → reverse (+1/+3.333333333334) ⇒ item
  **3 / 10 exactly** (not 10.000000000005); layers: two 0/0, 2@3.333333333333=6.666666666666,
  1@3.333333333334=3.333333333334; layer sum 10.000000000000; Σ entries 10.000000000000.
* No layer split history restore beyond that (FS-05 §5.4 new-layer/adjustment representation wording
  still applies).

### 2.5 Tests that assumed layer retention on T-08 (updated)

* `app/tests/integration/phase4/test_phase4_worksheet_residual.py` — 18 tests:
  * `test_fifo_lifo_worksheet_averages_cost_and_replaces_layers[FIFO|LIFO]` (renamed from
    `..._posts_consume_layers_without_averaging`): 10@4 target 5 → item 5/20/4; old layer seq1
    EXHAUSTED 0/0 + new seq2 OPEN 5@4=20; OUT −5/−20 unit 4 `layer_id=NULL`; trail 10/40 linked.
  * `test_fifo_lifo_multi_layer_worksheet_averaged_outbound_posts_one_aggregate_entry[FIFO|LIFO]`:
    target 5 on 10@4+10@6 → item 5/25/avg5; two old EXHAUSTED 0/0; one new seq3 OPEN 5@5=25; OUT
    −15/−75 unit 5 `layer_id=NULL`; trail 10/40+10/60 linked, Σ 20/100; T-08 −15/−75; layer projection.
  * `test_fifo_lifo_multi_layer_full_exhaustion_then_receipt_and_outbound[FIFO|LIFO]`: target 0 → both
    EXHAUSTED, no new layer, OUT −20/−100; receipt 5@7 seq3; target 2 → avg 7, receipt layer EXHAUSTED
    0/0 with trail 5/35, new seq4 OPEN 2@7=14, item 2/14/avg7, OUT −3/−21 unit 7 `layer_id=NULL`.
  * `test_fifo_lifo_partial_consumption_leaves_remaining_not_consumed_amount[FIFO|LIFO]`: 10@4 target 7
    → item 7/28/4; old seq1 EXHAUSTED 0/0; new seq2 OPEN 7@4=28; OUT −3/−12 unit 4 `layer_id=NULL`;
    trail 10/40.
  * **New** `test_fifo_lifo_worksheet_target_above_current_averages_and_posts_positive_rollover[FIFO|LIFO]`:
    target 25 → item 25/125/avg5; new seq3 25@5=125; IN +5/+25 unit 5; trail 10/40+10/60 linked to the
    positive IN entry.
  * **New** `test_fifo_lifo_worksheet_positive_target_with_no_layers_uses_zero_cost_fallback[FIFO|LIFO]`:
    empty item target 5 → item 5/0/avg0; layer seq1 5@0 estimated; IN +5/0 unit 0 `estimated=true`;
    no consumption rows; INV-10 holds.
* `app/tests/integration/costing/test_fs05_multilayer_outbound.py` — **30 tests** (was 12):
  * reversal tests moved off T-08 to layer-retaining T-07: full reversal
    (`test_multi_layer_posting_reversal_conserves_value_without_unique_collision[FIFO|LIFO]`) and
    partial exact restoration
    (`test_partial_multi_layer_reversal_restores_exact_value_without_rounding_drift[FIFO|LIFO]`,
    FIFO +15/+70 exact, LIFO +15/+80 exact, item 20/100/5; old 5e-12 expectation removed);
  * **new** non-exact T-09 transfer
    (`test_non_exact_multi_layer_transfer_carries_exact_consumed_value_and_zeroes_header[FIFO|LIFO]`,
    FIFO dest 15/70 exact, LIFO 15/80 exact, header 0 exact, trail 2 rows linked to OUT, dest IN linked
    to dest layer);
  * **new** AVERAGE non-exact transfer
    (`test_average_method_non_exact_transfer_pairs_exact_value_with_zero_header`: 3/10 avg
    3.333333333333, transfer 2 → −6.666666666666 / +6.666666666666, header 0 exact);
  * **new** reversal of non-exact T-09 both legs
    (`test_reversal_of_non_exact_transfer_restores_source_exactly_and_zeroes_destination[FIFO|LIFO]`:
    source 20/100/5 exact, dest 0/0, source 2 old layers + seq3 15@unit=70/80, dest layer EXHAUSTED,
    header 0 exact, dest trail 15/70-or-80 linked to reversal OUT);
  * **new** averaged T-08 on FIFO/LIFO via `PostingPort.post_worksheet`: target 5
    (`test_worksheet_multi_layer_average_posts_one_aggregate_entry_and_replaces_layers`), target 0
    (`..._target_zero_exhausts_all_layers`), target above current
    (`..._target_above_current_posts_positive_rollover`), non-exact average
    (`test_worksheet_average_non_exact_average_keeps_item_and_layer_exact`), reversal of averaged
    worksheet (`test_reversal_of_averaged_worksheet_does_not_restore_history_and_carries_exact_value`),
    reversal of non-exact averaged worksheet
    (`test_reversal_of_non_exact_averaged_worksheet_restores_exact_original_value`).
  * existing T-07/T-20/exact T-09/consumption-seq/REVALUE+LANDED/estimated tests unchanged and passing.

### 2.6 Existing note on T-08 single-layer numbers

For a single layer with exact unit cost (10@4), final item_cost/layer numbers stay 5/20/4 and one open
layer 5@4 (as before); what changes is that the old layer is now EXHAUSTED 0/0 and a new layer exists
(history lost). Consumers relying on layer identity across a worksheet must not.

---

## 3. Pure / invariant test additions

* `app/tests/unit/costing/test_costing_engine_units.py` — **34 tests** (was 19; +15):
  exact `create_layer` override (70 vs 70.000000000005); layered exact inbound carry; average exact
  inbound carry; standard ignores exact hint / PPV preserved; exact-field validation; worksheet target
  below (FIFO/LIFO), target 0 (FIFO/LIFO), target above current (FIFO/LIFO), non-exact average both
  directions, fallback bases (avg_cost / last_purchase_price estimated / caller unit_cost / zero),
  non-worksheet adjustment keeps layer history.
* `app/tests/invariants/test_costing_methods_golden.py` — **+2**: `test_worksheet_lifo_fifo_averaging_golden`
  (FIFO == LIFO averaged outcome 5 / −75 / 25 / 25), `test_exact_inbound_value_carry_golden` (20/100/5;
  layer 70 exact).
* `app/tests/invariants/test_value_conservation.py` — **+2**:
  `test_exact_inbound_value_carry_conserves_value_without_rounding_drift` (FIFO/LIFO; INV-02/10/11),
  `test_worksheet_averaging_conserves_value_and_loses_history` (FIFO/LIFO; target 5 and target 25;
  consumed actions == prior layer value; created == new layer value; Σ entries == Δitem value; layer
  sum == item_cost).

---

## 4. Evidence

Environment: disposable `inv-fs05-fix2-pg` (`postgres:17-alpine` / PostgreSQL 17.12, `127.0.0.1:55502`,
DB `inventory`), fresh `alembic upgrade head` → `0043_partition_defaults`; removed after runs.
`TEST_DB_PROFILE=url`, `DATABASE_URL`/`TEST_DATABASE_URL=postgresql+asyncpg://inventory:…@127.0.0.1:55502/inventory`.

> **Environment note:** the first *sequential* full integration attempt hit a Docker-VM disk-full
> condition (`asyncpg.exceptions.DiskFullError` in `phase3/test_phase3_gates.py` fixture seed; the
> container exited and later tests/migrations skipped). That attempt is **not** evidence of a code
> defect; the container was recreated fresh on `55502` (`alembic upgrade head` → `0043`) and the
> integration + migrations suites were rerun cleanly with xdist. No code/test changes were made
> between the attempts (only this document).

| Command | Result |
|---|---|
| `pytest app/tests/integration/costing/test_fs05_multilayer_outbound.py -o addopts='' -q` | **30 passed** (was 12; +18 new: exact carry, non-exact transfers, T-07 reversals, averaged T-08/reversals) |
| `pytest app/tests/integration/phase4/test_phase4_worksheet_residual.py -o addopts='' -q` | **18 passed** (was 14; T-08 expectations updated to averaging; +2 target-above-current, +2 empty fallback) |
| `pytest app/tests/integration/costing app/tests/integration/phase4/test_phase4_worksheet_residual.py app/tests/integration/phase4/test_phase4_worksheet_count_policy.py -o addopts='' -q` | **104 passed** (60.34s; includes concurrent `test_fs05_cost_locking.py` 7 tests + count policy 18 + our 30 + 18 + other costing tests) |
| `pytest app/tests/unit -o addopts='' -q` (fresh disposable DB) | **1004 passed, 5 skipped** (148.35s; baseline 989 passed + 15 new unit tests; 5 pre-existing env-gated skips) |
| `pytest app/tests/invariants -o addopts='' -q` (fresh disposable DB) | **142 passed, 1 skipped** (19.41s; baseline 138 passed/1 skipped + 4 new invariant tests) |
| `pytest app/tests/contracts -o addopts='' -q` | **159 passed** (96.31s; unchanged) |
| `pytest app/tests/migrations -o addopts='' -q -n 4 --dist loadfile` | **103 passed** (158.55s; unchanged) |
| `pytest app/tests/integration -o addopts='' -q -n 4 --dist loadfile` (full) | **690 passed** (234.54s) = baseline 653 + our 22 (18 fs05 + 4 residual) + concurrent `fs05-locking` 7 (`test_fs05_cost_locking.py`) + concurrent `c10-underwater` 8 (`phase3/test_c10_underwater.py`, incl. C-06 follow-up) |
| `ruff check` on changed Python files | All checks passed |
| `mypy app/modules/costing/engine.py app/modules/costing/repository.py app/modules/inventory_ledger/costing.py` | Success — no issues in 3 source files |

The tests directly assert the C-10/DM-COST-02 layer projection (`sum(layer.qty_remaining) ==
item_cost.qty_on_hand`, `sum(layer.value_remaining) == item_cost.value_base`) for source/dest transfer
and averaged worksheet states, and INV-10 (`Σ entries == item_cost`) after transfers/reversals/worksheets.
The `tools/phase3_checks.py` gate runner and gate-tenant seeding were **not** run by this task (owned by
`c10-underwater`/lead); the independent reviewer/lead should re-run the gate tenant with the new
averaging semantics (the previously seeded FIFO/LIFO gate tenant used T-08 target 5, which now averages
rather than consuming layers — C-10 should still pass since layer sums == item_cost by construction).

---

## 5. Residual / notes

1. **Review 19 M1 is fixed** (Part A): non-exact multi-layer T-09 transfer header is 0 exactly; dest
   layer/item exact; partial multi-layer reversal restores 100 exactly; reversed T-09 restores source
   exactly and zeroes dest with header 0; non-exact averaged worksheet reversal restores 10 exactly.
   Only the pre-existing layer-consumption split remains: partially consuming a single layer whose
   `unit_cost` is non-terminating (or whose exact layer value came from Part A exact carry) computes
   `q12(take × unit_cost)` and leaves the remainder as `layer.value_remaining − take_value`. Example:
   layer 15 @ `4.666666666667` with exact value 70 → consume 3 units gives `14.000000000001` and
   remainder `55.999999999999` (sum preserved exactly at 70; 1e-12 split rounding). WS averaging, full
   layer consumption, outbound reversals (which are full-layer) and exact-average layers are unaffected.
   Not introduced by this task; fixing it would require per-layer exact value-ratio splitting (follow-up
   decision, not done).
2. **C-10 negative-position caveat (review 19 M2)** — owned by `c10-underwater` in this workstream
   (`tools/phase3_checks.py` now reports underwater layer-method metrics and `phase3/test_c10_underwater.py`
   covers clean/stranded underwater cases; not edited by this task; all 690 integration tests incl. those
   7 passed). A worksheet average on an underwater position with a non-negative target re-bases layers to
   `new_qty @ avg` and keeps layer sum == item_cost by construction (target 0 gives 0/0 layers + 0/0 item).
3. **Layered cost-object concurrency observation (review 19 §6.4) — RESOLVED by task-62 / review 20:**
   explicit item-level `cost-object:{tenant}:{item}` advisory lock acquired sorted before balance locks
   (`app/modules/costing/locks.py` + `LedgerService.post`); reviewer independently confirmed the live
   pre-fix `post()` was already serialized by `ledger_seq` (no reproducible lost update). See
   [fs05-concurrency-lock.md](fs05-concurrency-lock.md).
4. **NetSuite parity scope:** only the *Creating an Inventory Worksheet* LIFO/FIFO averaging statement is
   implemented (plus existing P4-5a worksheet guards). No broader NetSuite parity claim.
5. **Reversal restores value, not layer history:** reversing an averaged worksheet creates one new layer
   at the average and leaves the old exhausted layers + worksheet layer in place; reversing a T-07/T-20
   multi-layer outbound creates one new layer at the weighted-average cost (exact value; unit derived).
   `CostingEngine.value_reverse` / `CostingRepository.persist_reversal` remain unused (pre-existing).
6. **Fallback on empty/negative on-hand:** worksheet averaging with no cost basis (qty_on_hand ≤ 0,
   avg_cost ≤ 0, no last_purchase_price, no caller unit_cost) uses avg 0 and marks the layer/entry
   `estimated=true`; a positive target creates a zero-value layer and a zero-value IN entry. Documented
   and tested. `last_purchase_price`/`avg_cost`/caller `unit_cost` fallbacks are documented in §2.2.
7. **Out-of-scope files not edited:** `inventory_ledger/service.py` (owned by `fs05-locking`; reversal
   already carries exact `value_base` into `value_line`); `tools/phase3_checks.py` and phase3
   tests/gates (`c10-underwater`); lead-owned status/residual/release/design docs and
   `worksheet-count-audit.md`/`fs05-multilayer-fix.md` — recommended rebase wording in §7.
8. **Estimated source outbound in a paired transfer (pre-existing) — fixed in backlog tranche 1 (review 21):** the adapter now also caches the outbound `estimated` flag and marks the destination layer/IN entry (and AVERAGE/GROUP_AVERAGE/STANDARD entries) `estimated=true`; `inventory_transaction.cost_estimated` + line `cost_estimated` persist it; reversal inbound legs remain false, while an OUT leg consuming an estimated layer (e.g. reversing an estimated T-09) is still marked estimated by the layer rule.

---

## 6. Contract / head / count impact

* **Head/migrations:** unchanged — `0043_partition_defaults`, 43 revisions, no migration, no
  table/column/index/constraint change.
* **Contracts/API:** unchanged — no route/scope/DTO/schema/contract-fragment change; contracts suite 159.
* **Runtime files changed:** `app/modules/costing/engine.py`, `app/modules/costing/repository.py`,
  `app/modules/inventory_ledger/costing.py` only (plus tests and this doc).
* **Collected delta (verified):** unit +15 (989 → 1,004 passed, 5 skipped), invariants +4 (138 pass/1
  skip → 142 pass/1 skip), integration +22 (18 in `test_fs05_multilayer_outbound.py`, 4 in
  `test_phase4_worksheet_residual.py`; full integration 690 passed = 653 baseline + 22 ours + 7
  `fs05-locking` + 8 `c10-underwater`), contracts 159 unchanged, migrations 103 unchanged.

---

## 7. Recommended wording for lead-owned docs (not edited here)

### 7.1 `inventory-data-model/phase4/worksheet-count-audit.md`

Replace the LIFO/FIFO decision text in the top summary, §4/§5 rows, §6 finding 6, §7 item 5, §13.3,
§13.4 (docs paragraph), §13.7 residual/test lists and §13.9 with the following; keep historical
409/audit notes as history:

* **Top summary (was: "LIFO/FIFO worksheets stay on the normal layer-costing path (no NetSuite-style
  averaging; …)"):**
  > LIFO/FIFO worksheets average cost and lose layer history (NetSuite parity): T-08 `WORKSHEET` on a
  > FIFO/LIFO cost object averages current on-hand cost, exhausts all open layers and creates one new
  > layer at the average; T-07 adjustments and T-20/T-23 counts keep normal layer costing — see §13.3
  > and [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md). The pre-existing FS-05 multi-layer
  > cost-entry uniqueness defect was fixed 2026-12-28, and the review 19 M1 5e-12 non-exact
  > transfer/reversal drift was fixed in the same post-closure follow-up (migration-free — see §13.3,
  > [fs05-multilayer-fix.md](fs05-multilayer-fix.md), [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)).
* **§4 row "Worksheet inactive / 1,000 lines / LIFO-FIFO averaging":**
  > **Post-closure (2026-12-28):** LIFO/FIFO averaging is **implemented** (NetSuite parity; §13.3,
  > [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)): T-08 `WORKSHEET` on a FIFO/LIFO cost
  > object computes `avg = q12(value_base/qty_on_hand)` (fallbacks when on-hand ≤ 0: `avg_cost`,
  > `last_purchase_price`, caller `unit_cost`, 0 with `estimated=true`), values the absolute target at
  > `avg`, fully consumes and exhausts all open layers (history lost), creates one new layer at `avg`
  > when the target > 0, and posts one aggregate OUT (target < current) or IN (target > current) cost
  > entry with `layer_id=NULL`; T-07/T-20/T-23/transfers keep normal layer costing. The 2026-12-28
  > multi-layer outbound uniqueness fix remains in place.
* **§5 row 6 / §6 finding 6 / §7 item 5:** replace "LIFO/FIFO averaging decided not implemented" with
  "**IMPLEMENTED 2026-12-28** (§13.3, [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md))"; replace
  "any FS-05 decision to add worksheet averaging remains open" with "worksheet averaging implemented
  post-closure 2026-12-28; **residual:** review 19 M2 C-10 negative-position caveat (c10 workstream) and
  pre-existing partial single-layer split rounding on non-exact unit costs".
* **§13.3:** keep the audit + historical 409 notes; replace the **Decision** paragraph with:
  > **Decision (revised post-closure 2026-12-28):** implement NetSuite-style "LIFO/FIFO cost is averaged
  > and costing history is lost" for T-08 worksheets only, per Oracle NetSuite *Creating an Inventory
  > Worksheet*. T-08 on FIFO/LIFO averages current on-hand cost, consumes all open layers in full and
  > creates one new layer at the average, posting one aggregate cost entry; T-07/T-20/T-23/transfers and
  > AVERAGE/STANDARD/GROUP_AVERAGE are unchanged. Details/tests: [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md).
  Replace the **Evidence** paragraph with:
  > `test_fifo_lifo_worksheet_averages_cost_and_replaces_layers` (FIFO/LIFO, single 10@4 target 5 →
  > item 5/20/4; old layer EXHAUSTED + new 5@4=20; OUT −5/−20) and
  > `test_fifo_lifo_multi_layer_worksheet_averaged_outbound_posts_one_aggregate_entry` (FIFO/LIFO
  > 10@4+10@6 target 5 → item 5/25/avg5; old layers EXHAUSTED 0/0; new 5@5=25; OUT −15/−75 unit 5;
  > trail 10/40+10/60), plus target 0, target 25 positive rollover, empty-item fallback and non-exact
  > average tests in `test_phase4_worksheet_residual.py` (18 tests), and the averaged T-08 + reversal and
  > exact-carry tests in `app/tests/integration/costing/test_fs05_multilayer_outbound.py` (30 tests).
  Replace the **Replacement evidence** paragraph's T-08 numbers with the above averaged numbers and note
  `test_fifo_lifo_worksheet_averages_cost_and_replaces_layers` is the renamed single-layer test.
* **§13.4 docs paragraph / §13.7 test names / §13.9 table & residual notes:**
  * state "LIFO/FIFO worksheets average cost and lose layer history (NetSuite parity; T-07/T-20/T-23
    keep normal layer costing)" instead of "use normal layer costing (no averaging)".
  * rename `test_fifo_lifo_worksheet_posts_consume_layers_without_averaging` →
    `test_fifo_lifo_worksheet_averages_cost_and_replaces_layers`; add the 4 new residual tests.
  * in §13.9 update counts: `test_phase4_worksheet_residual.py` 18 passed; `test_fs05_multilayer_outbound.py`
    30 passed; combined targeted 104 passed; remove "5e-12 rounding drift" from residual notes (fixed);
    replace "NetSuite-style worksheet LIFO/FIFO averaging remains deliberately unimplemented" with
    "NetSuite-style worksheet LIFO/FIFO averaging implemented 2026-12-28 (see
    [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)); residual partial single-layer split rounding
    on non-exact unit costs remains".

### 7.2 `inventory-data-model/phase4/fs05-multilayer-fix.md`

* §2 (last sentence about `_transfer_units`): append "and, since the post-closure follow-up, also the
  exact consumed value so the destination layer value is exact even for non-exact weighted averages
  ([fs05-postclosure-fixes.md](fs05-postclosure-fixes.md))."
* §6 tests (old numbers/names): replace references to
  `test_fifo_lifo_worksheet_posts_consume_layers_without_averaging` and the layer-retaining T-08
  reversal tests with the averaged T-08 names and T-07 reversal names in
  [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md) §2.5; note `test_fs05_multilayer_outbound.py`
  is now 30 tests and `test_phase4_worksheet_residual.py` 18 tests.
* §9 item 1 (reversal representation): append "Fixed by post-closure Part A: exact reversed value is
  carried into the compensating layer (no 5e-12 drift; partial T-07 FIFO −15/−70 reversal restores
  20/100 exactly). Reversal still restores value via one new layer, not the original layer split."
* §9 item 2 (non-exact transfer rounding): mark **FIXED** (review 19 M1) by post-closure Part A: header
  `total_value_base == 0` exactly, dest layer/item value exact (70 / 80), T-09 reversal header 0 exact;
  cite `test_non_exact_multi_layer_transfer_carries_exact_consumed_value_and_zeroes_header` and
  `test_reversal_of_non_exact_transfer_restores_source_exactly_and_zeroes_destination`.
* §9 item 3/M2 (C-10 negative-position caveat): keep as open residual owned by `c10-underwater`.
* §9 item 4 (worksheet LIFO/FIFO averaging "deliberately unimplemented"): replace with "**Implemented
  2026-12-28** (post-closure): T-08 `WORKSHEET` on FIFO/LIFO cost objects averages cost and loses layer
  history per NetSuite *Creating an Inventory Worksheet*; see
  [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)."
* §10 (review 19 outcome): append "M1 fixed by post-closure follow-up (task-61); M2 remains with
  `c10-underwater`; layered cost-object concurrency handled by `fs05-locking`."

### 7.3 Lead status/residual/release/design docs

Recommended shared snippet for `PHASE4-STATUS.md`, `RESIDUAL-REGISTER.md`, `RELEASE-READINESS.md`,
`INVENTORY-DATA-MODEL.md`:
> **FS-05 post-closure (2026-12-28, task-61, migration-free, head `0043`):** review 19 M1 (5e-12
> non-exact multi-layer T-09 transfer / partial reversal drift) is **fixed** by carrying the exact
> outbound consumed value into the paired inbound leg and outbound reversals
> (`ValueMovement.exact_inbound_value`, `create_layer(exact_value=…)`, adapter `_transfer_units`
> carries `(unit_cost, exact_consumed_value)`); T-09 non-exact header is 0 exactly and partial reversal
> restores 100 exactly. **NetSuite-style worksheet LIFO/FIFO averaging is implemented** (replaces the
> P4-5a deliberate deviation) per Oracle NetSuite *Creating an Inventory Worksheet*: T-08 `WORKSHEET`
> on FIFO/LIFO averages current on-hand cost, exhausts all open layers (history lost), creates one new
> layer at the average, and posts one aggregate IN/OUT cost entry; T-07/T-20/T-23/transfers and
> AVERAGE/STANDARD/GROUP_AVERAGE are unchanged. Evidence/tests/recommended doc rebase:
> `inventory-data-model/phase4/fs05-postclosure-fixes.md`. **Remaining residual:** review 19 M2 C-10
> negative-position caveat (`c10-underwater`); layered cost-object concurrency (`fs05-locking`);
> pre-existing partial single-layer split rounding on non-exact unit costs.

For `design/ARCHITECTURE.md` transfer wording (review 19 M3): replace any `derived_from_layer_id` hint
for paired transfer legs with:
> Paired transfer legs: the destination layer is valued at the source's exact consumed value
> (`unit_cost = q12(value/qty)`; `derived_from_layer_id` remains NULL). Reversing an outbound line
> creates one compensating layer at the exact reversed value. Partially consuming a single layer with a
> non-exact unit cost splits by `q12(take × unit_cost)`.

For `design/DATA-MODEL.md` / `INVENTORY-DATA-MODEL.md` worksheet restrictions: replace "LIFO/FIFO
averaged (not implemented)" / "normal layer costing (no averaging)" with:
> LIFO/FIFO worksheets average cost and lose costing history (NetSuite parity): T-08 `WORKSHEET` on a
> FIFO/LIFO cost object exhausts all open layers, creates one new layer at the averaged cost, and posts
> one aggregate cost entry (IN when target > on-hand, OUT when target < on-hand); T-07 adjustments and
> T-20/T-23 counts keep normal layer costing.

---

## 8. Files changed by this task

* `app/modules/costing/engine.py` — `ValueMovement.exact_inbound_value` / `worksheet_average_layers`,
  `create_layer(exact_value=…)`, exact inbound carry in `_value_layered`/`_value_average`, standard note,
  new `_value_worksheet_average` (NetSuite averaging), dispatch gated to FIFO/LIFO + WORKSHEET.
* `app/modules/costing/repository.py` — consumption trail links to the single aggregate entry, including
  the positive IN worksheet rollover; normal outbound still requires exactly one negative entry.
* `app/modules/inventory_ledger/costing.py` — `_transfer_units` stores `(unit_cost, exact_consumed_value)`;
  paired inbound passes exact value; `REVERSAL` qty>0 with `value_delta` passes exact value;
  `worksheet_average_layers` set only for `WORKSHEET` on FIFO/LIFO.
* `app/tests/unit/costing/test_costing_engine_units.py` — +15 unit tests.
* `app/tests/invariants/test_costing_methods_golden.py`, `test_value_conservation.py` — +4 invariant
  tests.
* `app/tests/integration/costing/test_fs05_multilayer_outbound.py` — 12 → 30 tests (exact carry,
  non-exact transfers, T-07 reversals, averaged T-08/reversals).
* `app/tests/integration/phase4/test_phase4_worksheet_residual.py` — 14 → 18 tests (T-08 expectations
  updated to averaging; target-above-current + empty fallback).
* `inventory-data-model/phase4/fs05-postclosure-fixes.md` — this document.

Not edited (other owners): `app/modules/inventory_ledger/service.py`, `app/modules/costing/locks.py`,
`app/tests/integration/costing/test_fs05_cost_locking.py`, `tools/phase3_checks.py`, phase3 tests/gates,
`worksheet-count-audit.md`, `fs05-multilayer-fix.md`, `PHASE4-STATUS.md`, `RESIDUAL-REGISTER.md`,
`RELEASE-READINESS.md`, `design/*`.

---

## 11. Independent review 20 outcome (2026-12-28)

[Review 20](../verification/20-fs05-postclosure-fixes-review.md): **0 BLOCKER / 0 MAJOR / 0 MINOR (M1–M2 raised and closed) — ALL FOUR FOLLOW-UPS CLOSED**; both minors fixed (M1 docs rebased by lead; M2 pre-existing C-06 zero-commit negative-position false positive fixed by lead — over-commit now requires `qty_committed > 0` — and reviewer-verified; clean WARN negative FIFO/LIFO tenant now 22/22 gates). Release remains CONDITIONAL GO for the fresh-rebuild path; no NetSuite parity beyond the cited T-08 averaging.

- Independent probes confirmed: zero-drift T-09 FIFO/LIFO + AVERAGE transfer header 0 and exact dest values, T-09/partial T-07/T-20 reversal exact; averaged T-08 target 5/0/25/single-layer/empty/underwater/reversal, T-07/T-20/T-23/T-09 not averaged; C-10 underwater pass/fail matrix + non-vacuous stranded layers; locking item-hash waiting, ledger_seq-already-serialized claim, rollback release, value-only, first receipts, opposite-order no deadlock; C-06 fix on clean WARN negative tenant.
- Suites: contracts 159; unit 1009; migrations 103; full integration 690; invariants 142+1 skip; **2,104 collected = 2,103 pass + 1 skip, 0 failures**; ruff/mypy clean (295 files); runtime==contract 988/1,266; oracle 288/865/828/561/1260 + 92; baseline 86/57/43/300 + 35/35; validate 52/52. No migration/head/contract change. Test audit: additions only; T-08 expectations deliberately updated to averaged semantics; no weakening/new skips.
- Remaining residual notes after backlog tranche 1/review 21: partial single-layer split rounding and paired-transfer estimated-flag propagation are **fixed (task-68)**; remaining are reversal restores value not layer history (compensating entry; reversal of an estimated transfer keeps `estimated=true` on the OUT leg consuming the estimated destination layer), item-level lock coarseness/direct-repo/import-savepoint/config/READ COMMITTED assumptions, first-receipt fiscal-period insert serialization nuance.
