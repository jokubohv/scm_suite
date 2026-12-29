# Phase 3 costing — canonical cost store, group average, value documents, methods & cost versions

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.
>
> **P4-1/0041 addendum (2026-12-25, task-43):** the `group_average_balance` mirror described below was
> removed by `0041_group_average_consolidation` (D-07 consolidation). The canonical group-average cost
> object remains the `(item, location_costing_group)` `item_cost` row; `GET /api/v1/group-average-balances`
> derives from it, `sync_group_average_balance` / `group_average_projection_drift` and the
> `group_average_drift_count` metric are removed, and C-10 gates the canonical group row directly. See
> [../phase4/coststore.md](../phase4/coststore.md).

**Owner:** `p3-costing` (task-24) · **Date:** 2026-12-24 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree · **No commit, no push, no production DB.**
**Authority:** `inventory-data-model/phase3/DECISIONS.md` (D-07/D-08, D-06, R-02, M-20/M-24), GAP-REMEDIATION-PLAN Phase 3
value documents / group average / standard cost versions + C-10/C-11/C-21, and NetSuite *Costing Methods* /
*Group Average Costing*. Deliberate repo constructs are labelled as extensions below.

**Write scope:** `app/modules/costing/**`, `app/api/routers/costing/**`, `app/api/schemas/costing.py`,
`app/modules/inventory_ledger/costing.py`, item-master costing-method enum (service/tables/schema fields),
costing/item-master tests, this file. **Not touched:** inventory_ledger service/documents/facade/tables
(p3-ledger), counts, manufacturing, procurement, contracts/OpenAPI, design, migrations, broad docs.

---

## 1. Decisions implemented

### D-07 / M-20 — canonical cost store and group average

| Store | Role after this work |
|---|---|
| `cost_ledger_entry` (+ `cost_layer` / `cost_layer_consumption`) | **Value facts** — append-only journal, unchanged writer (`CostingRepository.persist_value_result`). |
| `item_cost` | **Canonical per-item cost projection** for the cost object (one row per cost-object key). |
| `group_average_balance` | **Derived, materialised mirror** at `(item, location_costing_group)` grain only. Refreshed from the canonical group `item_cost` row in the same posting transaction; reads derive from `item_cost`; drift is counted. Never an independent source of truth. |

* **Group resolution is on the location, never the item.** `CostingRepository.group_for_location` joins
  `location_costing_group_member` → active `location_costing_group`. A location is in at most one group
  (`uq_group_member_location`). `LedgerCostingAdapter._cost_object` resolves the group for each movement.
* **Cost object grain (DM-COST-01):** a GROUP_AVERAGE item at a location in a group values on the canonical
  **group cost object** `(item, group)` — `item_cost.location_id IS NULL`, `location_costing_group_id = group`.
  All group locations share that one row, so the group average is the single cost shared by every location in
  the group and is not re-derived locally. A GROUP_AVERAGE item at a location with **no group falls back to
  Average** at `(item, location)` grain (`group_fallback_method`; row records effective method `AVERAGE`).
* **Arithmetic:** inbound at any group location adds `qty × unit_cost` to the group row; outbound at any group
  location consumes at `value_base / qty_on_hand` of the group row. Therefore
  `avg_cost = Σ value across group locations / Σ qty across group` and — as asserted in tests —
  `cost_ledger_entry` value/qty sums equal the group `item_cost` row, and ledger ON_HAND qty at the group's
  locations equals the group row qty.
* **In-transit (default excluded):** the adapter receives `qty_class` from `LedgerService.post` (p3-ledger
  change). An `IN_TRANSIT` leg at a group location is **not** added to the group average unless enabled; it is
  staged at a location-scoped cost object inside the group (`(item, location, group)`) and transferred into
  the group on receipt at the carried transfer cost. Inclusion is enabled by
  `location_costing_group.include_in_transit_value = true` **or** tenant setting
  `costing.group_average.include_in_transit = true` (read into `CostingSettings.group_average_include_in_transit`,
  default `False`).
