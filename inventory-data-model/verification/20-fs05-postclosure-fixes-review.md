# 20 — FS-05 post-closure follow-up review: zero-drift carry, worksheet LIFO/FIFO averaging, C-10 underwater exception, layered cost-object serialization

**Reviewer:** `p3-reviewer` (independent of `fs05-costing-2`, `fs05-locking`, `c10-underwater`; author of reviews 11–19)
**Date:** 2026-12-28 (America/New_York; runs 13:09–13:26 ET; addendum §10 13:27–13:48 ET)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0–4 tree
**Head:** **`0043_partition_defaults`** (43 revisions; **unchanged** — no migration)
**Scope:** independent verification of the four user-directed follow-ups from review 19 — (1) zero-drift exact value carry (M1), (2) NetSuite-style worksheet LIFO/FIFO averaging (replaces the deliberate P4-5a deviation), (3) C-10 underwater exception (M2), (4) explicit layered cost-object serialization (§6.4 observation) — plus regression/test-weakening, contracts/counts, suites, and docs consistency.
**Handoffs:** [`../phase4/fs05-postclosure-fixes.md`](../phase4/fs05-postclosure-fixes.md), [`../phase4/fs05-concurrency-lock.md`](../phase4/fs05-concurrency-lock.md), [`../phase4/fs05-multilayer-fix.md`](../phase4/fs05-multilayer-fix.md), [`../phase3/gates.md`](../phase3/gates.md) C-10.
**Write scope:** this file only. No code/migration/contract/design edits by the reviewer; no commit/push; no production DB; `inv-s0-gate` untouched; lead's `inv-fs05-lead2-pg` untouched.
**Environment:** own disposable container `inv-fs05c-rev-pg-2026` (`postgres:17-alpine` / PostgreSQL 17.12, `127.0.0.1:55507`), removed after runs. DBs: `inventory_test` (suites), `inv_fs05c_probe` (own pytest probes), `inv_fs05c_gate` (C-10/gate tenants), `inv_fs05c_lock` (own locking probe) — all fresh `alembic upgrade head` → `0043_partition_defaults`. Scratch in `/tmp` only.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | No blocker. |
| MAJOR | **0** | No major defect; all four follow-ups are delivered and independently verified. |
| MINOR | **0** (after §10 addendum; **2** originally) | M1 (lead docs mid-rebase, doc-only) and M2 (C-06 negative-position caveat) were both fixed by the lead follow-up and independently re-verified in §10. |

**All four follow-ups: CLOSED.**

