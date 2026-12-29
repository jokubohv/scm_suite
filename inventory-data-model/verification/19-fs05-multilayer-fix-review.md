# 19 — FS-05 multi-layer FIFO/LIFO outbound fix review (review 18 MAJOR-1 closure)

**Reviewer:** `p3-reviewer` (independent of the costing fix author; author of reviews 11–18)
**Date:** 2026-12-28 (America/New_York; runs 12:04–12:23 ET)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0–4 tree
**Head:** **`0043_partition_defaults`** (43 revisions; **unchanged** — no migration)
**Scope:** independent verification of the fix for review 18 MAJOR-1 (pre-existing FS-05 multi-layer FIFO/LIFO outbound uniqueness failure): engine aggregate outbound entry, layer persistence/consumption trail, REVALUE/LANDED layer updates, INV-17/INV-10/INV-11/INV-13 consistency, regression on other costing paths, test replacement/audit, contracts/counts, and the three residual notes.
**Handoff:** [`../phase4/fs05-multilayer-fix.md`](../phase4/fs05-multilayer-fix.md), [`../phase4/worksheet-count-audit.md`](../phase4/worksheet-count-audit.md) §13.9.
**Write scope:** this file only. No code/migration/contract/design edits by the reviewer; no commit/push; no production DB; `inv-s0-gate` untouched; lead's concurrent container `inv-fs05-lead-pg` untouched.
**Environment:** own disposable container `inv-fs05-rev-pg-2026` (`postgres:17-alpine` / PostgreSQL 17.12, `127.0.0.1:55501`), removed after runs. DBs: `inventory_test` (suites), `inv_fs05_probe` (own pytest probes), `inv_fs05_gate` (real-writer multi-layer tenants for C-10/C-11/22-gate runs), `inv_fs05_ext` (negative-position tenant) — all fresh `alembic upgrade head` → `0043_partition_defaults`. Scratch/probes in `/tmp` only.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | No blocker. |
| MAJOR | **0** | **Review 18 MAJOR-1 is CLOSED.** Multi-layer FIFO/LIFO outbound now posts one aggregate cost entry per ledger line/movement; no `409 COSTING_ERROR` unique collision; layers, consumption trail and `item_cost` are correct and consistent; C-10/C-11/22 gates pass on real-writer multi-layer tenants. |
| MINOR | **3** | M1 documented 5e-12 12-dp rounding drift on non-exact multi-layer transfer/reversal (newly reachable paths); M2 pre-existing C-10 negative-position gate caveat (confirmed, documented); M3 lead-owned docs still say FS-05 "open/not fixed" at review end (doc rebase pending; fix docs themselves are current). |

**MAJOR-1 closure: YES.** Own probes and independent gate runs confirm:
- FIFO/LIFO multi-layer outbound via **T-08, T-07, T-20, T-23 and T-09** posts exactly **one** `OUT` cost entry per ledger line (INV-17; `uq_entry_line_run` kept unchanged), qty = −required, value = −Σ consumed layer values (+ estimated remainder), `unit_cost` = weighted average, `layer_id` only for a single non-estimated CONSUME, `rounding_residual=false`;
- `cost_layer` rows are persisted from the engine's final state (full exhaustion → `EXHAUSTED` 0/0; 3-of-10 → 7@28; partial multi-layer leaves exact remainder), and **layer sums equal `item_cost` qty/value**; `cost_layer_consumption` has one row per CONSUME with correct qty/value, per-layer monotonic `consumption_seq` and `cost_ledger_entry_id` = the aggregate OUT entry;
- T-24 REVALUE and T-26/T-27 LANDED now update layer values/unit costs (positive and negative), consuming no quantity; over-reduction is rejected (`COSTING_ERROR` / INV-15) without state change;
- estimated remainder/estimated-layer paths remain coherent (aggregate weighted-average entry `estimated=true`, `layer_id NULL`, consumption trail only layer portion; negative position → UNDERWATER as designed);
- single-layer, AVERAGE, STANDARD, GROUP_AVERAGE and value-document behaviour is regression-free in the suites.