* **Transfer value conservation:** paired outbound/inbound transfer legs in one posting transaction
  (T-09/T-10/T-11, bin/status moves, ownership moves) carry the outbound leg's unit cost to the inbound leg
  (`LedgerCostingAdapter._transfer_units`), so transfers do not re-estimate at last purchase price and do not
  post COGS. This is what makes the in-transit staging/receipt arithmetic value-neutral.
* **Group-average restrictions:** Inventory Adjustment Worksheets for a GROUP_AVERAGE item are rejected at
  posting in `LedgerCostingAdapter.value_line` (`WORKSHEET` movement) via `assert_group_worksheet_allowed` →
  ledger `COSTING_ERROR` 409, with no T-08 transaction written. Eligibility is otherwise bounded by the
  existing stockable-item gate (item master only creates `item_inventory` for stockable types); see residual 7.
* **One source of truth:** `group_average_balance` is read via derivation from `item_cost`
  (`list_group_average_balances`); `group_average_projection_drift()` compares the mirror with the canonical
  derivation; `/costs/reconciliation` now returns `group_average_drift_count` alongside the item-cost vs
  cost-ledger `drift_count`. C-10 assertion in `test_group_average.py` verifies zero drift.
* **Reconciliation adjustment:** `value_from_entries` excludes `COGS_ADJUST` and `VARIANCE` entries (COGS/GL
  only, by design they do not change the inventory value projection) so the canonical store reconciles.

### D-08 — one 7-value costing-method vocabulary (LOT / Lot Numbered)

* New `app/modules/costing/methods.py`: `CostingMethod` StrEnum with exactly **AVERAGE, FIFO, GROUP_AVERAGE,
  LIFO, LOT, SPECIFIC, STANDARD**; `LOT` carries the NetSuite display label **"Lot Numbered"**; `AVERAGE` is
  the default. `COSTING_METHOD_BY_LABEL` maps NetSuite labels to codes.
* One definition is imported by `costing/engine.py`, `costing/tables.py` (7-value CHECK), item-master
  validation (`ItemMasterService.normalise_costing_method`), the item-master CHECK metadata
  (`item_inventory_costing_method`), and both API DTO modules (`ItemInventoryOut`,
  `ItemInventorySettingsUpdate`, `ItemCostOut`, `CostLedgerEntryOut` now type `costing_method` as the enum).
* **Validation:** unknown methods are rejected with `COSTING_METHOD_INVALID`; lower-case `lot` is normalised
  to `LOT`; the check runs **before** the item row is inserted (no partially-created item). `AVERAGE` is the
  default for a stockable item with no inventory settings.
* **Immutable after save:** service guard `IMMUTABLE_FIELD` + D-22 DB trigger (unchanged); covered by tests.
* **Installed DB:** the 6→7-value CHECK replacement on an upgraded DB is p3-ledger's guarded drop/re-add in
  migration `0037_transfer_stage_links` (verified applied: `...ARRAY['AVERAGE','FIFO','LIFO','STANDARD',
  'GROUP_AVERAGE','SPECIFIC','LOT']`). Fresh DBs also compile the 7-value check from metadata; oracle test
  passes. I did not edit migrations.
* Negative-inventory fallback remains last purchase price in the engine (`_resolve_inbound_unit_cost`); `BLOCK`
  policy stays the stricter default. No change to that policy.
* LIFO's AU unavailability is documented by NetSuite but not enforced (no subsidiary/country dimension);
  recorded here, not claimed as parity.

### R-02 — value documents through the one posting service (T-24/T-25/T-26/T-27)

`LedgerService.post` (p3-ledger) now calls `LedgerCostingAdapter.record_value_document(...)` after the value-only
transaction/lines exist. `CostingService` posts the document's transaction via `PostingPort`/the ledger in the
**same session/transaction** and only then sets `POSTED`, `posted_transaction_id` and `document_number`; a
posting failure propagates and rolls back (no POSTED without txn; no txn without cost effect).

* **Revaluation (T-24):** `transition_revaluation("post")` builds one value-only movement per value-changing
  line (requires `location_id`; requires enough on-hand at the effective cost object — `REVALUATION_NO_ON_HAND`
  before anything is written), posts through `PostingPort.post_revaluation`, stamps
  `cost_revaluation_line.inventory_transaction_id`, then records POSTED. `REVALUE` cost entries are written by
  the hook; `item_cost.value_base/avg_cost` (and layers for layer methods) move to the new cost.
