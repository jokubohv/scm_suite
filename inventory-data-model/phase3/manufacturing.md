# Phase 3 — Manufacturing / WIP (M-22, C-19)

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.

**Date:** 2026-12-24 · **Task:** task-25 (`p3-manufacturing`) · **Base:** main @ `8058075` + uncommitted Phase 0/1/2/3 tree.
**Scope:** M-22 from `GAP-REMEDIATION-PLAN.md` and the T-19/commitment/event requirements in `phase3/DECISIONS.md` (D-02/D-03/D-05/D-07 read for context). No inventory-ledger, counts, costing, contract, design or migration edits by this workstream; no commit/push; no production DB.

## Result

| Requirement | Status | Evidence |
|---|---|---|
| T-19 WIP close is a **value-only** ledger transaction (qty 0 + residual value), via `close_work_order` **and** generic `/wip-transactions/{id}/post` | **Implemented and tested on real Postgres + real `PostingPort`** | `test_wip_close_real_ledger.py` asserts T-19 `total_qty_base = 0`, `total_value_base = 60/25/40`, line `qty_base = 0`, `movement_type = COST_ONLY`, `movement_direction = VALUE_ONLY`; the same path is shared by both entry points |
| Remove `qty = 1e-12` / hacky close quantity and move to value-only movement class | **Implemented** | Old `1e-12` line + movement removed; `wip_close_movement()` returns `qty = "0"`, `value_base = residual`, `movement_type = "COST_ONLY"`; `wip_transaction_line` is not created for CLOSE |
| WO component commitments: release → issue → complete → close consumes/releases, no leak, reconcile per component | **Implemented and tested on real ledger** | Real DB: one `WORK_ORDER` commitment `qty_committed = 20`, `qty_fulfilled = 20`, `released_qty = 0`, `FULFILLED`; `inventory_balance.qty_committed = 0`; `work_order_component.qty_committed = 0`. Partial close: `8` fulfilled + `12` released → `RELEASED`. Void: `20` released → `RELEASED` |
| Assembly/WIP events (T-15..T-19) emitted or explicitly target-only | **Emitted for T-15..T-19 plus lifecycle events** | Event names/when table below; emitted events validated against FS-09 JSON schemas in tests |
| C-19 fixture/check tests (T-19 txn exists value-only, commitments reconcile, event expectations) | **Added** | `test_wip_close_c19.py` (recording port, 8 tests) and `test_wip_close_real_ledger.py` (real ledger, 3 tests); full manufacturing suite 45 passed |
| Disposable Postgres only; container removed; no commit/prod | **Yes** | Container/port below; removed after the run; working tree uncommitted |

## Decisions / behaviour

### T-19 WIP close (value-only)

* `T-19` is in the ledger `VALUE_ONLY_POSTING_TYPES`; the Phase 2 line check accepts value-only movement classes
  (`COST_ONLY` etc.). The close movement is therefore `{item: WIP assembly item, location: WIP/default location,
  status: AVAILABLE/default status, qty: 0, value_base: signed residual, movement_type: COST_ONLY}`.
  The ledger stores `movement_type = COST_ONLY`, `movement_direction = VALUE_ONLY`, `total_qty_base = 0`, skips
  balance and costing updates, and emits `inventory.value.posted` (plus `inventory.balance.changed`).
* **One shared code path.** `close_work_order` creates a DRAFT `wip_transaction` of type `CLOSE` and calls
  `post_wip_transaction`; `POST /wip-transactions/{id}/post` calls the same `_post_wip_close_transaction`.
  Both post T-19, set `posted_transaction_id`, close the WO, release commitments and emit the same events.
* **CLOSE is header-only (no `wip_transaction_line`).** The installed `manufacturing.wip_transaction_line`
  check is `qty > 0` and a migration was out of this workstream's scope. A value-only close has no quantity line;
  the residual value is read from `manufacturing.work_order_wip_balance.wip_value` and the value-only ledger line
  carries item/location/status/value. `create_wip_transaction` rejects CLOSE with `lines` (422) so qty lines
  cannot be attached; `get_wip_transaction` for a CLOSE returns `lines: []`. No schema change was made.