**Residual notes verdict:** (1) reversal representation/rounding — **accept as documented residual** (exact for exact averages; non-exact 5e-12 carried consistently; `value_reverse`/`persist_reversal` unused as stated); (2) non-exact multi-layer T-09 rounding — **accept as documented residual** (pre-existing 12-dp unit-cost design; 22/22 gates and C-10/C-11 pass; recommend an optional FS-05 follow-up if zero-drift header totals are required); (3) C-10 negative-position caveat — **confirmed pre-existing** (own negative FIFO tenant fails `layer_projection_vs_item_cost`: item_cost −2/−20 vs layers 0/0); documented in §9.3; not introduced by the fix; recommend a C-10 underwater note/exception or formal acceptance.

**Release:** review 18's FS-05 open release risk is **removed**. Release remains **CONDITIONAL GO for the fresh-rebuild path** (0040 Phase 3 record + Phase 4 closure); remaining conditions are in §8 (commit/PR/CI, PG16, ops, P4-5a/P4-3b/D-13/Phase 1 residuals, sign-offs, docs rebase).

### MINOR findings

| ID | Finding | Evidence | Recommendation |
|---|---|---|---|
| **M1** | Non-exact multi-layer T-09 transfer / partial reversal carry a **5e-12** 12-dp rounding drift. | Own probes: T-09 header `total_value_base = 0.000000000005` (dest layer/item_cost 70.000000000005, unit 4.666666666667); partial T-08 reversal +70.000000000005 (item 100.000000000005); [`fs05-multilayer-fix.md`](../phase4/fs05-multilayer-fix.md):214–232; gates pass. | Accept as documented residual (pre-existing 12-dp unit-cost design; consistent across ledger/item_cost/layers; below 1e-9). Optional follow-up: carry exact outbound consumed value to the paired inbound leg/reversal. |
| **M2** | C-10 `layer_projection_vs_item_cost` has no negative-position/underwater exception. | Own tenant: FIFO 5@4+5@10, WARN, −12 → item_cost −2/−20 UNDERWATER, layers 0/0; `phase3_checks --checks C-10 --tenant …` → **FAIL**, 1 `layer_sum_mismatches`; `tools/phase3_checks.py:3827-3836`; documented §9.3. | Pre-existing gate/accounting caveat, not a regression. Document in C-10 note or add an explicit underwater exception/acceptance; no fix needed for this change. |
| **M3** | Lead-owned docs still describe the FS-05 defect as OPEN/not fixed and cite the removed 409 test (fix docs are current; lead rebase was announced as concurrent). | At 12:20 ET: `RESIDUAL-REGISTER.md`:32, :193, :207, :210, :270; `PHASE4-STATUS.md`:36, :41, :121–122, :167, :174, :176; `RELEASE-READINESS.md`:469; `STATUS.md`:4; `INVENTORY-DATA-MODEL.md`:628, :661; `design/ARCHITECTURE.md`:379 ("open residual"); `design/DATA-MODEL.md`:382 `uq` text omits `effective_date`. | Lead doc rebase: mark MAJOR-1 fixed/closed, point to §13.9/fs05 doc and new tests; add review 19 outcome. Doc-only. |

---

## 1. Method and independent environment

1. Fresh head-0043 disposable Postgres 17.12; no migration applied (43 revisions).
2. **Own pytest probes** (`/tmp/p19_fs05_probe_test.py` + plugin, **8 passed**, independent of author test code; uses `PostingPort` + direct SQL only): T-08 multi-layer FIFO/LIFO + full exhaustion + later receipt/outbound; partial 3-of-10; T-07 FIFO and T-20 LIFO; T-09 exact FIFO/LIFO + non-exact; full and partial reversal; T-24/T-26 ±/over-reduction; estimated remainder; single-layer/AVERAGE; T-21/T-23 consigned; two-line same-transaction consumption.
3. **Pure engine probe** (no DB): estimated-layer consumption (`layer_id NULL`, `estimated=True`, 7@35), estimated remainder (5@4 + est 5@6 = 50/10 → 5.00, −5/−30 UNDERWATER), non-terminating 70/15, REVALUE/LANDED on partially consumed and zero-value layers (exhausted layer receives 0; zero-value layers allocate by qty), negative LANDED → `LAYER_VALUE_NEGATIVE`.
4. **Real-writer gate tenants:** `inv_fs05_gate` FIFO (receipts 10@4+10@6 → T-24 +20 → T-26 +10 → T-08 Δ−15 → T-07 −2 → T-09 transfer 2 → T-08 reversal) + LIFO (receipts 10@4+10@6 → T-08 Δ−15 → T-07 −5 → receipt 5@9 → T-09 transfer 5); separate non-exact T-09 tenant (FIFO 10@4+10@6 transfer 15); `inv_fs05_ext` negative FIFO tenant (WARN, receipts 5@4+5@10, −12). Ran full `phase3_checks` (22 gates) with `--tenant`.
5. Repository tools/static: oracle, baseline `--strict`, chain/parallel/features, `validate_model`, `build_model`, export/generate/lint/diff, `api_residual_report`, `refresh_fk_appendix --check`, `sdk_smoke` (from review 18 state; not re-run in this review), ruff/mypy.
6. Suites on `inventory_test`: contracts (159), unit (989), invariants (139 collected), migrations (103), full integration (653), targeted costing+worksheet (75), inventory_ledger+phase3 (111).