* **COGS adjustment (T-25):** `transition_cogs_adjustment("post")` resolves the line's `item_cost` location
  (location or first group member), posts `PostingPort.post_cogs_adjustment`, records `COGS_ADJUST` entries;
  the inventory value projection is intentionally unchanged.
* **Landed actual/estimated (T-26/T-27):** `transition_landed_cost("post")` now computes/persists allocations
  and posts the real T-26/T-27 itself from the allocations (one qty-0 line per receipt line, `LANDED` cost
  entries capitalised into `item_cost`). Source mapping (R-02): actual = **`VENDOR_BILL`** (`source_doc_id =
  vendor_bill_id`), estimated = **`ITEM_RECEIPT`** (`source_doc_id = item_receipt_id`); a direct document with
  no bridge source uses `LANDED_COST` / its own id. The idempotency keys are the same as procurement's bridge
  (`landed-cost:actual:{bill}:{doc}`, `landed-cost:estimated:{receipt}:{doc}`), so the existing procurement
  bridge's subsequent `PostingPort.post_landed_cost/post_estimated_landed_cost` call is a **replay** of the
  same transaction — one txn and one set of cost entries per landed document (verified: procurement bridge,
  true-up and bill-reversal suites pass).
* **Reversals:** `reverse` now posts a compensating value-only transaction through the same service
  (negated value deltas; `scope.reversal_transaction_id` for revaluations / event payload for COGS/landed).
  For a negative `REVALUE`/`LANDED` reversal when the cost object has no on-hand left (the physical reversal
  already removed the value at current average cost) the effect is recorded as a `COGS_ADJUST` value entry
  rather than driving `item_cost` negative at qty 0 (DM-COST-01/DB guard).
* **Hook coverage in the adapter:** `T-24→REVALUE`, `T-25→COGS_ADJUST`, `T-26/T-27→LANDED`, `T-19→COGS_ADJUST`
  (entry only, item_cost state owned by WIP), `T-28→VARIANCE` (no inventory effect). T-04/T-05/T-06 are not
  cost-journaled (AP/GL only; the adapter returns skipped). The hook is idempotent per transaction line
  (existing cost entries are skipped), so a replay never double-writes.
* **No fake POSTED:** a failed revaluation/COGS/landed post leaves the document in `APPROVED` with
  `posted_transaction_id` NULL and no T-24/T-25 transaction (tested). Partial unique indexes for posted links
  were already added by Phase 2 migrations 0033/0034.

### M-24 / C-21 — cost version activation & atomic supersede