**Addendum (§10, 2026-12-28):** M2 (C-06 negative-position false positive) **CLOSED** — clean WARN negative FIFO/LIFO tenants now pass **22/22** gates; genuine no-backorder over-commit still fails; backordered over-commit allowed; positive fixture unchanged. M1 (doc rebase) **CLOSED** (including the lead's final count/test-description doc pass at 13:40–13:42 ET). Final verdict: **0 BLOCKER / 0 MAJOR / 0 MINOR**; all four review-19 follow-ups remain **CLOSED**; release impact unchanged (§8).

| Follow-up (review 19) | Status | Own evidence |
|---|---|---|
| **1. Zero-drift exact value carry (M1)** — T-09 transfer/partial reversal 5e-12 drift | **CLOSED** | T-09 FIFO 10@4+10@6 transfer 15: source −15/−70, dest +15/+70, **header `total_value_base == 0` exactly**, dest layer/item 15/70 exact, unit 4.666666666667; LIFO 80 exact (5.333333333333); AVERAGE non-exact transfer header 0 exact; non-exact T-09 reversal header 0, source 20/100 exact, dest 0/0; partial T-07/T-20 reversal restores item **20/100 exactly** (not 100.000000000005); full reversal exact; receipts unchanged; STANDARD ignores the hint (PPV preserved). |
| **2. NetSuite worksheet LIFO/FIFO averaging** | **IMPLEMENTED & verified** | T-08 FIFO/LIFO 10@4+10@6: target 5 → item 5/25/avg 5, old layers EXHAUSTED 0/0, one new 5@5=25, one OUT −15/−75 unit 5 `layer_id NULL`, consumption 10/40+10/60 linked; target 0 → 0/0 no new layer, OUT −20/−100; target 25 → 25/125/avg 5, IN +5/+25, consumption linked to the IN entry; single-layer 10@4 → 5/20/4; non-exact 2@3+1@4 both directions; empty/underwater fallbacks; reversal of averaged worksheet; T-07/T-20/T-23/T-09 still layer-consuming (not averaged); C-10/C-11/22 gates pass on averaged tenants. |
| **3. C-10 underwater exception (M2)** | **CLOSED** | Clean WARN negative FIFO/LIFO tenants → C-10 PASS (`underwater_layer_method_item_costs=1`, `underwater_layer_mismatches=0`); stranded qty/value, qty-only, value-only, positive mismatch, zero-qty lingering layer and non-layer open layer all FAIL with honest metrics/samples; negative layer rejected by DB (INV-15); positive fixture unchanged; committed C-10 tests (7) + unit tools pass. |
| **4. Layered cost-object serialization (§6.4)** | **ADDRESSED** | Explicit sorted item-level advisory lock `cost-object:{tenant}:{item}` acquired in `LedgerService.post()` before balance rows and valuation; enabled: waiter blocks on item hash (not `ledger_seq`); **disabled (own monkeypatch): waiter blocks on `ledger_seq` hash, not item** — confirms the agent's honest claim that the live pre-fix path was already serialized by the transaction-scoped `ledger_seq` lock; no reproducible lost update through `post()`; rollback release, opposite-order multi-item (no deadlock), concurrent first receipts, value-only T-24 serialization verified. |

**Release impact:** review 19's accepted residuals M1/M2/§6.4 are resolved; the worksheet LIFO/FIFO non-parity deviation is removed. **Release remains CONDITIONAL GO for the fresh-rebuild path** (0040 Phase 3 record + Phase 4 closure); remaining release conditions are in §8. No broader NetSuite parity claim is added (only the cited T-08 averaging statement + existing P4-5a guards).

### MINOR findings

| ID | Finding | Evidence | Fix |
|---|---|---|---|
| **M1** | Lead-owned status/residual/release/plan docs and two current-tense passages in the worksheet audit are **still mid-rebase** at review end (13:24 ET); design/ARCHITECTURE/DATA-MODEL/INVENTORY-DATA-MODEL/gates/fix-docs were updated at 13:07–13:10. | See §7 M1 for exact lines: `PHASE4-STATUS.md`:36, :41, :121–122, :185–189 (no post-closure/review 20 section); `RESIDUAL-REGISTER.md`:36, :193–194, :208, :211, :276, :292–293; `RELEASE-READINESS.md`:469 and `STATUS.md`:4 (headline/closure note still review 18/19 only); `worksheet-count-audit.md`:400–406, :420–426, :659–665; `design/DATA-MODEL.md`:410 (DM-COST-02 without underwater exception). | Lead doc rebase: mark all four follow-ups closed with review 20, add the new tests/counts, remove superseded "not implemented/open" text; qualify DM-COST-02 for underwater positions. Doc-only. |
| **M2** | Full **22-gate** run on a clean WARN negative FIFO/LIFO tenant is **21/22**: C-10 now PASSES, but **C-06** flags the negative position as over-committed without backorder. Pre-existing C-06 semantics, not caused by the C-10 change. | Own run on clean WARN negative FIFO tenant `phase3_checks --tenant …` → `gate_failures ["C-06"]`, `policy_over_commitment: {over_committed_positions:1, over_committed_without_backorder:1}`; C-10 PASS; positive and averaged tenants 22/22. `tools/phase3_checks.py` C-06 `policy_over_commitment`; C-10 handoff only claims C-10. | Document that C-10 is fixed while C-06 still treats negative on-hand as over-commitment; if negative WARN tenants are expected to pass all 22 gates, add a C-06 negative-position/backorder exception in a separate gate decision. Not a blocker for the C-10 follow-up. |

---

## 1. Method and independent environment

1. Fresh head-0043 disposable Postgres 17.12; 43 revisions; no migration applied.
2. **Own DB probes** (`/tmp/p20_fs05_probe_test.py`, **5 passed**, independent of author tests; `PostingPort` + SQL only): T-09 FIFO/LIFO/AVERAGE zero-drift; T-09 reversal and T-07/T-20 partial/full reversals; worksheet averaging targets 5/0/25 and single-layer 5/7; non-exact averaging both directions; empty fallback; underwater averaging; reversal of exact/non-exact averaged worksheets; T-07/T-20/T-23/T-09 not averaged; receipt unchanged.
3. **Pure engine probe** (no DB): `exact_inbound_value` validation, `create_layer(exact_value)` negative rejection, STANDARD ignoring exact hint with PPV preserved, AVERAGE exact carry, worksheet fallback bases (avg_cost / last_purchase estimated / caller unit / zero), negative target rejection, non-worksheet ADJUST retaining layers.
4. **C-10/gate tenants** on `inv_fs05c_gate`: clean WARN negative FIFO (`N1`) and LIFO (`N2`); positive clean (`P1`); averaged-worksheet tenants (`G1` FIFO, `G2` LIFO: receipts → T-08 averaged → T-26 +10 → T-09 transfer → T-08 reversal → T-07); stranded/mismatch fixtures `SQTY` (1/1 OPEN), `SQTYONLY` (1/0), `SVALONLY` (0/1), `SPOS` (positive value −1), `SZERO` (qty 0 lingering layer), `SNON` (AVERAGE with inserted OPEN layer); DB negative-layer update check.
5. **Locking probe** (`/tmp/p20_lock_probe.py`, own two-session/observer script on `inv_fs05c_lock`): key helper; item-lock-enabled vs disabled scenario; rollback; opposite-order multi-item; concurrent first receipts (with warmed fiscal period); value-only T-24.
6. Suites on `inventory_test`: contracts, unit (`-n 4 --dist loadfile`), invariants, migrations (`-n 4`), full integration (`-n 4`).
7. Static/counts: oracle, baseline `--strict`, validate, chain/parallel/features, export/generate/lint/diff, api residuals, FK appendix, build_model, ruff, mypy.

---

## 2. Zero-drift exact value carry (review 19 M1) — CLOSED

**Code review:** `ValueMovement.exact_inbound_value` (`app/modules/costing/engine.py:462`, validated `:475-483`: inbound only, non-negative, q12); `create_layer(..., exact_value=…)` (`:588-612`, negative rejected); `_value_average` inbound exact (`:901-907`); `_value_standard` deliberately ignores it (`:978` comment, PPV untouched); `_value_layered` inbound exact (`:1191-1202`: `value=exact`, `unit=q12(value/qty)`, layer created with exact value, IN entry exact, exact state/GL); adapter `_transfer_units` now `tuple[Decimal, Decimal]` = (unit_cost, exact_consumed_value) (`app/modules/inventory_ledger/costing.py:90, :235-237, :274-277`); `raw_type=="REVERSAL"` with `qty>0` and `value_delta` passes `exact_inbound_value=abs(value_delta)`, `unit_cost=q12(value/qty)` (`:238-243`); normal receipts never set it.

**Own probe results:**
- **T-09 FIFO** 10@4+10@6, transfer 15: source OUT −15/−70 unit 4.666666666667; dest IN +15/**+70 exact** unit 4.666666666667, dest `item_cost` **15/70/avg 4.666666666667**, dest layer 15/**70** exact; **header `total_value_base == 0`**; consumption 2 rows linked to source OUT; Σ entries dest == item_cost.
- **T-09 LIFO**: source −15/−80, dest +15/+80 exact, header 0, unit 5.333333333333, dest layer 15/80 exact.
- **AVERAGE non-exact** 2@3+1@4 (3/10, avg 3.333333333333), transfer 2: source OUT −2/−6.666666666666, dest IN +2/+6.666666666666, header **0** exactly; source item 1/3.333333333334, dest item 2/6.666666666666/3.333333333333; no layers; Σ entries == each item_cost.
- **T-09 reversal (both legs)**: header **0** exact; source restored to **20/100** exactly (FIFO layers EXHAUSTED 10@4 + OPEN 5@6=30 + new OPEN 15@70; LIFO OPEN 5@4=20 + EXHAUSTED 10@6 + new OPEN 15@80); dest **0/0** with layer EXHAUSTED; reversal dest consumption linked to reversal OUT; Σ entries == item_cost for both.
- **T-07 partial reversal**: FIFO +15/+70, LIFO +15/+80; item **20/100 exactly** (not 100.000000000005); 3 layers, layer sum 100; Σ entries 100; original 2 consumption rows unchanged. **T-20 partial reversal** (FIFO −15/−70): +15/+70, item 20/100. **T-07 full reversal** −20/−100 → +20/+100, item 20/100/avg 5, layers 2×EXHAUSTED + OPEN 20@100.
- **Receipts unchanged:** T-01 qty 10, unit_cost 4, `value_base` 50 → line/entry/item/layer all **40** (arbitrary value_base not honoured).
- **Pure engine:** `exact_inbound_value` rejected for qty ≤ 0 and negative; `create_layer(exact_value=-1)` rejected; STANDARD qty 10 standard 5 actual 6 with exact hint 71 → IN +50 unit 5 + VARIANCE +10, item value 50 (PPV preserved); AVERAGE exact 70 on qty 15 → unit 4.666666666667, value 70, state 20/100.

**Residuals (documented, non-blocking):** partial consumption of a *single* layer with a non-exact unit cost still splits as `q12(take × unit_cost)` (1e-12; e.g. 15@4.666666666667 exact 70, take 3 → 14.000000000001, remainder 55.999999999999; sum preserved at 70) — pre-existing, documented in fs05-postclosure-fixes §5.1; reversal restores value via one new layer, not the original layer split; estimated outbound source in a paired transfer does not propagate `estimated=true` (pre-existing).

---

## 3. NetSuite-style worksheet LIFO/FIFO averaging — IMPLEMENTED & verified

**Authority re-checked:** Oracle NetSuite Help *Creating an Inventory Worksheet* (`section_161981128590.html`): "When you use the Adjust Inventory Worksheet with LIFO or FIFO costing, the cost of any item you adjust is averaged. NetSuite ignores LIFO or FIFO, and your costing history is lost." — exact quote present; engine docstring `:1027-1031` cites it and labels scope T-08 FIFO/LIFO only.

**Code review:** adapter sets `worksheet_average_layers` only for `raw_type == "WORKSHEET"` and `ctx.costing_method in {"FIFO","LIFO"}` (`inventory_ledger/costing.py:261-263`). `CostingEngine._value_worksheet_average` (`engine.py:1023-1160`): avg = q12(value/qty) when qty>0; fallbacks avg_cost → last_purchase_price (estimated) → caller unit_cost → 0 (estimated); `new_value = q12(new_qty × avg)`; every layer with remaining qty gets a full CONSUME action and is persisted EXHAUSTED 0/0; one new layer at `avg` (exact value) when target > 0; exactly one aggregate cost entry — OUT for delta<0, IN for delta>0 — `layer_id NULL`, unit = q12(|delta_value|/|delta_qty|); `new_state` avg = avg; dispatch only when `worksheet_average_layers` and method FIFO/LIFO (`:1176-1177`). Repository consumption link (`repository.py:993-1013`) accepts one negative OUT entry as before, or the single positive IN entry for the averaging rollover; normal outbound still requires exactly one negative entry.

**Own probe matrix (FIFO and LIFO identical where expected):**

| Case | Result |
|---|---|
| 10@4+10@6, target 5 (Δ−15) | item **5/25/avg 5**; layers 10@4→EXHAUSTED 0/0, 10@6→EXHAUSTED 0/0, new seq3 **5@5=25 OPEN**; T-08 header/line **−75**; one OUT **−15/−75 unit 5 `layer_id NULL` `estimated=false`**; consumption 2 rows 10/40 + 10/60 seq 1 both linked to OUT; Σ entries 25 |
| target 0 (Δ−20) | item **0/0**; 2 layers both EXHAUSTED, **no new layer** (len 2); one OUT **−20/−100 unit 5**; consumption 2 rows 10/40+10/60 linked; Σ entries 0 |
| target 25 (Δ+5) | item **25/125/avg 5**; old 2 EXHAUSTED + new seq3 **25@5=125**; line/header **+25**; one **IN +5/+25 unit 5 `layer_id NULL`**; consumption 2 rows 10/40+10/60 linked to the **positive IN** entry; Σ entries 125 |
| single layer 10@4, target 5 / 7 | item 5/20/4 and 7/28/4; old seq1 EXHAUSTED 0/0 + new seq2 5@4=20 / 7@4=28; OUT −5/−20 or −3/−12 unit 4 `layer_id NULL`; 1 consumption row 10/40 linked |
| non-exact 2@3+1@4 (3/10, avg 3.333333333333), target 2 | item **2/6.666666666666/avg 3.333333333333**; old 2 EXHAUSTED + new seq3 2@3.333333333333=6.666666666666; OUT **−1/−3.333333333334 unit 3.333333333334**; consumption 2/6 + 1/4 both linked; Σ entries 6+4−3.333333333334 = 6.666666666666 |
| same, target 5 (Δ+2) | item **5/16.666666666665/avg 3.333333333333**; old 2 EXHAUSTED + new seq3 5@3.333333333333=16.666666666665; IN **+2/+6.666666666665 unit 3.333333333333**; consumption 2/6+1/4 linked to IN; Σ entries 16.666666666665 |
| empty FIFO/LIFO item, target 5 | item **5/0/avg 0**; layer seq1 5@0 `estimated=true`; IN **+5/0 unit 0 `estimated=true` `layer_id NULL`**; no consumption; Σ entries 0 |
| underwater FIFO (WARN, 5@4+5@10, −12 → item −2/−20 avg 7, layers 0/0), worksheet target 5 (Δ+7) | header **+55**; item **5/35/avg 7**; old 2 EXHAUSTED + new seq3 5@7=35; one **IN +7/+55 unit 7.857142857143 `layer_id NULL`**; Σ entries 35 = item; layer projection holds |
| reversal of averaged worksheet (5/25) | T-08 reversal **+15/+75**; new compensating layer seq4 15@5=75; old 2 EXHAUSTED + worksheet layer 5@25 + new 15@75 = **20/100**; item **20/100/avg 5**; Σ entries 100; original 2 consumption rows unchanged; history not restored |
| reversal of non-exact averaged (item 2/6.666666666666) | reversal **+1/+3.333333333334**; layers 2 EXHAUSTED + 2@6.666666666666 + 1@3.333333333334; item **3/10 exactly**; layer sum 10; Σ entries 10 |

**Not averaged (normal layer costing retained):** T-07 FIFO/LIFO 10@4+10@6 −15 → item 5/30 or 5/20 with old EXHAUSTED + remaining OPEN layer (2 layers, no new layer), OUT −15/−70 or −15/−80; T-20 LIFO → 5/20 with layers retained; T-23 consigned FIFO (T-21 receipts + T-23 −15) → 5/30, layers EXHAUSTED + OPEN 5@6=30; T-09 FIFO transfer 15 → source layers retained (10@4 EXHAUSTED + 5@6=30), dest 15/70. AVERAGE/STANDARD/GROUP_AVERAGE and value documents unchanged (pure probe + full suites).

**C-10/C-11/22 gates on averaged tenants:** `G1` FIFO and `G2` LIFO (receipts → T-08 averaged → T-26 +10 → T-09 transfer 2 → T-08 reversal → T-07 −1): **22/22 gates PASS**, **C-10 PASS** (`item_costs_checked=2`, `layer_sum_mismatches=0`, `nonlayer_open_layers=0`, `item_cost_vs_cost_ledger_entries` 0/0), **C-11 PASS**; SQL: source 17/89 (FIFO) / 17/91 (LIFO), dest 2/14, 4 layers each, layers == item_cost == Σ entries (7 entries).

**Doc test changes (intentional, not weakening):** old layer-retaining T-08 expectations were replaced by averaged expectations (see §6); single-layer test renamed to `test_fifo_lifo_worksheet_averages_cost_and_replaces_layers`; T-08 reversal cases moved to layer-retaining T-07/T-20; avg tests retained.

---

## 4. C-10 underwater exception (review 19 M2) — CLOSED

**Code review:** `tools/phase3_checks.py:3809-3865` — for layer methods (`FIFO/LIFO/SPECIFIC/LOT`): `qty_on_hand >= 0` requires layer sums == item_cost qty/value; `qty_on_hand < 0` requires layer sums **0 qty / 0 value** (estimated negative item_cost not equated to layers); non-layer objects still require zero OPEN layers. Metrics: `underwater_layer_method_item_costs`, `underwater_layer_mismatches`, `layer_sum_mismatches` (all layer-method violations, positive/zero and underwater), `nonlayer_open_layers`, `item_costs_checked`; note/sample explain the rule (`gates.md` addendum `:17-22` and row `:118`; `gates.md:163`).

**Own C-10 runs (`--checks C-10 --tenant`):**

| Tenant fixture | C-10 | Metrics (item_costs_checked; layer_sum_mismatches; underwater item costs; underwater mismatches; nonlayer open) | Sample |
|---|---|---|---|
| `N1` clean WARN negative FIFO (−2/−20, layers 0/0) | **PASS** | 1; 0; **1**; 0; 0 | — |
| `N2` clean WARN negative LIFO | **PASS** | 1; 0; **1**; 0; 0 | — |
| `P1` positive clean FIFO | **PASS** | 1; 0; 0; 0; 0 | — |
| `SQTY` negative + lingering layer 1 qty/1 value OPEN | **FAIL** (1) | 1; 1; 1; **1**; 0 | `{qty_on_hand:-2, value_base:-20, layer_qty:1, layer_value:1, open_layers:1}` |
| `SQTYONLY` lingering layer 1 qty/0 value | **FAIL** (1) | 1; 1; 1; **1**; 0 | layer_qty 1, layer_value 0 |
| `SVALONLY` lingering layer 0 qty/1 value EXHAUSTED | **FAIL** (1) | 1; 1; 1; **1**; 0 | layer_qty 0, layer_value 1 |
| `SPOS` positive 20/100, layer value 99 | **FAIL** (1) | 1; 1; 0; 0; 0 | positive mismatch |
| `SZERO` qty 0, lingering layer 1/4 | **FAIL** (1) | 1; 1; 0; 0; 0 | qty_on_hand 0 vs layer 1 |
| `SNON` AVERAGE 10/40 with inserted OPEN layer | **FAIL** (1) | 1; 0; 0; 0; **1** | non-layer open layer |
| negative layer quantity (`UPDATE qty_remaining=-1`) | **rejected by DB** | `cost_layer remaining values cannot be negative (INV-15)` trigger | — |

**Gates:** positive clean `P1` and averaged tenants `G1`/`G2` → **22/22 PASS**. Clean WARN negative `N1` full run → **21/22** with only **C-06** failing (`policy_over_commitment`: `over_committed_positions=1`, `over_committed_without_backorder=1`) — pre-existing C-06 semantics treating negative on-hand as over-committed; C-10 is PASS (M2). **(Superseded by §10: after the lead's C-06 fix, N1/N2 full runs are 22/22 PASS, C-06 metrics zeros, C-10 PASS.)**

**Committed tests:** `app/tests/integration/phase3/test_c10_underwater.py` (7 collected: clean FIFO/LIFO PASS with `item_costs_checked=2`, `underwater=2`, `mismatches=0`; stranded param qty/value FAIL with exact sample/metrics and clean→bad→clean; negative layer DB check; positive fixture `item_costs_checked=4` metrics 0, value-mismatch FAIL, non-layer open-layer FAIL); `test_phase3_checks.py` unit tools 10 passed. All passed in the full suites.

---

## 5. Layered cost-object serialization (review 19 §6.4 observation) — ADDRESSED

**Code review:** new `app/modules/costing/locks.py` — `COST_OBJECT_LOCK_NAMESPACE="cost-object"`, key `cost-object:{tenant_uuid}:{item_uuid}`, UUID-normalised/de-duplicated/sorted keys, `pg_advisory_xact_lock(hashtextextended(:key, 0))`; `LedgerService.post()` acquires the sorted item locks (`inventory_ledger/service.py:752-766`) after fiscal resolution and before the balance-row `FOR UPDATE` loop and before `_next_sequence()` (`:783`), whenever `self.costing is not None`; all movements (physical and value-only) contribute their item; `post_import` per-row savepoints documented. Engine docstring (`costing/engine.py:4-6`) now reads "explicit item-level cost-object advisory lock `cost-object:{tenant}:{item}`, acquired in sorted order before balance locks; a safe superset of derived cost objects" — consistent with the code.

**Own lock probe (`inv_fs05c_lock`, separate sessions + `pg_locks`/`pg_stat_activity` observer; PASS):**
- Key helper: 2 distinct keys from 3 item ids incl. an upper-case UUID spelling, sorted, deduped, namespace distinct from `ledger_seq:`/`idem:`/`cost-version-activate:`.
- **Item lock enabled** (FIFO, receipts 10@4 status A + 10@6 status B; A posts −3 via A, B posts −4 via B, same cost object / different balance rows): A holds **item + ledger_seq**; B's ungranted advisory wait hash = `hashtextextended('cost-object:{tenant}:{item}')`, **not** `ledger_seq`; after A commits, B completes; final item **13/72**, layers 3@12 + 10@60 OPEN, consumption seq **1 (3/12) and 2 (4/16)** on layer 1, 4 transactions; Σ consumption 7/28.
- **Item lock disabled** (own monkeypatch of `acquire_cost_object_item_locks` to no-op; fresh tenant/receipts): A holds only `ledger_seq`; B waits on **`ledger_seq` hash, not the item hash**; final state identical **13/72**, layers and consumption seq 1/2 correct. → Independently confirms the agent's honest claim: the live `post()` path already serialized valuation tenant-wide through the transaction-scoped `ledger_seq` lock under default `READ COMMITTED`; no pre-fix lost update/duplicate `consumption_seq` is reproducible through `post()`. Review 19's observation was a missing explicit cost-object lock and inaccurate docstring, not an observed corruption; the new lock makes serialization explicit, earlier (before balance rows) and independent of `ledger_seq` placement.
- **Rollback release:** A posts −2 then rolls back while B waits on the item hash; B completes; final only B: item **17/88**, layers 7@28+10@60, one consumption row (3/12, seq 1), 3 transactions, balances [7, 10].
- **Opposite-order multi-item:** two FIFO items each 10@4; sessions post T-07 `[A−1,B−1]` vs `[B−1,A−1]` concurrently (each commits): both POSTED; each item 8/32, layer 8@32, consumption seq **[1,2]**; no deadlock/timeout.
- **Concurrent first receipts:** after warming the tenant's fiscal period (see nuance), two first receipts 10@4 / 10@6 for the same new FIFO item → one `item_cost` **20/100**, layers seq 1 (10@4) and 2 (10@6); B waited on the **item hash**, not `ledger_seq`.
- **Value-only:** A physical −3; B T-24 +10 blocks on the **item hash**, not `ledger_seq`; after A commits, B posts; final item **7/38 avg 5.428571428571**, single layer 7@38 unit 5.428571428571 (serialised physical-then-value order; the other order would give 7@35). 
- **Fiscal-period nuance (own observation):** for a brand-new tenant with no `platform.fiscal_period` row, two concurrent first postings block on `platform.fiscal_period` unique-insert (`wait_event=transactionid`) **before** reaching item locks; the author's first-receipts test warms the period (as did my probe). No lost update; item lock covers `get_or_create_item_cost` once the period exists.

**Live-writer audit:** grep confirms `persist_value_result`/`get_or_create_item_cost` are called only from `inventory_ledger/costing.py` (`value_line`, `record_value_document`), which are reached only through `LedgerService.post()`; `persist_reversal` has no live caller; `CostingService` T-24/revaluation posts go through `PostingPort`/`post()`. Documented limitations remain accurate: item-level lock is coarser than per-cost-object (safe superset; tenant-wide `ledger_seq` already serialises today), future direct repository/contract callers must take the lock, `post_import` savepoints hold advisory locks until outer commit/rollback (opposite-order imports can deadlock like balance locks), configuration changes are not serialised, correctness assumes `READ COMMITTED`.

**Tests:** `test_fs05_cost_locking_units.py` 4 passed (keys, normalisation, sorted acquisition order via fake session, generator/empty set); `test_fs05_cost_locking.py` 7 passed (FIFO/LIFO cross-status serialisation with item-vs-ledger hash assertions, rollback, value-only, first receipts, opposite-order multi-item, single-session unchanged).

---

## 6. Tests, counts, suites and static gates

**Test audit (no weakening):**
- Tracked test diffs are **additions only**: `app/tests/unit/costing/test_costing_engine_units.py` +694 lines (19→34 tests: exact carry/validation, worksheet average below/0/above, non-exact both directions, fallback bases, standard-ignores-hint, layers retained on non-worksheet), `app/tests/invariants/test_costing_methods_golden.py` +77 (2 new), `app/tests/invariants/test_value_conservation.py` +149 (2 new), `app/tests/unit/tools/test_phase3_checks.py` (c10 unit); **0 removed lines** in tracked tests.
- Intentionally replaced T-08 expectations: `test_phase4_worksheet_residual.py` 14→18 tests — old layer-retaining single/multi-layer tests renamed/updated (`..._averages_cost_and_replaces_layers`, `..._averaged_outbound_posts_one_aggregate_entry`, full-exhaustion, partial) to averaged outcomes; +2 target-above-current (FIFO/LIFO) and +2 empty zero-cost fallback; drift/group-average/count tests retained. `test_fs05_multilayer_outbound.py` 12→30 — T-08 reversal tests moved to layer-retaining T-07/T-20 and now assert **exact** restoration (100, not 100.000000000005); new exact-carry/non-exact transfer/reversal-of-transfer and averaged T-08 (target 5/0/25, non-exact, reversals) tests; old `70.000000000005`/`100.000000000005` expectations occur only as comments or explicit "not …" assertions and the `create_layer` drift demo. **No test file deleted, no new skip/xfail**, assertions concrete (entry values/units/layers/seq/links/Σ entries).
- New files: `test_fs05_cost_locking_units.py` (4), `test_fs05_cost_locking.py` (7), `test_c10_underwater.py` (7).
- **Collected: 2,043 → 2,103 (+60)** = unit 989→**1,009** (+15 task-61, +4 locking, +1 c10 unit), integration 653→**689** (+22 task-61, +7 locking, +7 C-10), invariants 139→**143** (+4); contracts 159 and migrations 103 unchanged. **Addendum (§10):** +1 C-06 test → C-10 file **8**, phase3 **31**, full integration **690**, five-suite total **2,104** collected (2,103 pass + 1 pre-existing skip); 2,103/689 above are the pre-fix review-20 snapshot.

| Check | Result (own run) |
|---|---|
| Head/migration/contracts/API | `0043_partition_defaults`, 43 revisions, **no migration/table/constraint/route/DTO/contract/runtime change** (changed files: engine/locks/repository/costing/service, tests, `tools/phase3_checks.py`, docs/model regen; 0 files under `app/migrations`, `contracts`, `deployment/runtime.openapi.json`, `.github` since review 19) |
| Contracts | runtime == aggregate **988 paths / 1,266 ops**; `x-skeleton 0`; **276 deprecated**; **1,247 scoped**; `generate --check` `written: []`; lint PASS; diff `ok:true` (declared 0, mounted_not_declared []); aliases 276=271+5; idempotency 760 writes `{278 required, 198 optional, 284 absent}`, mismatches 0, dups 0 |
| Oracle / baseline | **288 tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes / 72 fixed + 14 anchored + 6 defaults = 92 partitions**; baseline `--strict` exit 0: 86/86, 57/57, 43/43, 300/300, 35/35 probes |
| Model / chain | `build_model` clean (`cross_entity_fk_edges 151`); `validate_model` **52/52**, coverage 86/86; FK appendix current 151/135; chain 43 OK; parallel 43 OK; feature-sets 16/16 |
| Ruff / mypy | `ruff check app` All checks passed; `mypy app` Success, **295** source files (new `locks.py`) |
| Contracts suite | **159 passed** |
| Unit | **1,009 passed** (0 skipped with `PHASE3_CHECKS_TEST_DSN`/`INVENTORY_BASELINE_TEST_DSN` set; handoff 1004/5 is the env-gated count) |
| Invariants | **142 passed, 1 skipped** (pre-existing runtime-role skip; 143 collected) |
| Migrations | **103 passed** (`-n 4 --dist loadfile`) |
| Full integration | **689 passed, 0 failed, 0 skipped** (`-n 4 --dist loadfile`, `DATABASE_URL` set; includes all 16 new task-61 tests, 7 locking, 7 C-10, and baseline 653+ others); addendum §10: **690 passed** after +1 C-06 test |
| Own probes | 5 DB tests + pure engine probe + lock probe (6 scenarios) + C-10 9 tenants + averaged gate tenants G1/G2 (22/22 each) — all as expected; negative tenant full run 21/22 (C-06, M2; 22/22 after §10 fix) |

**Totals:** **2,103 collected; 2,102 passed, 1 pre-existing skip, 0 failed** across suites in my environment. The documented `CONFIGURATION_BUSY` platform-config xdist flake did not occur in this run. Addendum §10: **2,104 collected; 2,103 passed, 1 pre-existing skip, 0 failed** (five-suite convention; full-repo collection incl. concurrency/security/seed/app-migrations = 2,182).

---

## 7. Findings detail

### M1 — lead-owned docs still mid-rebase at review end (doc-only) — CLOSED in §10 addendum
**Resolved (§10):** the lead completed the rebase at 13:27–13:30 ET and the two editorial nits (counts, C-06 test-table/docstring wording) at 13:40–13:42 ET; all M1-listed passages and both nits are updated. The bullets below are the review-time record.
Updated during review (13:07–13:10): `phase4/fs05-postclosure-fixes.md`, `phase4/fs05-concurrency-lock.md`, `phase4/fs05-multilayer-fix.md` (top post-closure note), `phase4/worksheet-count-audit.md` (top summary, §4 row, §13.3 decision/evidence, §13.9 counts), `phase3/gates.md` (C-10 addendum/row), `design/ARCHITECTURE.md` (T-08 averaging `:196`, lock rank `:306`, `COSTING_ERROR` `:379`, value flow `:398`, transfer exact carry `:425`), `design/DATA-MODEL.md` (T-08 `:827`, cost_ledger_entry uq now includes `effective_date` `:382`), `inventory-data-model/INVENTORY-DATA-MODEL.md` (`:630-682`). **Still stale at 13:24 ET:**
- `inventory-data-model/phase4/PHASE4-STATUS.md` (mtime 12:23): `:36` still "**LIFO/FIFO — decided:** no NetSuite-style averaging; T-08 `WORKSHEET` and T-20/T-23 use normal costing" (contradicts implemented averaging); `:41` residual list; `:121-122` FS-05 residual wording (review 19 state; no M1/C-10/locking/averaging closure); `:185-189` review-19 outcome (M1/M2/concurrency still listed as accepted/optional follow-ups); no review-20/post-closure section.
- `inventory-data-model/RESIDUAL-REGISTER.md` (12:23): `:36`, `:193-194` FS-05 rows, `:208` P4-5a bullets (still "LIFO/FIFO normal layer costing"), `:211`, `:276`, `:292-293` ("Remaining FS-05 follow-ups … carry exact outbound consumed value … C-10 underwater caveat …") — all superseded by tasks 61–63/review 20.
- `inventory-data-model/RELEASE-READINESS.md:469` and `STATUS.md:4` (12:22): still review-18/19 wording only; no post-closure fixes/worksheet averaging. `PHASE4-PLAN.md:61` is the historical review-18 outcome; its P4-5 row still says "LIFO/FIFO use normal layer costing" (`:15`) — update to post-closure averaging.
- `inventory-data-model/phase4/worksheet-count-audit.md` (13:10): §11 item 5 (`:400-406`) still "**DECIDED: not implemented; normal layer costing retained** … any FS-05 decision to add worksheet averaging remains open"; §11 item 8 (`:420-426`) still says design docs "still carry older … LIFO/FIFO averaged"; §13.5 recommended wording (`:659-665`) still "state LIFO/FIFO worksheets use normal layer costing (no averaging)". These are current-tense in the audit's residual/decision list and contradict its own updated top/§13.3/§13.9.
- `phase4/fs05-multilayer-fix.md:244-262` §9 retains review-19 "not fixed here"/"deliberately unimplemented" text; top post-closure note explicitly supersedes it (acceptable as historical, but §9 could be annotated).
- `design/DATA-MODEL.md:410` DM-COST-02 still unconditionally says FIFO/LIFO objects "must have layers matching `item_cost.qty_on_hand/value_base`" while C-10/gates now define the underwater negative-position exception (0 qty/0 value); qualify the invariant (or cross-reference C-10/`gates.md`).
- `phase4/fs05-multilayer-fix.md`/`worksheet-count-audit` old test names/counts: absorbed by the updates above except the noted stale passages. `design/FEATURE-SETS.md` untouched (no conflicting worksheet-averaging statement; high-level FS-04/FS-05 text remains consistent).
- **Impact:** documentation accuracy only; no code/contract effect. **Fix:** finish the lead rebase (mark all four follow-ups closed, cite review 20/new tests/§13.9, remove superseded "not implemented/open" text, qualify DM-COST-02). The fix's own docs (`fs05-postclosure-fixes.md`, `fs05-concurrency-lock.md`, `gates.md`, `fs05-multilayer-fix.md` top note) are accurate.

### M2 — C-06 remains red on a clean WARN negative tenant in a full 22-gate run (pre-existing, not C-10) — CLOSED in §10 addendum
**Resolved (§10):** the lead added `b.qty_committed > 0` to the C-06 over-commit predicate. Own re-verification: clean WARN negative FIFO/LIFO `N1`/`N2` → **22/22 PASS** (C-06 zeros, C-10 PASS); genuine no-backorder over-commit still FAILs on positive/negative/zero on-hand; backordered over-commit allowed; positive fixture unchanged. The paragraph below is the review-time record.
Own clean WARN negative FIFO tenant `N1`: `phase3_checks --tenant N1` → **21/22**, only **C-06** (`policy_over_commitment` `over_committed_without_backorder=1`), while **C-10 PASS** (`underwater_layer_method_item_costs=1`, `underwater_layer_mismatches=0`). C-06 counts `qty_committed > qty_on_hand`; with on-hand −2 and no commitment, the position is treated as over-committed without a backorder. This is pre-existing C-06 gate semantics, not introduced by the C-10 exception; the C-10 task/evidence correctly scopes to C-10, and positive/averaged tenants pass 22/22. If negative WARN tenants are expected to pass the whole gate suite, C-06 needs a negative-position/backorder exception or note in a separate gate decision. Not a release blocker for this follow-up; noted for release/gate honesty.

---

## 8. Residual notes and release impact

**Accepted residual notes (documented; non-blocking):**
1. **Partial single-layer split rounding (1e-12):** partially consuming a single layer whose unit cost is non-terminating (e.g. exact 15@70, unit 4.666666666667, take 3) splits via `q12(take × unit_cost)` → consumed 14.000000000001 / remaining 55.999999999999 (sum 70 preserved; item_cost/layer/entry consistent; C-10 passes). Pre-existing; exact-carry/whole-layer/worksheet paths unaffected. Optional follow-up: exact value-ratio splitting.
2. **Reversal restores value, not layer-split history:** both averaged-worksheet and T-07/T-20 reversals create one compensating layer at the exact reversed value/unit; the original split is not restored (history was exhausted). Documented; INV-10 holds exactly.
3. **Estimated source outbound in a paired transfer** does not propagate `estimated=true` to the destination layer/IN entry (pre-existing; noted).
4. **Lock coarseness/limits:** item-level key is a safe superset (coarser than per-cost-object; no observable extra serialization today because `ledger_seq` is tenant-wide); future direct repository/contract callers must acquire the lock; `post_import` savepoint locks persist to outer commit/rollback (opposite-order imports can deadlock as with balance locks); configuration changes (method/group) are not serialized; correctness assumes `READ COMMITTED`; first-ever tenant/period postings serialise on `platform.fiscal_period` insert before item locks.
5. **NetSuite parity scope:** only the cited *Creating an Inventory Worksheet* LIFO/FIFO averaging statement (plus existing P4-5a worksheet guards) is implemented; no broader NetSuite parity, load or legacy-data claim.

**Remaining for release (unchanged; CONDITIONAL GO fresh-rebuild):**
- Explicit user authorization → commit → PR → full CI on the committed SHA (CI's `provenance-gates`/deploy `verify` validated offline only; **no GitHub run**); PG16 CI (all evidence here is PG17.12).
- P4-4a ops: external cron/worker with owner/migration DSN (`ledger`/`platform`/`replenishment.partition.maintenance`), alerting on C-16 `rows_outside_partitions`/job failures/window ends, contiguous extension discipline.
- P4-5a: approval/SoD decision (`inventory.worksheet.approve` + HARD SoD unused), optional DB CHECK/trigger migration, DTO exposure of `ownership`/`uom_id`, FS-04 lifecycle wording.
- P4-3b: sign the dated deprecation window (earliest removal 2027-07-01), execute/owner-review backfill only if a retained dirty DB is in scope.
- D-13: additive dimension migration for V-11/V-12/V-15/V-16/V-18 and non-V-01 flat dims, real revenue source, generic export CSV continuation, volume benchmark, platform role/user precedence decision.
- Phase 1/backlog: 276 deprecated aliases, idempotency runtime enforcement, If-Match/ETag, DTO tightening, I-05 drift, full external Python SDK generator.
- Fresh-rebuild ops/roles/backup/freeze, UAT and product/finance/QA/ops/security sign-off. (The M1 doc rebase and M2 C-06 caveat are resolved in §10.) No production/NetSuite-parity/load claims.

---

## 9. Hygiene

- **Only file authored:** this report. No code/migration/contract/design/baseline/test edits by the reviewer; the changes under review are the three agents' (tasks 61–63) and the lead's partial doc rebase.
- **Hygiene:** no commit/push; HEAD stays `8058075`; working tree uncommitted (`git status --short` 277 entries); no production DB; `inv-s0-gate` untouched; `audit.before.json` untouched (mtime Dec 23); my container `inv-fs05c-rev-pg-2026` removed; **lead's `inv-fs05-lead2-pg` untouched**.
- **Regenerated by validation commands (expected):** `build_model.py` rewrote `inventory-data-model.json`/`ENTITY-CATALOGUE.md`/`inventory-erd.mmd`/`physical-coverage.md` deterministically; `api_residual_report.py` refreshed `verification/evidence/RESIDUALS/api-residuals.json`; `contract_runtime_diff.py` refreshed `contract-runtime-diff.json`. All current at `0043` (oracle MATCH, baseline strict 0, validate 52/52, export/contracts current, diff ok).
- **Scratch:** `/tmp/p20_*` probes, seed scripts, logs and JSON only.

**Addendum (§10) hygiene:** only this report was edited. Own Docker container `inv-fs05c-rev-pg-2026` (PG 17.12) was auto-removed when the Docker VM disk (`/dev/vdb1`, 39.1 GB) hit 100% (unrelated projects' images/volumes occupy ~37 GB); a concurrent full-integration run hit 3 environment-only `DiskFullError` failures in migration, so full integration was rerun **alone** on a fresh disposable host-native PostgreSQL 17.10 cluster (`/tmp/p20c_pgdata`, `127.0.0.1:55509`) → **690 passed**, with gate/C-06 probes reproduced identically there. Host cluster stopped and `/tmp/p20c_*` removed at end. `inv-fs05-lead2-pg`, `inv-s0-gate`, `audit.before.json` untouched; HEAD `8058075`; no commit/push/prod.

---

## 10. Addendum — C-06 negative-position fix (review 20 M2) and M1 doc rebase — CLOSED

**Scope:** lead follow-up on review 20 M2. **Changed:** `tools/phase3_checks.py` C-06 `policy_sql`/`policy_sample_sql` + note; `inventory-data-model/phase3/gates.md` C-06 row; `app/tests/integration/phase3/test_c10_underwater.py` (+1 test → 8); lead doc rebase (PHASE4-STATUS/PLAN, RESIDUAL-REGISTER, RELEASE-READINESS, STATUS, worksheet-count-audit, design/DATA-MODEL). **No migration/head/contract/runtime/API change:** HEAD `8058075`, `0043_partition_defaults`, 43 revisions; 0 files under `app/migrations`, `contracts`, `deployment/runtime.openapi.json` changed. **Verdict:** **M2 CLOSED**, **M1 CLOSED** (rebase complete), **all four review-19 follow-ups remain CLOSED**, final **0 BLOCKER / 0 MAJOR / 0 MINOR** for the fix; release remains **CONDITIONAL GO** for the fresh-rebuild path (remaining release items unchanged, §8).

**Fix inspected:** `tools/phase3_checks.py:1567-1569` — over-commit predicate now `b.qty_committed > 0 AND b.qty_committed > k.key_qty_on_hand` (positions / with backorder / without backorder); sample query `:1613` same; component note `:1662`; `gates.md:114` C-06 row updated. New test `test_c06_zero_commitments_on_negative_position_is_not_overcommitment` (`test_c10_underwater.py:648`): clean WARN negative → C-06 PASS; then balance `qty_committed=1` + ACTIVE commitment 1 with no backorder → FAIL `over_committed_without_backorder=1` with sample (non-vacuous).

**Independent verification** (fresh head-0043 PostgreSQL; own `PostingPort`-seeded tenants, rerun on host PG 17.10; Docker PG 17.12 run identical):

| Own probe tenant (on-hand / committed / backordered) | C-06 | `policy_over_commitment` (positions / with / without) | Samples |
|---|---|---|---|
| Clean WARN negative FIFO `N1` / LIFO `N2` (−2 / 0 / 0) | **PASS** — 22/22 gates | 0 / 0 / 0 | 0 |
| Positive clean `P1`; averaged `G1`/`G2` | **PASS** — 22/22 each | 0 / 0 / 0 | 0 |
| `POS_CLEAN` (5 / 0 / 0); `ZERO_CLEAN` (0 / 0 / 0) | **PASS** | 0 / 0 / 0 | 0 |
| `POS_NOBACK` (5 / 6 / 0) | **FAIL** | 1 / 0 / 1 | 1 (`key_qty_on_hand 5`, `qty_committed 6`) |
| `NEG_NOBACK` (−2 UNDERWATER / 1 / 0) | **FAIL** | 1 / 0 / 1 | 1 (`key_qty_on_hand -2`, `qty_committed 1`) |
| `ZERO_NOBACK` (0 / 1 / 0) | **FAIL** | 1 / 0 / 1 | 1 (`key_qty_on_hand 0`, `qty_committed 1`) |
| `POS_BACK` (5 / 6 / 1); `NEG_BACK` (−2 / 1 / 1) | **PASS** (allowed) | 1 / 1 / 0 | 0 |

- `commitment_bounds_and_status` and `balance_commitment_projection` were 0 violations in every probe; `NEG_NOBACK` C-06 FAIL with **C-10 PASS** (no cross-gate effect). **(a)** clean WARN negative FIFO/LIFO now **22/22 PASS** (was 21/22, C-06 only): `gates_passed=22, gate_violations=0`; C-06 zeros; **C-10 PASS** (`underwater_layer_method_item_costs=1`, `underwater_layer_mismatches=0`, `layer_sum_mismatches=0`). **(b)** genuine over-commit without backorder still FAILs on positive, negative and zero on-hand. **(c)** over-commit with a backordered commitment still allowed (`POS_BACK`/`NEG_BACK`; positive clean fixture expects positions 1 / with 1 / without 0). **(d)** `test_phase3_gates.py` was **not modified**; clean-fixture C-06 expectations unchanged (`:125-131`), C-06 corruption test still fails; unit tools **10 passed**. **(e)** no other gate affected: N1/N2/P1/G1/G2 all **22/22**; no migration/contract/runtime change.
- **Suites:** `test_c10_underwater.py` **8 passed** (was 7); `test_phase3_gates.py` **20 passed**; targeted phase3 dir **31 passed**; `unit/tools/test_phase3_checks.py` **10 passed**; **full integration 690 passed, 0 failed, 0 skipped in 2:27** (was 689; +1). Five-suite collected **2,104** (2,103 passed + 1 pre-existing skip). `ruff check app tools/phase3_checks.py` clean; `py_compile` clean; `validate_model` 52/52; runtime OpenAPI current. Contracts 159 / unit 1,009 / invariants 142+1 skip / migrations 103 unchanged from §6 (run pre-fix; delta is C-06 SQL/test/docs only).
- **M1 doc rebase (lead, 13:27–13:30 ET; final editorial pass 13:40–13:42 ET) — CLOSED:** all §7 M1-listed passages re-checked: `PHASE4-STATUS` `:36` (averaging), `:191-201` (review 20 + C-06 follow-up), `RESIDUAL-REGISTER` `:193-194,:209,:296-310`, `RELEASE-READINESS` `:31,:155,:469,:472`, `STATUS` `:4`, `PHASE4-PLAN` `:15/:57/:63`, `worksheet-count-audit` `:41,:400-406,:659-665`, `design/DATA-MODEL.md:410` (DM-COST-02 qualified for `qty_on_hand < 0`: layers 0/0). `fs05-multilayer-fix.md` §9 is historical, superseded by its top post-closure note (acceptable). **Editorial residuals — fixed by lead 13:40–13:42 ET:** (1) counts now read **690 integration / 2,104 collected (2,103 pass + 1 skip) / C-10 8 tests** across PHASE4-STATUS, RESIDUAL-REGISTER, RELEASE-READINESS, STATUS, README, HEADLESS-READINESS, PHASE4-PLAN, worksheet-count-audit §13.9 and fs05-postclosure-fixes (no `689`/stale `2,103` collected references remain); (2) `phase3/gates.md:323` test row and `test_phase3_gates.py:11-13` docstring now describe C-06 as a gate (`qty_committed > 0` required; backorder allowed; no-backorder fails), and lead docs carry the final **0 BLOCKER / 0 MAJOR / 0 MINOR (M1–M2 raised and closed)** verdict. The only remaining "report-only" C-06 phrase is `gates.md:142-143`, inside the 0039-historical section and covered by the file's top supersession note — historical, not a current-state claim (acceptable).
- **Hygiene:** own Docker container auto-removed after unrelated Docker-VM disk exhaustion (see §9 addendum); full integration rerun alone on fresh disposable host PG 17.10 → 690 passed; host cluster stopped, `/tmp/p20c_*` removed; `inv-fs05-lead2-pg` untouched; no commit/push/prod; only this report edited.