---

## 2. Code review — what changed and how it behaves

- **`app/modules/costing/engine.py`**
  - `_value_layered` outbound (`:1056-1088`): `consume_layers` supplies actions/consumed total; now emits **one** `CostEntryDraft("OUT", -require, q12(consumed_total/require), -consumed_total, layer_id=single_layer_id, estimated=any-estimated)`; `single_layer_id` only when exactly one CONSUME action and not estimated (`:1065-1069`); per-layer/residual OUT entries removed; `estimated` = remainder or any consumed estimated layer (`:1063`); `ValueResult.unit_cost = entries[0].unit_cost` (weighted average for outbound; `:1090`). GL intents unchanged (COGS for OUT, XFROUT/asset otherwise).
  - `_value_only` (`:1134-1138`): `revalue_layers` now runs for **`REVALUE` and `LANDED`** when `ctx.uses_layers and layers`; partial application raises `CostingConflict`; negative result raises `LAYER_VALUE_NEGATIVE` (INV-15). Inbound/AVERAGE/STANDARD paths untouched.
- **`app/modules/costing/repository.py::persist_value_result` (`:868-1054`)**
  - `new_layers_by_id` from final `result.new_layers` (`:898`); CREATE layers inserted first with final state and an engine-id → persisted-id map (also maps `derived_from_layer_id`); existing layers touched by `CONSUME`/`REVALUE`/`CLOSE` updated from final state with `version+1` (`:926-960`), untouched layers not rewritten; missing touched-layer final state/row raises.
  - Cost entries appended after layers (`:962-985`); consumption trail appended after entries, one row per CONSUME: qty/value from the action, `consuming_transaction_line_id`, per-layer `max(consumption_seq)+1` (`:1004-1025`), and `cost_ledger_entry_id` = the single negative-qty entry with movement type `OUT`/`ADJUST`/`TRANSFER` (must be exactly one when CONSUME actions exist, `:993-1002`, else validation error).
  - Append-only inserts only; tenant-scoped; item_cost update/outbox unchanged. `persist_reversal` (`:1056`) remains unused by the live path (confirmed by grep: only definition + engine `value_reverse` + contract wrapper).
- **Constraint kept:** `costing.cost_ledger_entry` `uq_entry_line_run (tenant_id, inventory_transaction_line_id, movement_type, cost_run_id, effective_date) NULLS NOT DISTINCT` (`app/modules/costing/tables.py:268-271`) — verified present in DB; this **is** the INV-17 enforcement, not weakened.
- **No consumer breakage:** grep for `cost_ledger_entry.layer_id` consumers returned only engine serialization and tests; reporting/valuation views use `item_cost`/`cost_layer`; `replay_cost_ledger` sums qty/value deltas only; C-10 layer/value/entry checks are all passing (below).
- **Edge notes (verified by probe):** REVALUE on partially consumed layers emits a zero-value REVALUE action for an EXHAUSTED layer; the repository rewrites it harmlessly (version+1, 0/0), allocation to open layers is correct. Same-transaction multi-line outbounds get per-layer `consumption_seq` 1,2 across separate `persist_value_result` calls; each line has its own OUT entry. Two concurrent same-cost-object postings on different balance rows are not serialized by a cost-object advisory lock (see §6, pre-existing observation).

---

## 3. Independent probe evidence

### 3.1 Own DB probes (`inv_fs05_probe`; **8 passed**)