`CostingService.activate_version` (all in the caller's transaction):

1. `pg_advisory_xact_lock` per tenant (`lock_cost_version_activation`) serialises activations, then the current
   ACTIVE version row(s) are locked (`lock_active_versions`) — two concurrent activations cannot leave two
   ACTIVE versions (C-21). No DB partial unique on ACTIVE is added (service + advisory lock rule; see residual 8).
2. Planned standards must be approved (`validate_version_activation`); an existing ACTIVE version is no longer
   an activation blocker — it is the supersede target.
3. Existing overlapping `standard_cost` windows for the planned (item, category) are closed the day before the
   new effective date (`close_standard_cost_window`; same-day prior rows become a one-day historical window so
   the non-overlap trigger accepts the new rows).
4. New `standard_cost` rows are created (`effective_from = activation day`, `effective_to = version.effective_to`).
5. Prior ACTIVE version(s) → `SUPERSEDED` (`version_transition`), new version → `ACTIVE` + `activated_at`.
6. **T-24 for on-hand:** for each planned item, the new standard unit cost = sum of the item's planned
   category standards; every `STANDARD`-method `item_cost` row with `qty_on_hand > 0` produces a
   `STANDARD_CHANGE` `cost_revaluation` line (`value_delta = qty × (new − old)`), which is created and posted
   through the normal revaluation flow (real T-24 + `REVALUE` entry; `item_cost` revalued). Non-STANDARD cost
   objects and zero-on-hand items are not revalued; if no line has a value change **no T-24 document is
   created**.
7. `standard_cost.revalued` is emitted with `scope = {items, effective_from, cost_version_id,
   superseded_version_ids, revaluation_id, revaluation_transaction_id}` (outbox; consumed by the relay).

State machine correction: `ACTIVE → SUPERSEDED` is now actually written; `validate_version_activation` no
longer raises `COST_VERSION_ACTIVE` (unit test updated accordingly).

---

## 2. Files

**Created**
| File | Purpose |
|---|---|
| `app/modules/costing/methods.py` | shared 7-value `CostingMethod` enum + labels/default (D-08) |
| `app/tests/integration/costing/test_group_average.py` | 5 tests: group arithmetic/sync/fallback/derived mirror/C-10 drift; in-transit default exclusion; configured inclusion (group flag + tenant setting); worksheet guard |
| `app/tests/integration/costing/test_value_documents.py` | 3 tests: failed post stays APPROVED (no txn/cost); revaluation + compensating T-24 reversal; COGS T-25 + reversal |
| `app/tests/integration/costing/test_cost_versions.py` | 2 tests: two-version atomic supersede + T-24 fixture; no-on-hand/non-STANDARD → no T-24 |
| `app/tests/integration/item_master/test_costing_methods.py` | 7 tests: 7 values/default/LOT/lower-case/invalid/immutable/DB trigger |

**Modified (mine)**
| File | Change |
|---|---|
| `app/modules/inventory_ledger/costing.py` | group resolution + in-transit staging + fallback; transfer-leg cost carry; worksheet guard; `qty_class` kwarg; `record_value_document` (T-19/24/25/26/27/28, idempotent, on-hand guards, COGS-only reversal-at-zero rule) |
| `app/modules/costing/repository.py` | `group_for_location`, group member ids, `sync_group_average_balance` (upsert mirror), derived `list_group_average_balances`, `group_average_projection_drift`, `lock_cost_version_activation`, `lock_active_versions`, status/location resolvers, `cost_object_on_hand`, `stamp_revaluation_lines`, standard-cost window update; `persist_value_result` refreshes the group mirror; reconciliation excludes COGS/VARIANCE entries |
| `app/modules/costing/service.py` | `activate_version` atomic supersede + T-24; revaluation/COGS/landed posting & reversal helpers; value-doc posting; reconciliation group drift; settings `group_average_include_in_transit` |
| `app/modules/costing/engine.py` | `COSTING_METHODS` from shared enum; `CostingSettings.group_average_include_in_transit`; `validate_version_activation` allows supersede |
| `app/modules/costing/tables.py` | `METHODS = COSTING_METHODS` (7-value CHECK source) |
| `app/modules/item_master/service.py` | shared enum validation + normalization + early validation; default `AVERAGE` |
| `app/modules/item_master/tables.py` | `item_inventory_costing_method` CHECK built from shared 7 values (installed swap in migration 0037, p3-ledger) |
| `app/api/schemas/costing.py`, `app/api/schemas/items.py` | `costing_method` typed as `CostingMethod` (enum surfaces; contract regeneration is lead-owned) |
| `app/tests/integration/costing/test_costing_api.py` | 3 old tests updated because old behaviour conflicts with R-02 (see §3) |
| `app/tests/unit/costing/test_costing_state_machines.py` | supersede no longer an activation conflict |
| `app/tests/integration/costing/conftest.py` | seeds a default inventory status for value-only postings |

**Not mine / coordinated:** `app/modules/inventory_ledger/service.py` (p3-ledger: `qty_class` kwarg + post-insert
`record_value_document` hook), `app/migrations/versions/0037_transfer_stage_links.py` (p3-ledger: LOT CHECK
swap), contracts/OpenAPI regeneration (lead), `inventory-data-model/phase2/expected-head-catalog.json` (already
contains the 7-value check; oracle passes).

---

## 3. Tests that had to change (old behaviour conflicted with the decisions)

* `test_revaluation_lifecycle` — previously posted a revaluation with **no location, no on-hand stock and no
  transaction** (status flip only). Now it seeds on-hand `item_cost`, passes `location_id`, and asserts a real
  T-24 (`total_value_base=10`), one `REVALUE` cost entry, `posted_transaction_id`, line link, and item cost
  50→60 / avg 5→6.
* `test_landed_cost_allocation_sums_to_line_amount` — direct landed post previously only flipped status and
  wrote allocations. Now receipt refs carry location/status, on-hand `item_cost` exists, and the test asserts
  the T-26 (`source_doc_type=LANDED_COST`, total 8), `LANDED` entries and capitalised values (10→12, 30→36).
* `test_cogs_adjustment_lifecycle` — now asserts T-25 transaction + `COGS_ADJUST` entry + unchanged inventory
  value (previously only status POSTED).
* `test_activation_requires_approved_planned_standards` (unit) — `active=[...]` now means "will be superseded",
  not a conflict.

No other existing test was weakened; `procurement` landed bridge/true-up/reversal tests pass unmodified.

---

## 4. Tests / evidence (disposable Postgres 17, container `inv-p3-costing-pg-082230`, port 55440, removed)

Container: `postgres:17-alpine`, `127.0.0.1:55440`, DB `inventory_cost`, user `inventory`, migrations
`alembic upgrade head` → **0037_transfer_stage_links**. No other container/DB/production was used or touched
(`inv-s0-gate` untouched). `TEST_DB_PROFILE=url`, `TEST_DATABASE_URL=postgresql+asyncpg://inventory:***@127.0.0.1:55440/inventory_cost`.

| Command (`-o addopts=''`) | Result |
|---|---|
| `pytest app/tests/integration/costing app/tests/integration/item_master app/tests/unit/costing app/tests/unit/item_master app/tests/invariants app/tests/integration/inventory_ledger/test_costing_adapter.py app/tests/integration/inventory_ledger/test_transfer_order_flow.py app/tests/integration/procurement/test_landed_cost_bridge.py app/tests/integration/procurement/test_landed_cost_true_up.py app/tests/integration/procurement/test_landed_cost_bill_reversal.py` | **246 passed, 1 skipped** (final combined run) |
| `pytest app/tests/integration/costing -q` | **30 passed** (5 group + 3 value docs + 2 cost versions + 9 API + 4 route surface + 2 landed variance + 2 posting port + existing) |
| `pytest app/tests/integration/item_master/test_costing_methods.py` | **7 passed** |
| `pytest app/tests/integration/item_master app/tests/invariants app/tests/unit/costing app/tests/unit/item_master` | **196 passed, 1 skipped** |
| `pytest app/tests/integration/procurement` | **30 passed** (includes landed bridge T-26 `VENDOR_BILL` / T-27 `ITEM_RECEIPT`, true-up T-06 and reversals) |
| `pytest app/tests/integration/manufacturing` | **31 passed** |
| `pytest app/tests/integration/inventory_ledger` | **36 passed, 1 failed** — the failure (`test_commit_mode_none_creates_no_reservation`, `aggregate_id='SO-NONE'` not a UUID in outbox) is p3-ledger's in-progress commitments work, unrelated to costing |
| `pytest app/tests/unit` | **879 passed, 1 skipped, 1 failed** — `app/tests/unit/tools/test_inventory_baseline.py::test_discover_repo_alembic_head_real_and_synthetic` still expects head `0036_`; p3-ledger's 0037 migration/test updates own this |
| `pytest app/tests/migrations/test_phase2_exit_gates.py::test_installed_oracle_and_metadata_reconciliation_on_fresh_head` | **1 passed** on a fresh temp DB (288 tables / 864 FKs / 48 costing partitions; 7-value item_inventory CHECK matches the expected catalog) |
| `pytest app/tests/migrations -q` (during p3-ledger's 0037 edits) | 11 failed / 69 passed — all head/0037-oracle expectations being updated by p3-ledger mid-run; not caused by costing files (oracle rerun above passes) |
| `pytest app/tests/integration/reporting app/tests/integration/platform_data` | 21 passed, 2 failed — one pre-existing outbox partition-boundary test in reporting; `test_platform_schema_live` still lists head `0036` (p3-ledger 0037). Neither is costing |
| `ruff check` on all changed/new files | **All checks passed** |

**Reconciliation checks exercised:** C-10 (item_cost = cost ledger facts; group row = ledger qty across group
locations; group mirror = canonical derivation; zero drift), C-11 (value docs POSTED ⇒ real T-24/T-25/T-26/T-27
txn with matching source doc; landed source `VENDOR_BILL`/`ITEM_RECEIPT`; one txn per doc via idempotency
replay; no POSTED on failed post), C-21 (exactly one ACTIVE version; atomic supersede; T-24 for on-hand; no T-24
when nothing on hand), plus D-07 group fallback/in-group arithmetic and the 7-value enum.

---

## 5. Residual / deliberate limits (not claimed as done)

1. **T-19 WIP close cost entry:** `record_value_document` records a qty-0 `COGS_ADJUST` value entry for T-19
   but does **not** change `item_cost` state; the WIP residual/true-up inventory-state semantics remain owned by
   p3-manufacturing (sign convention/item chosen there). To revisit in Phase 3 review with the manufacturing
   workstream; C-19 only requires the value-only T-19 transaction.
2. **T-28 drop-ship** is recorded as a `VARIANCE` value entry with no inventory effect. **T-04/T-05/T-06** are
   not cost-journaled (AP/GL only; adapter returns skipped).
3. **Reversal linkage:** compensating T-24/T-25/T-26/T-27 transactions are linked via
   `cost_revaluation.scope.reversal_transaction_id` / event payloads, not a dedicated column; the original
   `posted_transaction_id` is kept. A negative REVALUE/LANDED reversal at zero on-hand is recorded as a
   COGS-only entry (see §1 R-02).
4. **Landed post/bridge coupling:** `transition_landed_cost("post")` posts T-26/T-27 first using the same
   idempotency key the procurement bridge uses; the bridge's later call replays. If procurement changes its key
   format or stops calling `transition_landed_cost`, this must be revisited (procurement service is outside my
   write scope; current suites pass unmodified).
5. **Group membership / flag changes over time:** membership and `include_in_transit_value` are read at posting
   time; changing a group's membership or the in-transit flag does not migrate existing cost objects or
   reclassify previously staged in-transit rows. No historical group-average rebuild/recalc job is added.
6. **T-25 target grain:** `cogs_adjustment_line` has no lot/serial columns, so a COGS adjustment targets the
   location/group cost object derived from `item_cost_id`; lot/serial-specific cost objects cannot be selected
   by T-25. T-24 pricing on lot/serial cost objects is likewise location grain (item_cost has no status).
7. **Group-average eligibility** is bounded by the existing stockable-item `item_inventory` gate; no extra
   per-item-type (inventory vs assembly) matrix beyond that, and the worksheet ban is enforced at posting (not
   on worksheet creation). Group currency is not re-validated at posting.
8. **Cost-version effective dating:** activation uses the activation day as `standard_cost.effective_from`
   (`version.effective_from`/future dating is not used for the window), and old windows are closed the day
   before (same-day prior rows shifted to a one-day historical window). `standard_cost` rows are never deleted.
   Single-ACTIVE is enforced by advisory lock + row lock, not a DB partial unique index (residual 8; no
   migration edited).
9. **Scope items not done here:** `fiscal_period_id` on costing entries remains NULL (M-23 finance/ledger
   workstream); post-hoc recalculation/rebuild of group averages; contract/OpenAPI regeneration (lead);
   installed-DB upgrade of the item-master CHECK (p3-ledger 0037); broad docs/design updates.
10. **Schema enum change requires contract regeneration:** `item_master`/`costing` API schemas now emit the
    `CostingMethod` enum for `costing_method`; the lead should regenerate fragments/contracts (not done here).

## 6. Disposable DB cleanup

`docker rm -f inv-p3-costing-pg-082230` after the final test run; the container (and its `inventory_cost` /
temp oracle databases) is removed. No files/artefacts from the DB are required to reproduce: the tests create
their own fixtures through the rollback-isolated `db_session` and `seed_world`.
