# Phase 3 — exit gates, report-only exceptions and reconciliation runner (`task-34` + `task-36`)

> **HISTORICAL SNAPSHOT (head 0039, 2026-12-24) — superseded by [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and
> [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` (task-38/task-40).** Where this file differs
> from the closure: (1) `inventory_balance_lot.qty_committed`/`expiry_date` were **retired** (expiry is read from
> the lot master; lot committed is derived from active allocations) — C-05 no longer has unowned columns;
> (2) C-06 `policy_over_commitment` is now a **gate**, judged at the stock key against **total ON_HAND across
> aggregate+lot+serial rows** (review-14 B1), allowed only with a backordered commitment; over-commit without a
> backorder fails and samples are returned; (3) C-10 includes the owned `inventory_balance.value_base`
> projection; (4) C-20 includes `cost_variance.fiscal_period_id` (gated) and `cost_ledger_entry.period_shifted`;
> (5) C-11 expects **9** partial unique indexes (transfer_order posted link retired); (6) F1 C-02b covers
> zero-value physical lines; (7) the committed real-writer evidence is now
> `test_real_writer_gate_evidence.py` (WIP tenant full 22/22 + cost-version C-20/C-21),
> `test_real_writer_gate_matrix.py` (serial-only, lot, transfer-order, import tenants each 22/22) and
> `test_worker_reconcile_balances_evidence.py`; the ad-hoc smokes in §5.4 are historical.
>
> **FS-05 follow-up B addendum (2026-12-28, task-63):** C-10 `layer_projection_vs_item_cost` now
> distinguishes positive/zero positions (layers must equal `item_cost`) from underwater negative
> positions (`qty_on_hand < 0`: remaining layers must sum to 0 qty and 0 value; estimated negative
> `item_cost` values are not equated to layer sums). New additive metrics:
> `underwater_layer_method_item_costs` / `underwater_layer_mismatches`; covered by
> `app/tests/integration/phase3/test_c10_underwater.py`. Review 19 M2 is closed; no migration/head change.
>
> **P4-1/0041 addendum (2026-12-25, task-43):** `costing.group_average_balance` was removed (D-07
> consolidation into canonical `item_cost`). C-10 no longer has the `group_average_mirror_vs_canonical`
> component; it gates `group_average_canonical_cost` on the canonical `(item, group)` `item_cost` row
> (`avg_cost = value/qty`, 12 dp) plus the unchanged canonical item_cost/cost-ledger, group-qty-vs-ledger,
> layer and method-grain components. C-17 no longer audits the retired mirror status. The mirror text in
> the C-10 row below is historical (head 0039/0040); see [../phase4/coststore.md](../phase4/coststore.md).

**Date:** 2026-12-24 · **Base:** `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree · **Head:** `0039_serial_projection_writers` (39 revisions)
**Authority:** [`GAP-REMEDIATION-PLAN.md`](../GAP-REMEDIATION-PLAN.md) Revision 2 §2 (corrected C-01..C-21),
[`DECISIONS.md`](DECISIONS.md), reviews 11/11a/12, and the Phase 3 workstream handoffs: [`counts.md`](counts.md),
[`transfers-commitments.md`](transfers-commitments.md), [`costing.md`](costing.md), [`manufacturing.md`](manufacturing.md),
[`imports.md`](imports.md), [`fiscal-c02b.md`](fiscal-c02b.md), and p3-ledger's `0039_serial_projection_writers` +
`app/modules/traceability_numbered/serial_c08.py`.
**No commit / no push / no production DB.** Written and tested on a disposable PostgreSQL 17 container only.

This document records what the **read-only** Phase 3 check runner gates, what it reports but does not gate, the
explicit C-17 allowed state sets, the fixture/real-writer evidence, and the residual/interpretations. It is not a
claim of NetSuite parity and it does not close Phase 3 exit on its own.

---

## 1. Deliverables (write scope only)

| File | Purpose |
|---|---|
| [`tools/phase3_checks.py`](../../tools/phase3_checks.py) | Read-only runner for **all 22 checks C-01..C-21** (C-07/C-08/C-10/C-15/C-18/C-19/C-20/C-21 added in task-36; C-02b is now a gate for new rows with a report-only legacy-zero exception). `--json` / human output; `--checks`/`--exclude`/`--kind`/`--tenant`; `--output`; exit codes 0/1/2. |
| [`app/tests/unit/tools/test_phase3_checks.py`](../../app/tests/unit/tools/test_phase3_checks.py) | No-DB unit tests: registry/filters, read-only SQL guard, TO-line state classifier, C-17 allowed sets vs declared enums/state machines, C-14 expected FKs, partition parsing, C-02b cutoff parsing, report/human/exit-code behaviour. |
| [`app/tests/integration/phase3/`](../../app/tests/integration/phase3/) | Disposable-Postgres fixtures: `_helpers.py` (clean, costing, WIP fixtures + temp DB/run), `conftest.py`, `test_phase3_gates.py` (17 tests: positive + negative). |
| `inventory-data-model/phase3/gates.md` | This document. |

No runtime module, migration, ledger/counts/costing/manufacturing file or `tools/inventory_baseline.py` was edited.
`p3-ledger`'s concurrent 0039 serial writer/migration and fiscal/C-02b work were not touched; C-08 reuses the
p3-ledger helper read-only.

---

## 2. Runner usage, output and guarantees

```bash
# all 22 gates, JSON
python3 tools/phase3_checks.py --dsn postgresql://... --json

# selected checks, human PASS/FAIL/REPORT output
python3 tools/phase3_checks.py --dsn postgresql://... --checks C-07,C-08,C-18,C-19,C-20,C-21

# tenant-scoped run, excluding catalog-adjacent checks, atomic JSON report
python3 tools/phase3_checks.py --dsn ... --tenant <uuid> --exclude C-14,C-16 --output /tmp/audit.after.json

# legacy C-02b cutover override (default 2026-12-24T00:00:00Z)
PHASE3_C02B_LEGACY_CUTOFF=2026-12-24T00:00:00Z python3 tools/phase3_checks.py --dsn ... --checks C-02b
```

* **Checks / filters:** `--checks` and `--exclude` accept comma-separated ids (repeatable); ids are normalised
  (`c-4`, `4`, `C-02A` → `C-04`, `C-04`, `C-02a`). `--kind gate|report-only` filters by kind. `--list` prints the
  registry. `--tenant` restricts row checks to one tenant; partition coverage, expected-FK catalog checks and
  posting-link index checks are catalog facts and stay global. Catalog-only checks (C-14/C-16) still pass for a
  tenant with no rows; C-08/C-10/C-19/C-21 report zero-scope counts so a vacuous pass is visible.
* **Statuses:** each check is `PASS` or `FAIL` (gate) or `REPORT` (report-only). There are currently **no top-level
  report-only checks** — all 22 are gates. Report-only **components** inside gates remain: C-02b legacy-zero rows,
  C-04 unbinned remainder, C-13 zero-variance
  NULL-txn counts, C-15 null/blank document numbers, C-20 non-OPEN period references/cost-variance residual,
  C-21 unpublished events. `--kind report-only` therefore selects nothing (exit 2) until a report-only check is added.
* **Exit codes:** `0` — every selected gate PASSES; `1` — at least one selected gate FAILED; `2` — usage,
  connection, query, output, C-08-helper-unavailable or read-only-guarantee error.
* **Read-only guarantees:** connection startup sets `default_transaction_read_only=on`; all checks run in one
  `REPEATABLE READ READ ONLY` transaction; the runner refuses to continue unless `transaction_read_only` is observed
  as `on`; every SQL string passes `assert_read_only_sql` (single `SELECT`/`WITH`, no DML/DDL keywords outside
  literals). C-08's `C08_SQL` is checked by the same guard after `:tenant` → `$1`. No `INSERT/UPDATE/DELETE/DDL`.
* **Report JSON (`inventory-phase3-gates/1`):** `read_only`, `database`, `dsn_redacted`, `filters`, `summary`
  (`gates`, `gates_passed`, `gates_failed`, `gate_failures`, `gate_violations`, `report_only`,
  `report_only_findings`, `all_selected_gates_pass`), per-check `violations`/`findings`/`components`/`samples`, and
  a `not_evaluated` list (currently empty).
* **C-08 readiness:** C-08 loads
  `app/modules/traceability_numbered/serial_c08.py` (p3-ledger, requires `0039_serial_projection_writers`) and runs
  its `C08_SQL` + `_classify` on the runner's asyncpg connection, so rules cannot drift from the ledger test suite.
  If the helper/0039 is absent the runner exits 2 for C-08 rather than reporting a false PASS; keep C-08 out of the
  registry on a pre-0039 tree.

---

## 3. Check-by-check semantics

| ID | Kind | Rule as implemented | Report-only sub-metrics / notes |
|---|---|---|---|
| C-01 | gate | `inventory_transaction.total_qty_base/value_base` equals null-safe line sums per transaction; header with no lines is valid only at 0/0. | — |
| C-02a | gate | Every physical line (`qty_base <> 0`) has detail rows and `SUM(detail.qty_base) = line.qty_base`. A line with **no** detail row is a separately counted violation, not a silent fallback. Value-only lines excluded; no value comparison. | — |
| C-02b | **gate (new rows)** | Physical value-bearing lines created at/after the allocation cutover must have `SUM(detail.value_base) = line.value_base` (exact; residual on last detail). Value-only lines excluded. | `legacy_zero_detail_exception` (report-only): transaction `created_at` before the cutover, ≥1 detail row, all detail values 0. Default cutover `2026-12-24T00:00:00Z`, override `PHASE3_C02B_LEGACY_CUTOFF`. New all-zero allocation, partial/wrong allocation or a value-bearing line with no details FAILS. |
| C-03 | gate | Detail truth = `SUM(detail.qty_base)` joined to line for `qty_class`, detail status/ownership/lot/serial, physical lines only; compared to `inventory_balance.qty_on_hand` at the full key including `qty_class`, null-safe FULL JOIN. | — |
| C-04 | gate | (a) `inventory_balance_bin` = ON_HAND detail truth for `bin_id IS NOT NULL` at `(tenant,item,location,bin,status,ownership,lot,serial)`; (b) separately `SUM(bin) <= inventory_balance.qty_on_hand` per balance key on the ON_HAND row. IN_TRANSIT details excluded and counted. | `unbinned_remainder`: ON_HAND detail sum with `bin_id IS NULL` vs `balance.qty_on_hand − SUM(bin)`, report-only (`bin_required_on_txn` not enforced). |
| C-05 | gate | `inventory_balance_lot.qty_on_hand` = `inventory_balance.qty_on_hand` aggregated across **both `qty_class` (ON_HAND + IN_TRANSIT) and `serial_id`** at `(tenant,item,location,lot,status,ownership)`. Null-safe FULL JOIN. **0040: `qty_committed`/`expiry_date` columns retired** — expiry is read from the lot master (by-lot API/V-17); `lot_master_expiry_source` is a report-only metric. | in-transit/serial-grain counts report-only (metrics). |
| C-06 | gate | `balance.qty_committed` (ON_HAND aggregate row, lot/serial NULL) = `Σ GREATEST(qty_committed − qty_fulfilled − released_qty, 0)` over ACTIVE/PARTIALLY_FULFILLED commitments at `(tenant,item,location,status,ownership)`; `balance.qty_backordered` = `Σ commitment.qty_backordered` on the same rows; per-commitment bounds and status/quantity identity (ACTIVE/PARTIALLY_FULFILLED/FULFILLED/RELEASED derived as the writer does). **B1/0040:** `policy_over_commitment` is a **gate** comparing aggregate `qty_committed` with **total `SUM(qty_on_hand)` across aggregate+lot+serial ON_HAND rows at the stock key** (`key_onhand` CTE); **C-06 follow-up 2026-12-28:** over-commit requires `qty_committed > 0` (a negative underwater position with zero commitments is not over-commitment — previously `0 > negative on_hand` false-positived a clean WARN negative tenant); a key with positive commitments may be over-committed only with a backordered commitment (COMPLETE mode); over-commit without one fails with non-empty samples. | C-07 is separate. |
| C-07 | gate | Per commitment: active allocation sum (`released_at IS NULL`) <= outstanding (`GREATEST(qty_committed − qty_fulfilled − released_qty, 0)`); `qty_backordered = GREATEST(outstanding − active_allocated, 0)`; terminal commitments have no active allocations; allocation `qty > 0`; at most one active allocation per `serial_id`. | Metrics include `commitments_checked`, `allocation_rows`, `active_allocation_rows`, `active_allocated_qty` so a zero-row PASS is visibly vacuous. |
| C-08 | gate | Serial projections via p3-ledger helper: scope = serials with history or `state <> 'UNKNOWN'`; per-serial `SUM(inventory_balance.qty_on_hand)` across all balance rows `<= 1` and `>= 0`; latest positioning event (`event NOT IN ('COMMITTED','RELEASED')`, `occurred_at DESC, id DESC`) defines expected state/location/bin/status/ownership; expected state `FULFILLED` / `SCRAPPED` (event SCRAPPED or `to_location_id NULL`) / `COMMITTED` (active serial allocation) / `IN_TRANSIT` (positive IN_TRANSIT balance) / `AVAILABLE`; allocation-on-terminal/in-transit, COMMITTED-without-allocation, qty-vs-state and missing-positioning-history issues. | `scope_count` + per-issue counts reported. Reuses `serial_c08.py`; not replicated. |
| C-09 | gate | `inventory_in_transit` vs TO line (qty, ownership, D-02 holder, status RECEIVED iff qty 0, value 0 when qty 0, missing/orphan projection); ledger `IN_TRANSIT` balance at `(item,holder_location,lot)` vs projection; T-10/T-11 legs filtered by source line/item/qty_class/source location vs `qty_fulfilled`/`qty_received`; CLOSED/CANCELLED orders with in-transit qty. | `value_base`/expected receipt date ownership and C-18 stage-link authority not gated here. |
| C-10 | gate | D-07 cost: `item_cost` qty/value = `cost_ledger_entry` sums (all `qty_delta`; `value_delta` excluding `COGS_ADJUST`/`VARIANCE`); `group_average_balance` mirror = canonical `(item,group)` `item_cost` (qty/value/avg); group `item_cost.qty_on_hand` = Σ `inventory_balance.qty_on_hand` across the group's locations (ON_HAND only, or all qty_class when the group flag/tenant setting enables in-transit); FIFO/LIFO/SPECIFIC/LOT layer projection: at `qty_on_hand >= 0` remaining layers sum to `item_cost` `qty_on_hand/value_base`; at `qty_on_hand < 0` (underwater negative position, e.g. WARN-policy negative inventory) remaining layers must sum to 0 qty and 0 value — layer qty/value are never negative, any stranded layer qty or value fails, and estimated negative `item_cost` values are not equated to layer sums; non-layer cost objects have no OPEN layers; method/fallback grain (`GROUP_AVERAGE` → `(item, active group)` row with location NULL; outside any active group → `AVERAGE` at `(item, location)`; other methods keep item-master method and no group id). | Metrics include item costs/groups/layers checked; `layer_projection_vs_item_cost` reports `underwater_layer_method_item_costs` (layer-method `item_cost` rows with `qty_on_hand < 0`) and `underwater_layer_mismatches` (those failing the 0/0 layer rule), alongside `layer_sum_mismatches` (all layer-method violations, positive/zero and underwater) and `nonlayer_open_layers`; C-10 does not gate cost_variance/period; no gate that every activation must revalue. |
| C-11 | gate | For each family (ledger adjustment/worksheet/transfer/distribution, counts, costing cogs/landed/revaluation, consignment transfer, manufacturing WIP/build/unbuild): POSTED ⇒ real posted transaction; every non-null posted link resolves; transaction source doc matches the family; landed bridge allows VENDOR_BILL / ITEM_RECEIPT / LANDED_COST[_REVERSAL]; no transaction is linked by >1 document across all families; 10 expected partial UNIQUE indexes on `(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL` are installed. | — |
| C-12 | gate | POSTED import row → non-null `inventory_transaction_id` → real T-07 transaction with `import_batch_id` = row batch and source `INVENTORY_ADJUSTMENT`/row entity; linked adjustment POSTED, source IMPORT, linked back to row/batch/same transaction; non-POSTED rows carry no txn; every transaction with `import_batch_id` is referenced by a POSTED row of that batch; batch counts equal row-derived counts; POSTED/PARTIAL/FAILED shapes (validation-mix PARTIAL and posting-mix PARTIAL both legal); unsupported legacy types never with POSTED rows. | — |
| C-13 | gate | `line.snapshot_qty` = latest snapshot at the line position (max `snapshot_at`, id tiebreak); snapshot `uom_id` non-null and `qty_class='ON_HAND'`; POSTED count T-20 (OWNED)/T-23 (CONSIGNED) line sums per `(count,ownership,item,location,status,lot,serial)` = `Σ(counted_qty − snapshot_qty)`; no T-20/T-23 sourced to a non-POSTED count; POSTED count has lines and every line counted; NULL txn allowed only for zero variance (nonzero null txn fails). | Zero-variance NULL-txn counts reported as legal. Approval zero/negative guard is runtime-only. |
| C-14 | gate | Expected composite FKs: 43 model `migration_only_fks` + 33 `0035.NEW_FKS` + 0037 holder/stage-link (4) + 0038 `NEW_FKS` (4) + 25 key existing line/detail/count FK specs (19 new after dedupe) = **103** composite (+1 non-composite stage-link tenant FK); all installed and `convalidated`; tenant-aware `NOT EXISTS` orphan scan for every expected composite key. | — |
| C-15 | gate | `document_number`/`count_number` duplicates per tenant per table (all tables with such columns in inventory_ledger, counts, costing, consigned, manufacturing); canonical ownership `OWNED / CONSIGNED` on detail/balance/bin/lot/commitment/document-line/count rows; transaction-line ownership `OWNED / CONSIGNED / IN_TRANSIT` + qty_class `ON_HAND / IN_TRANSIT`, with `ownership='IN_TRANSIT' AND qty_class='IN_TRANSIT'` gated (legacy other IN_TRANSIT ownership reported); balance qty_class `ON_HAND / IN_TRANSIT`; snapshot qty_class `ON_HAND`; transfer-order/in-transit `in_transit_ownership` `EXW / DAP`. | `document_number_nulls_and_blanks` report-only (M-05 backfill not performed; null/blank not gated). Cross-table number reuse not gated. |
| C-16 | gate | **All six partitioned parents (P4-4a / 0043):** fixed minimum windows — `costing.cost_ledger_entry` 24 months 2026-01..2027-12, `costing.cost_layer_consumption` 24 months 2026-01..2027-12, `replenishment.demand_history` 24 months 2026-01..2027-12; anchored minimums — `traceability.serial_number_history` 6, `platform.audit_event` 4, `platform.outbox_event` 4 contiguous migration-anchored months; **1 DEFAULT partition each (6)**; fresh head **92 partitions** (72 fixed + 14 anchored + 6 DEFAULT); exact one-month bounds and contiguity; zero rows in any DEFAULT partition. Contiguous extensions beyond the minimums are accepted (minimum-coverage policy); gaps/overlaps/bad bounds/under-coverage/DEFAULT rows fail. | Row min/max and serial window current-month coverage report-only. |
| C-17 | gate | 35 explicit allowed state columns (counts, TO/TO-line fields, in-transit, adjustment/worksheet/distribution, import batch/row, commitment, costing docs/projections, manufacturing key states, consignment transfer) + writer-derived `transfer_order_line` state. Unknown/NULL values outside allowed set fail; known extension/declared-only states allowed. | — |
| C-18 | gate | M-14 stage links: every link resolves to T-10 (FULFILL)/T-11 (RECEIPT) with `source_doc_type='TRANSFER_ORDER'`, source order = link order, line_number/source_line_ref/order match the TO line, link qty = `qty_fulfilled` (FULFILL) or `qty_received` (RECEIPT); exactly one FULFILL link iff `qty_fulfilled > 0`, one RECEIPT link iff `qty_received > 0`; header FULFILLED/PARTIALLY_FULFILLED/PENDING and RECEIVED/PARTIALLY_RECEIVED/PENDING agree with per-line stages; the linked txn's ledger legs match the link qty at the D-02 holder/source/destination. | CLOSED/CANCELLED headers are not required to have a T-10 link; `transfer_order.posted_transaction_id` is not required (stage links are authority). Multiple T-11 receipts across lines are supported. |
| C-19 | gate | Every POSTED `CLOSE` wip transaction has a real T-19 (total qty 0, non-zero residual value, source `WIP_TRANSACTION`/close id); T-19 sourced to `WIP_TRANSACTION` resolves to a POSTED CLOSE; T-19 line is value-only (`qty_base=0`, value > 0, movement in value-only classes); POSTED ISSUE/COMPLETION have `wip_transaction_line`s and CLOSE is header-only; CLOSED WO with a wip_balance row has `wip_value=0` and balance CLOSED; per `work_order_component`, `qty_committed = Σ outstanding WORK_ORDER commitments` and every WO commitment references a component; terminal WOs (CLOSED/CANCELLED/VOID) have outstanding 0 and commitment status FULFILLED / RELEASED; required events present: `wip.issued` (ISSUE), `wip.completed` (COMPLETION), `wip.closed` (CLOSE), `work_order.released` (`released_at`), `work_order.built` (BUILT or CLOSED with `qty_built >= qty_ordered > 0`), `work_order.closed` (CLOSED), `assembly.built`/`assembly.unbuilt` (POSTED), `inventory.value.posted` (T-19 aggregate id). | Target-only events (reschedule/operation.completed/eco.implemented/scheduling.run.completed/compat) not required; zero-residual close is legal status-only; a zero-value T-19 is flagged; reversal/reopen gaps from review 11 not re-gated. |
| C-20 | gate | Every `inventory_transaction` has `fiscal_period_id` resolving to a period containing its effective `transaction_date`; `is_backdated`/`backdated_original_date`/`period_shifted` invariants (shift ⇒ backdated + original earlier; non-shifted backdated ⇒ original = transaction_date); every `cost_ledger_entry` has a period containing `effective_date` and matching its transaction's period; POSTED landed_cost has a period and posted transaction with the same period; AUTO-YYYY-MM periods are OPEN with exact month bounds/key; explicit (non-AUTO) periods per tenant do not overlap. | `non_open_period_refs`/`auto_period_refs` report-only (a posted row may reference a period finance closed later; posting-time OPEN is not inferable). `fiscal_residual_columns_report`: `cost_variance.fiscal_period_id` (procurement-owned) NULL count and unposted landed NULL period report-only. Legacy NULL periods are flagged, not backfilled. |
| C-21 | gate | At most one ACTIVE `cost_version` per tenant; if any SUPERSEDED exists exactly one ACTIVE; ACTIVE/SUPERSEDED have `activated_at`; `standard_cost` effective windows do not overlap per `(item,category)`; every STANDARD_CHANGE `cost_revaluation` is POSTED with a version, real T-24 sourced COST_REVALUATION/doc id, linked revaluation lines pointing at that transaction, a REVALUE cost entry and entry value sum = T-24 total value; one `standard_cost.revalued` outbox event per ACTIVE/SUPERSEDED version (aggregate_type `cost_version`, aggregate id = version id, payload data.cost_version_id when present). | `unpublished_events` report-only (relay timing). No gate that every activation produces T-24: no-change activation is legal and later on-hand/cost changes are legitimate; the chain is gated where a STANDARD_CHANGE doc exists. |

### 3.1 Specific interpretations (so a PASS is not over-read)

* **C-02b / legacy zeros:** the gate distinguishes legacy rows by **transaction `created_at`** relative to the
  allocation cutover, not by shape alone. The report-only legacy shape is: `created_at < cutoff`, at least one detail
  row, and every detail `value_base = 0` (line value-bearing). A post-cutover all-zero allocation, partial allocation
  or a value-bearing line with no details FAILS. Default cutover `2026-12-24T00:00:00Z` matches the repo change
  date; set `PHASE3_C02B_LEGACY_CUTOFF` to the real deployment cutover. Value-only lines (`qty_base=0`) are excluded
  (their value remains on the line). A legacy row is reported, never silently accepted as clean.
* **C-04 / C-05 / C-06:** unchanged from task-34: C-04 ON_HAND-only bin truth + `Σbin <= balance` (IN_TRANSIT
  excluded; unbinned remainder report-only; `bin_required_on_txn` unenforced), C-05 `qty_on_hand` across both
  qty_class and serial (lot `qty_committed`/expiry report-only), C-06 aggregate balance row at
  `ON_HAND`/lot NULL/serial NULL with status/quantity identity and backordered projection (policy over-commit
  report-only).
* **C-07:** the allocation writer is delivered; the gate checks active allocation sums vs outstanding, backorder
  formula, terminal no-active-allocation, qty > 0 and active-serial uniqueness. It does not re-derive allocation
  positions against on-hand availability (writer's `_free_positions` builds them) and does not gate `released_at`
  semantics beyond "released_at IS NULL = active"; zero-row allocation metrics are reported so an empty-table PASS
  is visibly vacuous.
* **C-08:** owned by p3-ledger (`0039_serial_projection_writers` + `serial_c08.py`); the runner imports the helper's
  SQL/classification rather than copying rules. Scope, positioning-event selection, removal→SCRAPPED with NULL
  to-*, IN_TRANSIT-from-balance and allocation-state rules are exactly the helper docstring's; serial state labels
  are repo-delivered, not a NetSuite parity claim. `serial.md` was not present in this tree at delivery; the
  helper docstring + p3-ledger tests are the rule source.
* **C-10 / D-07 grain and fallback:** the canonical per-item cost object is `item_cost` (group: `(item, group)` with
  `location_id NULL`); `group_average_balance` is only a materialised mirror of that row. A GROUP_AVERAGE item at a
  location in no active group falls back to AVERAGE at `(item, location)`; other methods keep the item-master method
  and no group id. Cost ledger value reconciliation excludes `COGS_ADJUST`/`VARIANCE` by design (COGS/GL-only
  entries do not change inventory value). Group qty reconciliation follows the group
  `include_in_transit_value` flag or tenant setting `costing.group_average.include_in_transit`; default excludes
  IN_TRANSIT. Layer-method sums and no-open-layers for non-layer methods are gated; for layer methods with
  `qty_on_hand >= 0`, remaining layers must equal `item_cost` qty/value; for underwater negative positions
  (`qty_on_hand < 0`), remaining layers must sum to 0 qty / 0 value (estimated negative `item_cost` values are
  not equated to layer sums; new metrics `underwater_layer_method_item_costs`/`underwater_layer_mismatches`);
  layer bounds/status consistency remain DB CHECKs. `item_cost` rows with no `item_inventory` row are skipped in the method/fallback check and
  counted in `item_costs_without_item_method`; a direct-seeded test `item_cost` without matching cost-ledger facts
  is legitimately flagged by the entries component (fixture bypass, not a writer path).
* **C-15:** document-number **duplicates** are gated; **null/blank** counts are report-only because M-05 backfill is
  not performed (the writer still permits nullable document numbers on unposted/legacy docs). Cross-table number
  reuse is not gated (per-document-type prefixes/sequences). Canonical ownership is the two-value `OWNED / CONSIGNED`
  model on canonical position/commitment/projection/document-line/count columns; the transaction-line CHECK still
  permits legacy `IN_TRANSIT` ownership, which is reported (not gated) unless combined with
  `qty_class='IN_TRANSIT'` (explicitly forbidden by the model and gated). Balance qty_class, snapshot ON_HAND and
  in-transit EXW/DAP ownership sets are audited.
* **C-18:** stage links are the M-14/D-09 provenance authority; `transfer_order.posted_transaction_id` has no writer
  and is not required (legacy column still participates in C-11 duplicate detection). The gate reconciles link
  resolution, line-stage presence, header states, and link→ledger legs; it does not require a T-10 for a CLOSED
  header beyond the per-line `qty_fulfilled>0` rule, and supports multiple T-11s per order across lines.
* **C-19:** the close chain, component/terminal commitments and delivered events are gated; zero-residual closes
  are legal status-only (no CLOSE wip transaction/T-19/`wip.closed`), while a POSTED CLOSE with zero value is
  flagged. Events are checked for the delivered writers; target-only events listed in `manufacturing.md` are not
  required. `wip_transaction_line` is required for POSTED ISSUE/COMPLETION and forbidden for POSTED CLOSE
  (header-only, per the M-22 handoff). The gate does not assert the T-19 residual equals a historical WIP value
  beyond being non-zero and linked; reversal/reopen gaps from review 11 residuals are not re-gated.
* **C-20:** the gate is final-row based: it cannot prove a period was OPEN at posting time. `non_open_period_refs`
  and `auto_period_refs` are reported, not gated; historical rows may reference a period finance closed later. AUTO
  `YYYY-MM` is the repo default-calendar extension and may coexist with later explicit periods. The explicit
  calendar must not overlap. `cost_ledger_entry` and POSTED `landed_cost` carry/agree with the period; DRAFT landed
  costs may have NULL period; `cost_variance.fiscal_period_id` remains procurement-owned and report-only. Legacy
  rows with NULL `fiscal_period_id` are flagged for rebuild/repair (append-only transactions cannot be backfilled).
  `period_shifted`/backdated flag rules follow R-06 as implemented in `fiscal-c02b.md`.
* **C-21:** one ACTIVE version per tenant is a service/advisory-lock rule (no DB partial unique on ACTIVE); the gate
  audits the post-condition. Standard windows are non-overlapping (trigger + service). Every STANDARD_CHANGE
  revaluation is POSTED and linked to T-24/lines/REVALUE entry with value agreement; every activated version has a
  `standard_cost.revalued` event. No gate requires a T-24 for every activation (no-change activation and
  post-activation on-hand/cost changes are legal); `unpublished_events` is report-only.
* **C-11/C-12/C-13/C-14/C-16/C-17** keep their task-34 semantics (see table); C-17's allowed state sets are in §4.
  Known extension/declared-only states (`CANCELLED` count, `PARTIALLY_RECEIVED` in-transit, count-line
  `RECOUNT_REQUIRED`/`APPROVED`/`REJECTED`, TO-line `CANCELLED_DRAFT`) remain legal. C-17 audits current rows only,
  not transition history.

---

## 4. C-17 allowed state sets (source of truth: `ALLOWED_STATES` in `tools/phase3_checks.py`)

35 state columns are audited. `extension` = known repo extension state, legal; `declared-only` = declared by the
state machine / tables / DB CHECK but not delivered by current writers (legal, not illegal). Any value outside the
allowed set (including NULL) is counted illegal.

| relation.column | allowed | basis |
|---|---|---|
| `counts.count_plan.status` | ACTIVE, PAUSED, ARCHIVED | engine-declared + writer |
| `counts.inventory_count.status` | DRAFT, OPEN, COUNTING, PENDING_REVIEW, APPROVED, REJECTED, POSTED, CANCELLED — **extension:** CANCELLED | engine-declared + writer |
| `counts.inventory_count_line.count_status` | PENDING, COUNTED, RECOUNT_REQUIRED, APPROVED, REJECTED — **declared-only:** RECOUNT_REQUIRED, APPROVED, REJECTED | engine-declared + writer |
| `inventory_ledger.transfer_order.status` | DRAFT, PENDING_APPROVAL, APPROVED, FULFILLED, CLOSED, CANCELLED | writer-delivered + CHECK |
| `inventory_ledger.transfer_order.fulfilment_status` | PENDING, PARTIALLY_FULFILLED, FULFILLED | writer-delivered + CHECK |
| `inventory_ledger.transfer_order.receipt_status` | PENDING, PARTIALLY_RECEIVED, RECEIVED, CLOSED | writer-delivered + CHECK |
| `inventory_ledger.inventory_in_transit.status` | IN_TRANSIT, PARTIALLY_RECEIVED, RECEIVED — **declared-only:** PARTIALLY_RECEIVED | declared + writer |
| `inventory_ledger.inventory_adjustment.status` | DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID | writer-delivered + CHECK |
| `inventory_ledger.inventory_worksheet.status` | DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID | writer-delivered + CHECK |
| `inventory_ledger.inventory_distribution.status` | DRAFT, APPROVED, POSTED, REVERSED | writer-delivered + CHECK |
| `inventory_ledger.import_batch.status` | UPLOADED, VALIDATING, VALIDATED, POSTING, POSTED, PARTIAL, FAILED | writer-delivered + CHECK |
| `inventory_ledger.import_batch_row.status` | PENDING, VALID, INVALID, POSTED, FAILED | writer-delivered + CHECK |
| `inventory_ledger.inventory_commitment.status` | ACTIVE, PARTIALLY_FULFILLED, FULFILLED, RELEASED | writer-delivered + CHECK |
| `costing.item_cost.status` | CURRENT, PENDING_RECALC, UNDERWATER | writer-delivered + CHECK |
| `costing.cost_layer.status` | OPEN, EXHAUSTED, REVALUED | writer-delivered + CHECK |
| `costing.cost_variance.status` | OPEN, CLOSED | writer-delivered + CHECK |
| `costing.cogs_adjustment.status` | DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED | writer-delivered + CHECK |
| `costing.landed_cost.status` | DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID | writer-delivered + CHECK |
| `costing.cost_version.status` | PLANNED, ACTIVE, SUPERSEDED | writer-delivered + CHECK |
| `costing.cost_rollup_run.status` | QUEUED, RUNNING, SUCCEEDED, FAILED | writer-delivered + CHECK |
| `costing.cost_revaluation.status` | DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID | writer-delivered + CHECK |
| `costing.location_costing_group.status` | ACTIVE, BALANCING, INACTIVE | writer-delivered + CHECK |
| `costing.group_average_balance.status` | CURRENT, BALANCING, UNDERWATER | writer-delivered + CHECK |
| `manufacturing.work_order.status` | PLANNED, FIRM_PLANNED, RELEASED, IN_PROCESS, BUILT, CLOSED, CANCELLED, VOID | engine-declared + writer + CHECK |
| `manufacturing.work_order_line.status` | PLANNED, RELEASED, IN_PROCESS, BUILT, CLOSED, CANCELLED | declared + writer + CHECK |
| `manufacturing.work_order_operation.status` | PENDING, IN_PROGRESS, COMPLETED, CANCELLED | declared + writer + CHECK |
| `manufacturing.wip_transaction.status` | DRAFT, POSTED, REVERSED, VOID | engine-declared + writer + CHECK |
| `manufacturing.assembly_build.status` | DRAFT, POSTED, REVERSED, VOID | engine-declared + writer + CHECK |
| `manufacturing.assembly_unbuild.status` | DRAFT, POSTED, REVERSED, VOID | engine-declared + writer + CHECK |
| `manufacturing.outsourced_operation.status` | PLANNED, ORDERED, IN_PROCESS, RECEIVED, CLOSED, CANCELLED | engine-declared + writer + CHECK |
| `manufacturing.eco.status` | DRAFT, PENDING_APPROVAL, APPROVED, IMPLEMENTED, CANCELLED | engine-declared + writer + CHECK |
| `manufacturing.eco_line.status` | PROPOSED, APPROVED, REJECTED, APPLIED | declared + writer + CHECK |
| `manufacturing.scheduling_run.status` | QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED | engine-declared + writer + CHECK |
| `manufacturing.work_order_wip_balance.status` | OPEN, CLOSED, BALANCING | declared + writer + CHECK |
| `consigned.consignment_ownership_transfer.status` | DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID | writer-delivered + CHECK |

**Known extension/declared-only states that are explicitly legal (not illegal):**

* `counts.inventory_count.status = CANCELLED` — repo extension for internal stale-DRAFT cleanup only (D-12); not a
  public NetSuite-like cancel endpoint.
* `counts.inventory_count_line.count_status` `RECOUNT_REQUIRED`, `APPROVED`, `REJECTED` — declared in
  `LINE_TRANSITIONS`/`LINE_STATUSES`; the current service writes `COUNTED` (PENDING default).
* `inventory_ledger.inventory_in_transit.status = PARTIALLY_RECEIVED` — declared in the CHECK but unreachable under
  whole-line D-04 processing.
* `transfer_order_line` derived `CANCELLED_DRAFT` — draft-cancelled order (`is_closed=true`, no qty movement).

**Derived `transfer_order_line` states** (no status column; classified from
`qty_requested/qty_fulfilled/qty_received/qty_closed/is_closed` by `classify_transfer_line_state`):

| state | condition |
|---|---|
| `OPEN` | fulfilled 0, received 0, closed_qty 0, `is_closed=false` |
| `CANCELLED_DRAFT` (extension) | same as OPEN but `is_closed=true` (draft cancel) |
| `IN_TRANSIT` | fulfilled = requested, received 0, closed_qty 0, `is_closed=false` |
| `RECEIVED_OPEN` | fulfilled = received = requested, closed_qty 0, `is_closed=false` |
| `RECEIVED_CLOSED` | fulfilled = received = requested, closed_qty 0, `is_closed=true` |
| `SHORT_CLOSED` | fulfilled 0, received 0, closed_qty = requested, `is_closed=true` |

Any other combination (e.g. in-transit yet `is_closed=true`, partial short-close) is `ILLEGAL`. Unit tests tie
these sets to `counts.tables`, `costing.tables`, `manufacturing.tables`, and `manufacturing.state_machines` so the
registry cannot silently drift from the declared enums/transitions.

**No NetSuite parity claim:** the table above is the repo's internal allowed set. Deliberate extensions/deviations
(`CANCELLED`, allocation constructs, one T-20 signed-lines shape, whole-line TO, etc.) are labelled as such in
`DECISIONS.md`; this runner only audits repo rows against repo writers/state machines.

---

## 5. Fixture tests and evidence

### 5.1 Environment

* Disposable container **`p3-gates-pg`**: `postgres:17-alpine`, host `127.0.0.1:55449`, DB `inventory_test`
  (`POSTGRES_USER=inventory`, `POSTGRES_PASSWORD=inventory`). `inv-s0-gate` and production DBs were never touched.
* Migrated with `alembic -c alembic.ini upgrade head` → **`0039_serial_projection_writers`** (migration adds
  `0039`; C-08 helper requires it). Container removed after the final run.
* The integration test module creates/drops its own throwaway database on that server (`inv_p3_gates_*`) and skips
  gracefully without `PHASE3_CHECKS_TEST_DSN` / `TEST_DATABASE_URL` / `DATABASE_URL`.

### 5.2 Commands and results (final runs)

| Command | Result |
|---|---|
| `docker run -d --name p3-gates-pg -e POSTGRES_USER=inventory -e POSTGRES_PASSWORD=inventory -e POSTGRES_DB=inventory_test -p 127.0.0.1:55449:5432 postgres:17-alpine` | container ready (`pg_isready`) |
| `DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55449/inventory_test python3 -m alembic -c alembic.ini upgrade head` | exit 0, head `0039_serial_projection_writers` |
| `TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55449/inventory_test PHASE3_CHECKS_TEST_DSN=postgresql://inventory:inventory@127.0.0.1:55449/inventory_test python3 -m pytest app/tests/integration/phase3 -v -n 0` | **17 passed in 19.06s** |
| `python3 -m pytest app/tests/unit/tools/test_phase3_checks.py -n 0 --tb=short` | **9 passed in 0.34s** |
| `python3 -m pytest app/tests/unit/tools -n 0 --tb=short` (new + existing tool tests) | **102 passed, 5 skipped in 0.64s** |
| `python3 -m ruff check tools/phase3_checks.py app/tests/unit/tools/test_phase3_checks.py app/tests/integration/phase3` | **All checks passed** |
| `python3 tools/phase3_checks.py --dsn ... --tenant 00000000-0000-0000-0000-0000000000ff --json` (empty tenant; catalog checks global) | exit 0; **22/22 gates PASS**, `report_only=0`, `not_evaluated=[]`, `read_only=on` |

### 5.3 Integration fixture matrix (`app/tests/integration/phase3/test_phase3_gates.py`, 17 tests)

Fixtures (all in `_helpers.py`, disposable DB only):
* **clean** (`seed_clean_fixture`): ledger receipts/ADJUSTMENT/import/TO/count chain with allocated detail values,
  lot/serial/bin truth, IN_TRANSIT + serial-grain lot balance, DAP stage link, 4 commitments with allocation rows,
  POSTED import chain, two counts (T-20 + zero-variance NULL txn), AUTO-2028-02 period on every transaction, an
  in-scope serial with a RECEIVED positioning event. **22/22 gates PASS**.
* **costing** (`seed_costing_fixture`): group-average cost object (30 qty/210 value over two group locations) with
  mirror and cost-ledger facts; fallback AVERAGE at a non-group location; FIFO cost object + open layer; STANDARD
  cost object with two versions (SUPERSEDED/ACTIVE), overlapping-free standard windows, STANDARD_CHANGE T-24 +
  REVALUE entry + revaluation lines + `standard_cost.revalued` events; AUTO-2026-12; a POSTED landed cost with a
  T-26 carrying the same period. C-10/C-20/C-21 pass with non-zero counts (4 item_cost rows, 1 group, 6 cost entries,
  2 versions, 1 STANDARD_CHANGE reval, 2 events).
* **WIP** (`seed_wip_fixture`): closed WIP work order (10 built), component commitment FULFILLED with component
  qty_committed 0, T-01 receipt + T-17 issue + T-18 completion + T-19 value-only close (qty 0 / value 60), POSTED
  ISSUE/COMPLETION/CLOSE wip transactions (CLOSE header-only), CLOSED wip balance 0, and the 7 required events.
  C-19 (+C-20/C-11/C-15/C-02b) pass with non-zero counts (1 close, 3 wip txns, 1 component, 1 terminal commitment,
  7 events).

| Test | Assertion |
|---|---|
| `test_clean_fixture_all_gates_pass` | 22/22 gates PASS; C-02b new-row component 0 + legacy 0; C-04 IN_TRANSIT exclusion + unbinned report-only; C-05 unowned report-only; C-06 policy gate (over-commit without backorder fails; backorder allowed; over-commit requires qty_committed > 0); C-07 4 commitments/3 allocation rows/active qty 6; C-08 scope 1, issue_kinds 0; C-09 projection/ledger/T-10 legs; C-11 indexes; C-12 import chain; C-13 zero-variance NULL txn; C-14/C-16 structure 92 partitions (6 parents, 6 DEFAULT); C-15 duplicates/ownership/qty_class; C-17 extension/declared states + IN_TRANSIT derived line; C-18 one FULFILL link/legs; C-20 all 5 txns AUTO-2028-02; C-10/C-21 zero-scope on base tenant; human `[PASS]` output, no `[REPORT]`. |
| `test_cli_filters_and_output_file` | `--checks c-4,5,C-17`, `--exclude`, `--output` write/parse, filter ordering. |
| `test_bin_mismatch_detected` | Clean C-04 PASS; B1 set to 4 vs detail truth 3 → exit 1, `bin_vs_detail` 1 with sample; `SUM(bin) <= balance` still 0 and unbinned report-only is not the gate reason. |
| `test_lot_mismatch_detected_and_lot_committed_not_gated` | Lot `qty_committed=5`/`expiry_date` change still C-05 PASS (report metrics 1/1); then `qty_on_hand=99` → exit 1, mismatched lot row + sample. |
| `test_illegal_state_detected_extension_states_allowed` | CANCELLED count + in-transit PARTIALLY_RECEIVED still C-17 PASS; TO line `is_closed=true` while in transit (DB CHECKs allow, no writer reaches it) → exit 1, derived `ILLEGAL` with line sample. |
| `test_targeted_corruptions_fail_each_other_gate` | For C-01, C-02a, C-03, C-06, C-09, C-11, C-12, C-13: clean PASS then one deliberate corruption → exit 1 with a gating component. |
| `test_c02b_new_row_gate_and_legacy_zero_exception` | Clean/new allocated rows PASS; pre-cutover all-zero row (created_at 2026-12-23) → PASS with legacy exception 1 / gap 50; a new wrong non-zero detail → FAIL and legacy still 1; a new all-zero row (default created_at) → FAIL with legacy 0. |
| `test_allocation_mismatch_detected` | Clean C-07 PASS; c1 active allocation 3→5 while outstanding 4 → FAIL `over_allocated=1` + sample. |
| `test_costing_fixture_c10_c20_c21_positive` | C-10/C-20/C-21 PASS with non-zero metrics (4 cost objects, 1 group, 6 cost entries, 2 versions, 1 reval chain, 2 events, landed posted 1). |
| `test_c10_group_mirror_drift_detected` | Mirror qty 30→31 → C-10 FAIL `drift_rows=1` with sample. |
| `test_c21_active_version_identity_and_missing_event_detected` | ACTIVE version `activated_at=NULL` → C-21 FAIL; inserted SUPERSEDED version without event → C-21 FAIL missing `standard_cost.revalued`. |
| `test_c20_period_bound_and_cost_period_negatives` | Clean C-20 PASS; AUTO-2028-02 end_date shortened → 5 transactions outside period FAIL; costing period start moved past effective date → cost entries outside period FAIL. |
| `test_c15_identity_negative_and_report_only_doc_nulls` | Balance ownership set IN_TRANSIT → C-15 FAIL canonical ownership; line ownership IN_TRANSIT + qty_class IN_TRANSIT → FAIL overlap; NULL document_number TO → C-15 PASS with report-only null count (no duplicate). |
| `test_c18_stage_link_negative` | Stage link qty 3→2 → C-18 FAIL `qty_vs_stage_mismatch=1`, `fulfil_leg_mismatch=1`. |
| `test_wip_fixture_c19_positive` | C-19 (+C-20/C-11/C-15/C-02b) PASS; 1 close T-19, 3 wip txns, 1 component, 1 terminal commitment, 7 events. |
| `test_c19_residual_commitment_and_event_negatives` | Closed WO wip_value 5/OPEN → residual FAIL; commitment qty_fulfilled 19 → terminal/component outstanding FAIL; omitted `wip.closed` event → event FAIL with aggregate id. |
| `test_c08_serial_projection_negative` | Clean C-08 PASS scope 1; inserted in-scope serial with current_bin_id bin1 vs history to_bin_id bin2 → C-08 FAIL `bin_mismatch=1`; inserted COMMITTED serial without active allocation → `committed_without_active_allocation=1` + `state_mismatch=1`. (`serial_number` is trigger-protected, so inconsistent serials are inserted directly; no runtime update.) |

### 5.4 Supplementary real-writer smokes (ad-hoc, not committed; same disposable DB)

These were scratch scripts (removed) that drove **real service/API writers**, committed one tenant, then ran all
22 gates for that tenant. They are extra evidence outside the committed fixture tests:

* **Ledger/TO/commitments:** DAP TO fulfil/receive/close + EXW in-transit + receipts + ACTIVE/PARTIALLY_FULFILLED/
  FULFILLED/RELEASED/COMPLETE-backorder commitments → **22/22 gates PASS**. Validates C-07/C-18/C-20/C-15 against
  real writer rows.
* **Manufacturing/WIP:** release → issue → complete → close on the real ledger path (T-15..T-19, component
  commitments, events) → **22/22 gates PASS**. Validates C-19 and its event/commitment chain on real writer rows.
* **Group-average costing:** real `PostingPort` receipts into two group locations (10@5 + 20@8) → **22/22 gates
  PASS**, C-10 non-vacuous (1 item_cost, 1 group, ledger 210/30, mirror 30/210/7).
* **Cost-version activation:** real v1 (5) → v2 (6) activation with on-hand STANDARD stock, atomic supersede and
  T-24 → **C-20 and C-21 PASS** (2 versions, 1 STANDARD_CHANGE reval, T-24 links, 2 events). A full 22-gate run on
  that scratch fixture flagged only **C-10**, because the test helper `_seed_on_hand` inserts `item_cost` (qty 10 /
  value 50) directly without cost-ledger IN entries, so `item_cost(60) != REVALUE entries(10)`. That is a
  fixture-bypass shape, not a writer path: the real group-average PostingPort flow passes C-10. No writer bug was
  reported by these smokes.
* **C-08:** real path evidence is p3-ledger's `test_serial_projection_writers.py`; this runner invokes the same
  helper SQL/classification, and the clean fixture + inserted-inconsistency negative tests exercise it.

---

## 6. Residual / interpretations / what is NOT claimed

1. **Not a Phase 3 exit sign-off.** The runner now covers all 22 checks C-01..C-21, but exit also requires the
   legacy repair/rebuild/full-copy evidence, posted-immutability decision, C-08/C-19 residuals and independent
   review. C-02b is a gate for new rows with a documented legacy-zero exception, not a claim that legacy zeros were
   backfilled.
2. **No production / full-copy run; no commit/push.** Evidence is a fresh disposable Postgres 17 database (head
   `0039_serial_projection_writers`) and deterministic fixtures + scratch real-writer smokes. `inv-s0-gate` and
   production were never touched.
3. **C-02b:** legacy zeros are distinguished by transaction `created_at` vs `PHASE3_C02B_LEGACY_CUTOFF` (default
   `2026-12-24T00:00:00Z`); the cutoff must be set to the real deployment cutover on a copied database. Legacy
   all-zero rows are reported, not gated; a post-cutover all-zero allocation FAILS. Value-only lines are excluded.
   On a fresh rebuild the legacy count should be 0.
4. **C-04/C-05/C-06 residuals (superseded by 0040 — kept for history):** unbinned remainder report-only
   (`bin_required_on_txn` unenforced); lot `qty_committed`/expiry were retired/derived in 0040; C-06 policy
   over-commit is now a **key-level gate** (allowed with a backordered commitment; review-14 B1);
   C-07 separate; C-04 IN_TRANSIT excluded from bin truth.
5. **C-07:** allocation sums/backorder/serial uniqueness only; does not re-derive allocation positions against
   on-hand or audit `released_at` beyond active/released; empty-table allocation metrics make vacuity visible.
6. **C-08:** depends on p3-ledger's `0039_serial_projection_writers` + `serial_c08.py`; rules/scope are the
   helper's (documented in its docstring; `serial.md` was not yet present at delivery). It is a repo-state audit,
   not NetSuite parity. The runner exits 2 for C-08 if the helper/0039 is absent rather than reporting a false PASS.
7. **C-10:** canonical `item_cost` vs cost-ledger facts, group mirror, group qty across group locations, layer sums
   and method/fallback grain. It does not gate `cost_variance`/period or in-transit policy correctness beyond the
   configured inclusion; `COGS_ADJUST`/`VARIANCE` are excluded from inventory value by design. A directly-seeded
   `item_cost` without cost entries is flagged (fixture bypass; real posting paths reconcile).
8. **C-15:** M-05 document-number backfill is not performed — null/blank numbers are report-only; duplicates are
   gated; cross-table number reuse is not. Legacy transaction-line `ownership='IN_TRANSIT'` alone is reported, the
   forbidden `ownership='IN_TRANSIT' + qty_class='IN_TRANSIT'` combination is gated; canonical ownership is
   `OWNED / CONSIGNED` on the audited position/projection/commitment/document-line/count columns.
9. **C-18:** stage links are the authority; `transfer_order.posted_transaction_id` remains writerless and is
   excluded from required links (still in C-11 duplicate detection). CLOSED/CANCELLED headers are not required to
   have a T-10 beyond per-line fulfilled/links; multiple T-11s per order across lines are supported.
10. **C-19:** delivered events are required (T-15..T-19 + close/lifecycle); target-only events
    (`work_order.rescheduled`, `operation.completed`, `eco.implemented`, `scheduling.run.completed`, compat) are not.
    Zero-residual close is legal status-only; a zero-value T-19 is flagged; T-19 residual is checked as non-zero/
    linked/value-only, not compared to a historical WIP value; reversal/reopen gaps from review 11 are not re-gated.
    CLOSE is header-only; ISSUE/COMPLETION require `wip_transaction_line`s.
11. **C-20:** final-row audit only; `non_open_period_refs` and `auto_period_refs` are report-only (posting-time
    OPEN cannot be inferred; finance may close a period after posting). AUTO-YYYY-MM is the repo default-calendar
    extension; explicit-period overlap is gated; `cost_variance.fiscal_period_id` remains procurement-owned
    report-only; DRAFT landed costs may be NULL; legacy NULL period rows are flagged for rebuild/repair. Reversed/
    shifted/backdated flag rules follow R-06 as implemented in `fiscal-c02b.md`.
12. **C-21:** one ACTIVE version is a service/advisory-lock rule (no DB partial unique); standard windows are
    trigger+service enforced; STANDARD_CHANGE T-24 chain and `standard_cost.revalued` events are gated where
    present/activated; no gate that every activation requires a T-24 (no-change activation / post-activation
    on-hand changes are legal); `unpublished_events` is report-only.
13. **C-11/C-12/C-13/C-14/C-16/C-17 residuals carried from task-34:** C-11 posting-link/source/index rules not full
    line/amount reconciliation (TO legacy link excluded; zero-variance count NULL; landed bridge source mapping);
    C-12 accepts both delivered PARTIAL shapes and only fails unsupported legacy types with POSTED rows; C-13
    approval guard is runtime-only, historical NULL snapshot dims flagged, bin not in variance key, snapshot
    revision is `snapshot_at`-based; C-14 expected FK list must be extended for new FK migrations (it is not an
    exhaustive catalog diff); C-16 now covers all 6 partitioned parents under a minimum-coverage + contiguous-extension
    policy (0043; fresh 92 partitions; extension runbook in partition-volume §9), serial current-month coverage
    report-only, DEFAULT rows gate; C-17 current rows only, no transition-history
    audit, repo allowed sets not NetSuite parity.
14. **Concurrency note:** p3-ledger delivered `0039_serial_projection_writers` + `serial_c08.py` while task-36 ran;
    C-08 was kept in `not_evaluated` until those were present, then wired to the helper. `not_evaluated` is now
    empty. No runtime files were edited by this task; if the helper changes, re-run the C-08 tests and all 22 gates.
15. **No writer bug reported.** One real-writer C-10 flag in the cost-version scratch smoke traced to the costing
    test helper directly seeding `item_cost` without cost-ledger entries (fixture bypass), not a writer defect; the
    real group-average posting flow passes all 22 gates.