* **Residual = `work_order_wip_balance.wip_value`** (`value_issued − value_completed`, as maintained by the
  existing issue/complete paths). Negative residuals are passed through as signed value-only movements.
* **Zero residual closes status-only** (no CLOSE `wip_transaction`, no T-19, no `wip.closed` event):
  T-19 is value-only and the ledger rejects a zero-value value-only movement. The WO still moves to `CLOSED`,
  `wip_value` is zeroed, lines/status close, outstanding commitments release and `work_order.closed` is emitted.
  This mirrors D-05's zero-variance-no-T-20 rule. `close_work_order` returns `wip_close` only when a T-19 was
  posted. (The previous invariant wording "closes only through T-19" holds for non-zero residual; tested
  separately for zero residual.)
* `wip_balance.status` becomes `CLOSED`, `wip_value = 0`, and `last_ledger_sequence` is recorded from the T-19
  posting when available. `work_order` + `work_order_line` become `CLOSED`.
* `variance_ref` in `wip.closed` is the T-19 ledger transaction id (`ledger_transaction_id` also present); no
  separate production-variance document exists in this repo (out of scope). `work_order.closed.variance_refs`
  contains that id for WIP closes with residual and `[]` otherwise.

### Work-order component commitments (D-03)

* Release commits each component with `source_type = "WORK_ORDER"`, `source_line_ref = work_order_component.id`,
  `external_ref = work_order.id`, `required_by_date = work_order.start_date`, and idempotency key
  `wo-release:<wo>:<component>`. `work_order_component.qty_committed` is set to the committed amount
  (remaining `qty_required − qty_issued`). Only needs are committed; fully issued components are skipped.