| Probe | Result |
|---|---|
| T-08 multi-layer FIFO | receipts 10@4 + 10@6; worksheet Δ−15 → 200 POSTED, T-08 total −70; **one** OUT entry (`-15 / -70 / unit 4.666666666667`, `layer_id NULL`, `estimated=false`, `rounding_residual=false`), line value −70; item_cost **5 / 30 / avg 6**; layers **10@4→EXHAUSTED 0/0**, **5@6→OPEN 30**; consumption 2 rows (10/40 + 5/30), both `seq=1`, both linked to the OUT entry; Σ entries == item_cost; layer sum == item_cost |
| T-08 multi-layer LIFO | same receipts → T-08 total −80; one OUT entry (`-15 / -80 / 5.333333333333`, `layer_id NULL`); item_cost **5 / 20 / avg 4**; layers 5@4 OPEN 20 + 10@6 EXHAUSTED 0/0; consumption 10/60 + 5/20, seq 1, linked |
| Full exhaustion + later receipt/outbound (both) | target 0 → OUT −5 (FIFO −30 / LIFO −20), layers both EXHAUSTED, item_cost 0/0; later receipt 5@7 creates **layer_seq 3**; target 2 → one OUT −3/−21 unit 7, `layer_id` = layer 3, layer 3 = 2@14 OPEN, consumption seq 1 on layer 3 |
| Partial consumption (both) | receipt 10@4; target 7 (Δ−3) → entry −3/−12 unit 4, `layer_id` = the layer; layer **7@28 OPEN** (old bug left 3@12); consumption 3/12 seq 1; item_cost 7/28 |
| T-07 / T-20 multi-layer | FIFO T-07 −15 → one OUT −15/−70, item 5/30, layers correct; LIFO T-20 count variance −15 → one OUT −15/−80, item 5/20, layers correct |
| T-21/T-23 consigned multi-layer | T-21 receipts 10@4 + 10@6 (CONSIGNED); T-23 −15 (CONSIGNED_ADJUST) → one OUT −15/−70 unit 4.666666666667, `layer_id NULL`; item_cost 5/30; layers correct; 2 consumption rows linked to the OUT entry |
| T-09 exact FIFO/LIFO | receipts 10@2 + 10@8; transfer 15: OUT −60 unit 4 / −90 unit 6; dest IN +60/+90 with `layer_id` = new dest layer (15@4 / 15@6); transaction totals qty 0 / **value 0**; 2 consumption rows linked to source OUT; no consumption on dest line; both cost objects' layers == item_cost |
| T-09 non-exact FIFO | receipts 10@4 + 10@6; transfer 15 → source OUT −70 unit 4.666666666667; dest IN +70.000000000005 (unit same), dest layer 15@70.000000000005; T-09 header `total_value_base = 0.000000000005` (M1) |
| Reversal full exhaustion (FIFO/LIFO) | T-08 −20/−100 unit 5 → reverse: T-08 reversal +20/+100; **one** IN entry +20/+100 unit 5, `layer_id` = new layer; layers 2×EXHAUSTED + **1×OPEN 20@5 layer_seq 3**; item_cost 20/100/avg 5; Σ entries == item_cost; consumption trail unchanged (2 rows linked to original OUT) |
| Reversal partial non-exact (FIFO) | T-08 −15/−70 unit 4.666666666667 → reverse: +15/**+70.000000000005**; item_cost 20/100.000000000005; layers 5@30 OPEN + 15@70.000000000005 OPEN + 10@4 EXHAUSTED; layer sum == item_cost; Σ entries == item_cost; consumption 2 rows unchanged (M1) |
| T-24 REVALUE / T-26 LANDED / LANDED reversal | 10@4+10@6 (100) → T-24 +20 → layers **10@4.8=48 + 10@7.2=72**, item 20/120/6, one REVALUE entry qty 0 value +20; T-26 +10 → **52 / 78**, item 130/6.5; T-26 −10 → **48 / 72**, item 120/6; layer versions 1→2→3→4; Σ entries == item_cost; over-reduction T-26 −500 rejected `COSTING_ERROR` ("revaluation would make layer value negative (INV-15)"), state unchanged (120; 48/72) |
| Estimated remainder | WARN; FIFO receipts 5@4 + 5@10 (70); adjustment −12 → one OUT **−12/−90 unit 7.5 `estimated=true` `layer_id NULL`**; consumption only layer portion 10/70 (2 rows linked); layers both EXHAUSTED; item_cost **−2/−20 UNDERWATER**; Σ entries == item_cost |
| Single-layer FIFO / AVERAGE regression | single-layer 10@4, −4 → OUT −4/−16 unit 4 `layer_id` set, layer 6@24 OPEN, item 6/24; AVERAGE 10@4+10@6, −5 → one OUT −5/−25 unit 5, no layers, item 15/75/5 |
| Multi-line same transaction (T-07, 2 lines −3 & −4) | 2 lines → **2 OUT entries** (one per line; `layer_id` each), total −7/−28; consumption seq **1 and 2** on layer 1; layers 3@12 + 10@60; item 13/72; Σ entries == item_cost |

### 3.2 Pure engine probe (no DB) — passed
Estimated receipt (10@5 estimated) → consuming estimated layer −3: one OUT −3/−15 unit 5, `layer_id NULL`, `estimated=True`, layer 7@35; estimated remainder 5@4 + est 5@6, −10 → −10/−50 unit 5 `layer_id NULL` `estimated=True`, state −5/−30 UNDERWATER; non-terminating 70/15 → one OUT −15/−70 unit 4.666666666667, consumption sum 15/70; REVALUE +10 on exhausted+open layers → open layer +10 (exhausted untouched at 0); LANDED −100 rejects `LAYER_VALUE_NEGATIVE`; zero-value layers REVALUE +10 → 5/5 by qty.

### 3.3 Real-writer gate tenants (`inv_fs05_gate` / `inv_fs05_ext`)

- **Multi-layer gate tenant** (FIFO flows above incl. T-24/T-26 non-exact T-08 −91 → reversal +91.000000000005; LIFO flows): `phase3_checks --tenant …` → **exit 0, 22/22 gates PASS, 0 violations**; **C-10 PASS** (`item_costs_checked=4`, `item_cost_vs_cost_ledger_entries`: 0 qty/0 value mismatches; `layer_projection_vs_item_cost`: 0 layer-sum mismatches, 0 nonlayer open layers; `balance_value_projection` 0; method grain 0); **C-11 PASS** (all posted-link components 0; 0 duplicate links; 9/9 partial unique indexes).
  SQL cross-check: 4 item_costs — every row `layer_qty == item_cost.qty`, `layer_value == item_cost.value`, `Σ entries qty/value == item_cost` (FIFO source 16/98.800000000005; dest 2/15.6; LIFO source 0/0; dest 5/45); **0 ledger lines with >1 OUT entry**; 8 consumption rows linked to 6 distinct OUT entries; entries IN 8 / OUT 6 / REVALUE 1 / LANDED 1.
- **Non-exact T-09 tenant** (FIFO 10@4+10@6 transfer 15; header value 5e-12): `phase3_checks --tenant …` → **22/22 PASS**; C-10/C-11 PASS. Confirms the rounding drift is tolerated by all gates (M1).
- **Negative-position tenant** (FIFO WARN, −12 → item_cost −2/−20 UNDERWATER, layers 0/0): `phase3_checks --checks C-10 --tenant …` → **FAIL** with 1 violation: `layer_projection_vs_item_cost` sample `{layer_qty: 0, layer_value: 0, qty_on_hand: -2, value_base: -20}`. Confirms residual note 3 (M2); no other gate run on this tenant.

---

## 4. Test audit — no weakening; replacement is stronger

- **Replaced pin:** `test_fifo_lifo_multi_layer_worksheet_outbound_hits_cost_entry_uniqueness_limit[FIFO|LIFO]` (2 parametrized cases) is gone; `test_phase4_worksheet_residual.py` now has 14 tests = 10 − 2 + **6** positive cases:
  `test_fifo_lifo_multi_layer_worksheet_outbound_posts_one_aggregate_entry[FIFO|LIFO]` (asserts entry −15/−70 unit 4.666666666667 FIFO, −15/−80 unit 5.333333333333 LIFO, `layer_id NULL`, no residual, one OUT for the line, item_cost 5/30/6 or 5/20/4, exact layer states, 2 consumption rows 10/40+5/30 / 10/60+5/20 seq 1 linked to the entry, sum qty 15 / value 70/80),
  `test_fifo_lifo_multi_layer_full_exhaustion_then_receipt_and_outbound[FIFO|LIFO]` (target 0 → both EXHAUSTED, 0/0; then receipt 5@7 layer_seq 3 and target 2 → OUT −3/−21 `layer_id` set),
  `test_fifo_lifo_partial_consumption_leaves_remaining_not_consumed_amount[FIFO|LIFO]` (7@28 catches the old action.qty bug). Single-layer, drift, group-average and count tests retained.
- **New** `app/tests/integration/costing/test_fs05_multilayer_outbound.py` (**12** real-PG tests): T-07, T-20, exact T-09 transfer FIFO/LIFO, full reversal, partial reversal (5e-12 documented), per-layer seq, T-24/T-26 ±, estimated remainder. Assertions are concrete values (no tautologies); negative/error behaviour covered by over-reduction/estimated tests and the unchanged `uq_entry_line_run`.
- **Tracked additions only:** `git diff --stat` for `test_costing_engine_units.py` (+303, 7 new tests: aggregate multi-layer, single layer, partial rounding, estimated remainder, estimated layer, zero-cost, revalue/landed), `test_costing_methods_golden.py` (+21, 1 new), `test_value_conservation.py` (+46, 1 new) — **0 removed lines**, so no existing expectation was relaxed. No deleted test files; no new skips/xfails.
- **Total collected 2,043** (was 2,018 at review 18): unit 989 (+7), integration 653 (+16 = +4 net in phase4 residual + 12 new), invariants 139 (+2); contracts 159 and migrations 103 unchanged. Old test name now occurs only in historical documentation (audit §13.3/§13.7 note, fs05 handoff, and the lead docs pending rebase — M3).

---

## 5. Contracts, counts, gates and suites

| Check | Result (own run) |
|---|---|
| Head/migration | `0043_partition_defaults`, 43 revisions; **no new/changed migration**; `uq_entry_line_run` unchanged (NULLS NOT DISTINCT); no table/column/index change |
| Contracts/API | runtime == contract **988 paths / 1,266 ops**; `x-skeleton 0`; **276 deprecated**; **1,247 scoped**; `generate --check` `written: []`; lint PASS; runtime diff `ok:true` (declared_not_mounted 0, mounted_not_declared []); idempotency 760 writes `{278 required, 198 optional, 284 absent}`, mismatches 0, dups 0; aliases 276 = 271 shadowed + 5 compat; **no contract/runtime/DTO/route file changed** (only engine/repository/tests/docs changed since 10:41) |
| Oracle / baseline | **288 tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes / 72 fixed + 14 anchored + 6 defaults = 92 partitions**; baseline `--strict` exit 0: 86/86, 57/57, 43/43, 300/300, 35/35 probes |
| Model / chain | `build_model.py` clean (`cross_entity_fk_edges 151`); `validate_model` **52/52**, coverage 86/86; FK appendix current (151/135); chain 43 OK; parallel 43 OK; feature-sets 16/16 |
| Gates | 22/22 on multi-layer gate tenant (C-10/C-11 all components 0) and on non-exact T-09 tenant; C-10 FAIL as expected on negative-position tenant (M2) |
| Ruff / mypy | `ruff check app` All checks passed; `mypy app` Success, 294 source files |
| Suites | contracts **159 passed**; unit **989 passed** (all; with DSN envs — handoff's 984/5 is env-gated); invariants **138 passed, 1 skipped** (pre-existing role skip; 139 collected); migrations **103 passed**; full integration **653 passed, 0 failed, 0 skipped** (with `DATABASE_URL` set so `platform_data/test_platform_schema_live.py` ran; otherwise 4 env skips as in review 18); targeted costing+worksheet **75 passed**; inventory_ledger+phase3 **111 passed** (88 + 23) |
| Own probes | 8 DB tests + pure engine + gate/negative/non-exact tenants — all as expected |

**Totals:** 2,043 collected; **2,042 passed, 1 pre-existing skip, 0 failed** across all suites in my environment.

---

## 6. Residual notes assessment (explicit answers)

1. **Reversal representation (ledger reversal creates one compensating layer at weighted average; `value_reverse`/`persist_reversal` unused) — ACCEPT as documented residual.** Exact-average case is exact (own probe: −20/−100 → +20/+100, layers 3, item 20/100). Non-exact case creates +15×4.666666666667 = 70.000000000005 (item 100.000000000005; layers 5@30 + 15@70.000000000005; Σ entries == item_cost; original consumption trail unchanged) — 5e-12 consistent drift, all gates pass (multi-layer gate tenant includes a non-exact T-08 reversal: −91 → +91.000000000005; C-10 PASS). FS-05 §5.4 "new layer/adjustment representation" wording matches value-conserving single-layer behaviour; no layer-split restore promised. Verified `value_reverse`/`persist_reversal` have no live caller (grep: only definition/contract wrapper).
2. **Non-exact multi-layer T-09 transfer rounding (header total 5e-12, dest 70.000000000005) — ACCEPT as documented residual, with an optional follow-up.** Root: transfer paired leg stores only the 12-dp weighted-average unit cost (`inventory_ledger/costing.py` `_transfer_units`), so destination value `q12(15 × 4.666666666667) = 70.000000000005` while source consumed value is 70. This is the pre-existing 12-dp unit-cost design, not introduced by the engine change; the fix merely makes the multi-layer non-exact path reachable. Own non-exact tenant: 22/22 gates PASS, C-10/C-11 PASS; per cost object layers == item_cost == entries; drift is 5e-12 (well under the 1e-9 rounding tolerance noted in ARCHITECTURE INV-14) and not flagged residual. If zero-drift T-09 headers are required, a separate FS-05 change should carry the exact outbound consumed value into the paired inbound leg (rather than re-deriving from the rounded unit cost). Not a release blocker; documented in fs05 §9.1–9.2.
3. **Negative-position FIFO/LIFO and C-10 — CONFIRMED pre-existing gate caveat (M2).** Own negative tenant: FIFO receipts 5@4 + 5@10, WARN, adjustment −12 → item_cost −2/−20 UNDERWATER, both layers EXHAUSTED 0/0; C-10 `layer_projection_vs_item_cost` FAILs (1 mismatch, sample qty −2/value −20 vs layer 0/0). `tools/phase3_checks.py:3827-3836` compares layer sums to item_cost for layer methods without an underwater exception; the gate tenant has no negative position and C-10 passes on all positive tenants. This is not a regression from the fix (negative positions were always possible via estimated remainder; the fix now persists layers correctly as EXHAUSTED). Recommendation: either add an explicit underwater exception/note in C-10 or record formal acceptance; do not claim C-10 clean on negative FIFO/LIFO tenants.
4. **Additional observation (pre-existing, not introduced):** `engine.py:4` docstring says postings run "under the cost-object advisory lock", but no per-cost-object advisory lock exists in the live path (repository only locks cost-version activation; `inventory_ledger/service.py:757` locks the balance row `FOR UPDATE`; sequence/idempotency locks at `:361`/`:665`). Same-position postings are serialized by the balance row; concurrent postings to the same layered cost object through *different* balance rows (e.g. different status/ownership/`qty_class`) are not serialized, so layer updates and per-layer `max(consumption_seq)+1` could race across transactions. This is pre-existing (the old writer also read-modify-wrote layers without a cost-object lock) and not worsened by the fix; flagged for the costing owner to confirm serialization assumptions or add a cost-object advisory lock in a later change.
5. **Worksheet LIFO/FIFO averaging** remains deliberately not implemented (normal layer costing retained, per review 18/audit §13.3); the fix removes the multi-layer blocker but does not change that decision. NetSuite parity is still not claimed.

---

## 7. Findings detail

- **M1 (rounding drift, low):** exact numbers and gate results in §3.3/§6; documented in `fs05-multilayer-fix.md` §9.1–9.2; values consistent in ledger line/entry, item_cost and layers; 5e-12 = 5 × 10⁻¹² of the primary currency unit; no gate/regression. Recommend accept; optional follow-up as above.
- **M2 (C-10 negative-position caveat, pre-existing):** reproduced independently; documented in fs05 §9.3; gate code `tools/phase3_checks.py:3827-3836`; add note/exception or acceptance.
- **M3 (lead docs pending rebase, doc-only):** at review end (12:20 ET) lead-owned docs still show FS-05 as open/unfixed and cite the removed test: `RESIDUAL-REGISTER.md`:32, :193, :207, :210, :270; `PHASE4-STATUS.md`:36, :41, :121–122, :167, :174, :176; `RELEASE-READINESS.md`:469; `STATUS.md`:4; `INVENTORY-DATA-MODEL.md`:628, :661; `design/ARCHITECTURE.md`:379 ("open residual") and :425 (transfer wording suggests `derived_from_layer_id`; as-built destination layers have `derived_from_layer_id = NULL`, valued at the weighted-average unit cost); `design/DATA-MODEL.md`:382 `uq` text omits `effective_date`. The fix's own docs are current: `fs05-multilayer-fix.md`, `worksheet-count-audit.md` §13.9 (historical 409 note retained intentionally), `ENTITY-CATALOGUE`/model files regenerated. Rebase should mark MAJOR-1 closed, cite §13.9/new tests, add review 19 outcome, and align the transfer/`uq` wording. No code impact.

---

## 8. What remains for release

- **Review 18 MAJOR-1:** **closed** — remove from the release-risk list (M3 doc rebase).
- **FS-05 residuals (accepted, non-blocking):** exact-value transfer/paired-leg follow-up only if zero-drift T-09 headers are required (M1); C-10 underwater exception/acceptance (M2); pre-existing concurrency serialization confirmation (§6.4); NetSuite worksheet LIFO/FIFO averaging deliberately unimplemented (normal layer costing retained; no parity claim).
- **Process:** explicit commit authorization → commit/PR → full CI on the committed SHA (new `provenance-gates` job + deploy `verify` offline-validated only, **no GitHub run**), PG16 CI run (all evidence here and in handoffs is PG17.12 except provenance-b's PG16 run), fresh-rebuild ops run with runtime roles/backup/freeze, external scheduler/monitoring, UAT and product/finance/QA/ops/security sign-off.
- **P4-4a ops:** wire external cron/worker (`ledger`/`platform`/`replenishment.partition.maintenance`) with the owner/migration DSN (not `platform_app`); alert on C-16 `rows_outside_partitions`, job failure and window ends; contiguous monthly extension discipline.
- **P4-5a:** approval/SoD decision (`inventory.worksheet.approve` + HARD SoD pair unused; no `/approve`/`/refresh`); optional DB CHECK/trigger migration; DTO exposure of `ownership`/`uom_id`; FS-04 lifecycle wording.
- **P4-3b:** sign the dated deprecation window (earliest removal 2027-07-01); execute/owner-review backfill only for a retained dirty DB; legacy unregistered labels report-only; per-tenant registry/FK reopen triggers remain deferred.
- **D-13:** additive dimension/semantics migration for V-11/V-12/V-15/V-16/V-18 and non-V-01 flat dims; real revenue source for Revenue/Revenue Detail; generic export CSV continuation; `export_max_rows`/`export_page_size`; representative-volume benchmark before any SLA/materialisation decision; platform-owner decision on role/user precedence vs `effective_data_scopes()`.
- **Phase 1/backlog:** 276 deprecated aliases (removal after signed window); idempotency runtime enforcement (14 FS-10 PATCH/DELETE + read-only `POST /costs/reconcile`; optional modules FS-08/11/13/14/00); If-Match/ETag optionality; DTO tightening (830/1,249 responses, 292/647 request bodies permissive); I-05 4 name-drift FKs; full external Python SDK generator.
- **Not claimed:** NetSuite parity, production/legacy-data readiness, load/soak/HA/DR, security review beyond existing tests.

---

## 9. Hygiene

- **Only file authored:** this report. No code, migration, contract, design, baseline or test edits by the reviewer. The changes under review are the fix author's (`engine.py`, `repository.py`, tests, fs05/audit docs); the lead's doc rebase (M3) is pending/lead-owned and was not performed by me.
- **Hygiene:** no commit/push; HEAD stays `8058075`; working tree uncommitted (`git status --short` 274 entries); no production DB; `inv-s0-gate` untouched; `audit.before.json` untouched (mtime Dec 23); my container `inv-fs05-rev-pg-2026` removed; **lead's `inv-fs05-lead-pg` untouched**.
- **Regenerated by validation commands (expected):** `build_model.py` rewrote `inventory-data-model.json`, `ENTITY-CATALOGUE.md`, `inventory-erd.mmd`, `physical-coverage.md` deterministically; `contract_runtime_diff.py` refreshed `verification/evidence/RESIDUALS/contract-runtime-diff.json`; `api_residual_report.py` refreshed `api-residuals.json`; `sdk_smoke.py` refreshed `sdk-smoke/*`. All current at `0043` (oracle MATCH, baseline strict 0, validate 52/52, export/contracts current, diff ok).
- **Scratch:** `/tmp/p19_*` probes, seed scripts, logs and JSON only.