* Issue / backflush consumes through `PostingPort.consume_commitment(commitment_id, qty, transaction_id=...)`
  **after** the T-17/T-18 ledger posting in the same session/transaction (p3-ledger task-23's additive helper).
  The consumed quantity is `min(issued_qty, outstanding)` so an over-issue within tolerance consumes only the
  committed part instead of over-consuming. `work_order_component.qty_committed` is kept at the remaining
  outstanding quantity.
* Close (WIP residual or zero residual, and non-WIP) and void release all outstanding commitments via
  `PostingPort.release_commitment(id, reason=...)`. Terminal rows (`FULFILLED`/`RELEASED`) are skipped; the
  ledger treats re-release as an idempotent no-op. `work_order_component.qty_committed` is zeroed for the WO.
  `void_work_order` / `reopen_work_order` route handlers (legacy and `{id}` alias) now forward `reason`.
* Reopen of a CLOSED non-WIP WO re-raises commitments for the remaining component demand (target: "releases new
  commitments"); WIP closes remain terminal.
* Reconciliation formula is D-03's `qty_committed − qty_fulfilled − released_qty` over commitments with status
  `ACTIVE`/`PARTIALLY_FULFILLED`; terminal rows contribute zero. `inventory_balance.qty_committed` is derived
  by task-23's ledger code (not mutated here); tests assert it returns to 0. No direct ledger writes are made
  from manufacturing: all commitment operations go through `PostingPort`.
* Lookup is through `PostingPort.list_commitments(source_type="WORK_ORDER", external_ref=<wo>)` with a fallback
  over the WO's component ids for legacy rows without `external_ref` (pre-change rows).

### Generic `/wip-transactions` path

`post_wip_transaction` now applies the same side effects as the work-order actions so the generic path is a real
alternate path (and so a generic CLOSE after generic ISSUE/COMPLETION has a residual to write off):

* `ISSUE`: updates `work_order_component.qty_issued` (explicit `work_order_component_id` or item match, tolerance
  validated), moves RELEASED→IN_PROCESS, bumps `work_order_wip_balance` qty/value issued, consumes commitments,
  emits `wip.issued` + `component.consumed`.
* `COMPLETION`: output lines (`is_assembly_output = true`) increment `qty_built`/WIP completed qty+value and
  BUILT status when full; component lines are backflush consumption (qty issued, commitments consumed,
  `wip.backflushed` + `component.consumed`); emits `wip.completed` and `work_order.built` when BUILT.
* `CLOSE`: value-only T-19 path above, closing the WO, WIP balance and commitments.
* The generic path keeps its previous permissive behaviour for a WO in `PLANNED` (no state change), so existing
  route-surface tests remain valid; issued quantity is still projected onto the component.

### Events

Emitted in the caller's transaction via `app.core.outbox.emit` (`platform.outbox_event`), with the FS-09
contract names and payload key fields; validated against `app/contracts/manufacturing/events/*.schema.json` in
`test_wip_close_real_ledger.py` and `test_wip_close_c19.py`.

| Event | When |
|---|---|
| `work_order.created` | `create_work_order` (incl. mass-create) |
| `work_order.firmed` | `firm_work_order` |
| `work_order.released` | `release_work_order` (components + commitment refs) |
| `work_order.built` | T-15 assembly build linked to a WO reaching BUILT; T-18/backflush (work-order complete or generic) reaching BUILT |
| `work_order.closed` | any WO close (WIP T-19 with residual, zero-residual WIP, non-WIP status-only) |
| `work_order.voided` | `void_work_order` (`released_commitments` list) |
| `work_order.reopened` | `reopen_work_order` (non-WIP; reason forwarded) |
| `assembly.built` | T-15 `post_build` (`build_ref`, `cost_txn_ref`) |
| `assembly.unbuilt` | T-16 `post_unbuild` (components with dispositions, `variance_value`) |
| `assembly.unbuild.disposition.recorded` | T-16 when any line has non-default disposition / `is_used` / non-`ORIGINAL_COST` value policy |
| `component.consumed` | T-15 build, T-17 issue (action + generic), T-18 backflush (action + generic) |
| `wip.issued` | T-17 issue (work-order action and generic post) |
| `wip.completed` | T-18 completion (work-order action and generic post) |
| `wip.backflushed` | T-18 backflush, and explicit `backflush_work_order` (T-17 sub-effect) |
| `wip.closed` | T-19 posted (non-zero residual; both close paths) |
| `available_to_build.calculated` | pre-existing ATB path, unchanged |

**Target-only / not emitted by this workstream:** `work_order.rescheduled` (no reschedule command in the
manufacturing service), `operation.completed` (operation completion records exist but no event emitter),
`eco.implemented`, `scheduling.run.completed`, `manufacturing.compat.*`, `manufacturing.preferences.changed`.
T-15..T-19's required event names are all emitted.

### State machine deviation

`WORK_ORDER_TRANSITIONS["IN_PROCESS"]` now includes `CLOSED` (previously only `BUILT`, `RELEASED`, `VOID`).
`close_work_order` already admitted `IN_PROCESS`, and a partially issued/completed WIP WO can only be closed
from `IN_PROCESS`; without this edge its residual WIP value could never be written off through T-19. FS-09 §5 /
DATA-MODEL §19 list only `BUILT→CLOSED` and `RELEASED→CLOSED`; this is a documented Phase 3 deviation rather
than a model-doc edit (design docs were out of scope). Unit test covers the new edge.

## Files changed

* `app/modules/manufacturing/service.py` — T-19 value-only close (shared `_post_wip_close_transaction`), WO
  commitment consume/release/recommit helpers, generic WIP ISSUE/COMPLETION/CLOSE side effects, T-15..T-19 +
  lifecycle events, close/void/reopen/generic-path guards. New pure helpers `commitment_outstanding`,
  `wip_close_movement`.
* `app/modules/manufacturing/state_machines.py` — `IN_PROCESS→CLOSED` deviation.
* `app/modules/manufacturing/testing.py` — `FakePostingPort` now simulates commitment commit/list/consume/release
  (used by existing recording-port manufacturing tests).
* `app/api/routers/manufacturing/router.py` — forward `reason` on void/reopen (legacy + `{id}` alias). No route
  additions; request schemas unchanged.
* `app/tests/integration/manufacturing/test_wip_close_c19.py` — new: 8 recording-port C-19 tests (T-19 both
  paths, zero-residual, partial release/void, backflush, generic full path, reopen recommit, T-15/T-16 events).
* `app/tests/integration/manufacturing/test_wip_close_real_ledger.py` — new: 3 real-Postgres + real-`PostingPort`
  tests (T-19 ledger row/line, commitment/balance reconciliation, FS-09 event schema validation, generic close,
  partial close/void).
* `app/tests/invariants/test_wip_reconciliation.py` — residual expectation adjusted (see below) + zero-residual test.
* `app/tests/unit/manufacturing/test_manufacturing_pure.py` — unit tests for `wip_close_movement`,
  `commitment_outstanding`, `IN_PROCESS→CLOSED`.
* Not changed by this workstream: `app/modules/inventory_ledger/**` (task-23), counts/costing, contracts/design,
  migrations (`0037_transfer_stage_links` is task-23's), `inventory-data-model/phase3/DECISIONS.md`.

## Existing-test changes (honest note)

1. `app/tests/invariants/test_wip_reconciliation.py::test_wip_value_identity_and_close` previously issued 100,
   completed 40 + 60 (= 0 residual) and asserted the last fake posting was T-19. With T-19 value-only, a zero
   residual cannot post a ledger T-19 (non-zero value required), so the fixture now completes 40 + **30**
   (residual **30**) and asserts a T-19 with `qty = 0`, `value_base = 30`. Added
   `test_zero_residual_wip_close_is_status_only` (no T-19, commitments FULFILLED, WO closed). Docstring updated.
2. `app/tests/unit/manufacturing/test_manufacturing_pure.py`: added `IN_PROCESS→CLOSED` to the documented
   transitions list (documented deviation above) and two pure helper tests.
3. No other existing manufacturing expectations were changed. `test_manufacturing_flow.py` still closes with its
   previous fake fixture, whose accounting leaves a negative residual and therefore now posts a signed
   value-only T-19 (it never asserted T-19 contents); real-ledger tests use a realistic residual. The legacy
   `test_manufacturing_route_surface.py` generic ISSUE test still passes; generic post now also updates WIP
   projections/commitments/events.

## Disposable Postgres / evidence

* **Container:** `p3-mfg-pg` (`postgres:18.7-alpine`), host `127.0.0.1:55447` → container `5432`,
  DB `inventory_test`, user/password `inventory`/`inventory`. Only disposable local DB; no production DB;
  `inv-s0-gate` untouched. Removed after verification (`docker rm -f p3-mfg-pg`).
* **Migrations:** `ALEMBIC_DATABASE_URL=postgresql://inventory:inventory@127.0.0.1:55447/inventory_test
  python3 -m alembic -c alembic.ini upgrade head` → 0001..0036, then 0037 (p3-ledger's transfer stage links
  landed mid-session and was applied). No migration authored by this workstream.
* **Full manufacturing suite:**
  `ENV=test TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55447/inventory_test
  python3 -m pytest app/tests/unit/manufacturing app/tests/integration/manufacturing
  app/tests/invariants/test_wip_reconciliation.py -q`
  → **45 passed** (12 unit, 31 integration, 2 invariant; 8 + 3 new C-19 tests).
* **Real-ledger proof (new):** `test_wip_close_real_ledger.py` 3 passed:
  * T-19 row: `total_qty_base = 0`, `total_value_base = 60` (also 25 generic, 40 partial), `source_doc_type =
    WIP_TRANSACTION`, `source_doc_id = CLOSE wip transaction`; line `qty_base = 0`, `value_base = 60`,
    `movement_type = COST_ONLY`, `movement_direction = VALUE_ONLY`; no CLOSE `wip_transaction_line`.
  * Commitments from real `inventory_ledger.inventory_commitment`: `qty_committed = 20`, `qty_fulfilled = 20`,
    `released_qty = 0`, `status = FULFILLED`; `inventory_balance.qty_committed = 0`;
    `work_order_component.qty_committed = 0`; assembly on-hand stays 10 after value-only T-19.
  * Partial close: `qty_fulfilled = 8`, `released_qty = 12`, `status = RELEASED`; void: `released_qty = 20`.
  * Outbox contains `work_order.released`, `wip.issued`, `component.consumed`, `wip.completed`,
    `work_order.built`, `wip.closed`, `work_order.closed`, `inventory.value.posted` and validates each
    manufacturing event against its FS-09 schema.
* **Related checks:** `pytest app/tests/invariants/test_assembly_build_value.py
  app/tests/invariants/test_commitment_le_onhand.py app/tests/invariants/test_wip_reconciliation.py
  app/tests/invariants/test_qty_conservation.py app/tests/invariants/test_value_conservation.py
  app/tests/invariants/test_balance_equals_sum_lines.py` → 11 passed; manufacturing-adjacent invariants
  (`test_compat_rules`, `test_consigned_assembly_guard`, `test_mps_schedule_inputs`) + FS-09 contract tests
  passed. `python3 -m ruff check` on all changed files passes. `python3 -m app.contracts.manufacturing.build_from_app
  --check` exit 0. Full `app/tests/contracts` currently reports pre-existing failures unrelated to this workstream
  (`item_master` / `inventory_balances` builders and `deployment/runtime.openapi.json` staleness; other
  Phase 1/2/3 agents' uncommitted tree), not caused by manufacturing changes.

## Residual / known limitations (not claimed done)

1. **Zero-residual WIP close posts no T-19** (status-only; `work_order.closed` emitted, `wip.closed` not). This is
   required by ledger value-only non-zero-value validation; invariant wording "closes only through T-19" is true
   only for non-zero residual. Documented in the invariant module.
2. **No CLOSE `wip_transaction_line` row.** The `ck_wip_transaction_line_qty` (`qty > 0`) check was left intact
   (no migration in scope). If an audit line for CLOSE is desired, a follow-up migration should relax the check
   (e.g. allow qty 0 with value) and `_post_wip_close_transaction` should add a value-only line; today the header
   + ledger T-19 line are the audit record and `wip_transaction_line` keeps `qty > 0` unchanged.
3. **No separate production-variance document/costing entry**: `wip.closed.variance_ref` is the T-19 ledger
   transaction id; T-19 is value-only and the ledger skips costing for value-only types. WIP value true-up to a
   variance account is a costing/value-doc follow-up outside M-22.
4. **`wip.completed.variance`** is `0` unless the caller supplies `variance`; assembly/completion variance
   computation (standard/average) remains target-only.
5. **Reversal gaps:** reversing a T-19 does not reopen the WO/WIP balance or re-raise commitments; reversing a
   T-17/T-18 does not restore `qty_issued`/WIP balance/commitments. Pre-existing reversal gaps, not in M-22.
6. **Target-only events:** `work_order.rescheduled`, `operation.completed`, `eco.implemented`,
   `scheduling.run.completed`, `manufacturing.compat.*`, `manufacturing.preferences.changed` remain un-emitted
   (names in `facade.EVENT_TYPES`). T-15..T-19 names are emitted.
7. **Generic WIP ISSUE/COMPLETION on a PLANNED WO** still posts (pre-existing permissive behaviour) without
   moving the WO out of PLANNED; on RELEASED/IN_PROCESS it applies state transitions. `IN_PROCESS→CLOSED` is a
   documented deviation from the design state-machine list (see above), and design/model docs were not edited.
8. **WIP balance value entries are caller-supplied** (`value_issued` / `value_completed` payload or generic line
   `value_base`), while T-17/T-18 ledger line values come from the costing adapter; manufacturing does not
   reconcile those two value sources (pre-existing; costing task-24). C-19 only requires the T-19 residual value
   to equal `work_order_wip_balance.wip_value` at close.
9. **Idempotency:** document-level repeated issue/complete still creates new WIP transactions (existing
   behaviour); only ledger posting idempotency keys apply. Commitment consumption is per issue after posting and
   relies on the ledger's terminal-commitment guards.
10. **Verification environment:** tests ran on disposable local Postgres only (container `p3-mfg-pg`); not run on
    production data or a fresh full copy. No commit/push was made.
