# Phase 4 P4-2 — D-13 reporting slice 1: typed Stock Ledger rows + NetSuite-shaped period summary

**Owner:** `p4-reporting` (task-44) · **Date:** 2026-12-25 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–3 tree; head `0040_phase3_closure` (P4-1 later moved the
head to `0041_group_average_consolidation`; this slice has **no migration** and was re-verified at 0041).
**Authority:** [`phase4/PHASE4-PLAN.md`](PHASE4-PLAN.md) P4-2; [`phase3/OPEN-DECISIONS.md`](../phase3/OPEN-DECISIONS.md)
D-13; `GAP-REMEDIATION-PLAN.md` M-11 / D-13; NetSuite *Viewing the Stock Ledger*.
**Guardrails:** no commit/push, no production DB, `inv-s0-gate` untouched; disposable PostgreSQL 17 only
(`inv-p4-reporting-pg`, 127.0.0.1:55448); **no contracts/design/migrations/tools/baseline edits** (lead
regenerates contracts/OpenAPI). Read-only reporting surface; no new tables, views or columns.

---

## 1. Decision and NetSuite reference

Oracle NetSuite — **Viewing the Stock Ledger**:
https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4521145431.html

What the page establishes (reference data only; **no NetSuite parity is claimed** for repo constructs):

* The Stock Ledger is a **period-summary report** for a date range, not a posting-line listing. Its columns are
  Location, Description, Class, Department, Subsidiary, **Beginning Inv Qty On-Hand**, **Beginning Average Cost**,
  **Beginning Inv On-Hand Value**, **Receipts**, **Other Inv Inputs**, **Total Input Quantity**, **Value of Inputs**,
  **Last Receipt Date**, **Sales**, **Other Inv Outputs**, **Total Output Quantity**, **Value of Outputs**,
  **Last Sales Date**, **Ending Inv Qty On-Hand**, **Ending Average Cost**, **Ending Inv On-Hand Value**.
* *"In accounts that use the Multiple Units of Measure feature, quantities displayed on the Stock Ledger report
  are in stock units."* *"If the Multi-Currency feature is enabled in your account, values on this report are
  displayed in the primary currency of your account."* (OneWorld: primary currency for your subsidiary.)
* Column definitions used for the mapping:
  * **Receipts** = quantities on *item receipts, standalone bills, assembly builds, and work order completions*.
  * **Other Inv Inputs** = *customer returns, positive inventory adjustments, positive inventory transfers, and
    positive inventory worksheet adjustments*.
  * **Sales** = *cash sales, standalone invoices, and item fulfillments*.
  * **Other Inv Outputs** = *assembly unbuilds, work order issues, negative inventory adjustments, negative
    inventory transfers, and negative inventory worksheet adjustments*.
  * **Value of Inputs / Value of Outputs** = sum of inventory account transaction values associated with the
    input/output quantities.
  * **Beginning Average Cost** = Beginning Inv On-Hand Value / Beginning Inv Qty On-Hand; **Ending Average Cost** =
    Ending Inv On-Hand Value / Ending Inv Qty On-Hand (a period reference, which "can be different from the item
    cost recorded for the item").
  * **Ending Inv Qty On-Hand** = Beginning Inv Qty On-Hand + (Total Input Quantity − Total Output Quantity).
  * **Ending Inv On-Hand Value** = Beginning Inv On-Hand Value + (Value of Inputs − Value of Outputs).
  * **Last Receipt Date / Last Sales Date** = most current receipt / sales transaction *between the From date and
    To date*; blank if outside the selected period.

**Decision implemented (D-13 slice 1):**

1. The existing posting-line report `GET /api/v1/reports/stock-ledger` keeps its rows, filters, cursor and
   `reporting.cost.view` scope, but its rows are now the **typed** `StockLedgerRow` / `StockLedgerPage` (all 37
   V-01 columns) instead of `dict[str, Any]`.
2. A new **typed period-summary report** `GET /api/v1/reports/stock-ledger-summary` returns one row per
   item/location (+ class/department/subsidiary when present) with the NetSuite-shaped columns, required
   inclusive `date_from`/`date_to`, optional dimension/status/ownership filters, deterministic ordering, cursor
   paging, `as_of`, currency code and freshness metadata, computed from `reporting.v_stock_ledger` ledger facts.
3. The 21 `reporting.v_*` views, their catalogue `items`/`total`, slugs, aliases, `ReportPage` for the other 20
   view reports, and every existing route/scope are **unchanged**. The catalogue gains an additive `derived`
   list describing the computed report endpoint; no view is added and no migration is needed.
4. Other report rows remain untyped read models as built; the remaining D-13 follow-up is recorded in §8.

Deliberate differences from NetSuite are labelled in §5 (the repo has no GL, no Multi-Book, no per-subsidiary
primary currency, no cash-sale/standalone-invoice documents, and no "Balance Location Costing Groups Accounts"
bulk process).

---

## 2. Endpoint and DTO contract

### 2.1 Existing posting-line report — now typed

`GET /api/v1/reports/stock-ledger` · scope **`reporting.cost.view`** · read-only

* Response `StockLedgerPage` (`app/api/schemas/reporting.py`):
  `{items: list[StockLedgerRow], next_cursor: str|null, freshness: FreshnessOut}`.
* `StockLedgerRow` declares **all 37 V-01 columns**: `tenant_id`, `transaction_id`, `line_id`,
  `transaction_type`, `transaction_date`, `posting_at`, `ledger_sequence`, `source_doc_type`, `source_doc_id`,
  `external_ref`, `cost_estimated`, `item_id`, `item_number`, `item_name`, `location_id`, `location_code`,
  `inventory_status_id`, `status_code`, `ownership`, `lot_id`, `lot_number`, `serial_id`, `serial_number`,
  `qty_uom`, `uom_id`, `qty_base`, `value_base`, `value_txn`, `unit_cost`, `qty_class`, `movement_type`,
  `movement_direction`, `class_ref`, `department_ref`, `subsidiary_ref`, `cost_object_id`, `effective_date`.
* Types: UUID columns are UUIDs; `transaction_date`/`effective_date` dates; `posting_at` an aware datetime;
  `ledger_sequence` int; `cost_estimated` bool; quantity/value decimal columns are **fixed-point decimal strings
  with 12 decimals** (the database `numeric(38,12)` scale, e.g. `"0.000000000000"`, never `"0E-12"`); timestamps
  serialize as `+00:00` ISO-8601 (the pre-typed `json_safe` representation); UUIDs as canonical strings.
  `DecimalString`/`TimestampString` are annotated `Decimal`/`datetime` types in `app/api/schemas/reporting.py`.
* **`fields=` projection compatibility:** every row column is optional so a projection still validates; the route
  is declared with `response_model_exclude_unset=True`, so `?fields=item_id,location_id,qty_base` returns only the
  requested keys (no `null` padding) and a full query returns every column (with explicit `null` for null
  columns). An unknown field is still `422 REPORT_FIELD_NOT_ALLOWED`.
* **Paging/cursor/filters unchanged:** ordering `transaction_id, line_id`; `limit` 1..500; opaque
  `next_cursor`; `item_id`, `location_id`, `status_id`, `ownership`, `lot_id`, `serial_id`, `transaction_type`,
  `date_from`, `date_to`, `source_doc_type`, `cursor`, `limit`, `fields`. **Added optional** `class_ref`,
  `department_ref`, `subsidiary_ref` query parameters (the V-01 columns already existed; used to drill down from a
  summary row). Error envelopes unchanged (`400 REPORT_CURSOR_INVALID`, `422 REPORT_FIELD_NOT_ALLOWED`).
* `reporting.cost.view` is still required (a `reporting.read`-only principal gets `403 FORBIDDEN_SCOPE`).

### 2.2 New period-summary report

`GET /api/v1/reports/stock-ledger-summary` · scope **`reporting.cost.view`** · read-only

Query parameters:

| Parameter | Required | Type | Notes |
|---|---|---|---|
| `date_from` | **yes** | date (`YYYY-MM-DD`) | inclusive period start; beginning is strictly before it |
| `date_to` | **yes** | date (`YYYY-MM-DD`) | inclusive period end; must be `>= date_from` |
| `item_id` | no | uuid | optional filter on the ledger line set |
| `location_id` | no | uuid | optional filter |
| `class_ref` | no | text | exact (trimmed) line dimension |
| `department_ref` | no | text | exact (trimmed) line dimension |
| `subsidiary_ref` | no | text | exact (trimmed) line dimension |
| `status_id` | no | uuid | maps to `inventory_status_id` |
| `ownership` | no | `OWNED` \| `CONSIGNED` \| `IN_TRANSIT` | optional; default aggregates all ownerships |
| `cursor` | no | opaque | cursor over `(item_id, location_id, class_ref, department_ref, subsidiary_ref)` |
| `limit` | no | int 1..500, default 100 | cursor page size |

Response `StockLedgerSummaryPage` (`app/api/schemas/reporting.py`):

```jsonc
{
  "items": [StockLedgerSummaryRow, ...],
  "next_cursor": "…" | null,
  "freshness": { "view_name": "v_stock_ledger", "materialized": false, "last_refreshed_at": null|null,
                 "refresh_status": "…", "max_staleness_seconds": 0, "degraded": false },
  "as_of": "2026-12-25T18:40:12.345678Z",  // UTC computation instant (summary response serializes Z)
  "date_from": "2026-11-01",
  "date_to": "2026-11-30",
  "currency_code": "USD"                        // tenant base/primary currency of value_base (null if absent)
}
```

`StockLedgerSummaryRow` (24 fields; `extra="forbid"`, non-nullable columns are required):

| Field | Type | NetSuite column |
|---|---|---|
| `item_id` | UUID | (identity) |
| `item_number` | str? | item identifier (NetSuite row identity) |
| `item_name` | str? | description/label (item `display_name`) |
| `location_id`, `location_code` | UUID, str? | Location |
| `class_ref`, `department_ref`, `subsidiary_ref` | str? | Class / Department / Subsidiary |
| `beginning_qty_on_hand` | decimal string | Beginning Inv Qty On-Hand |
| `beginning_average_cost` | decimal string? | Beginning Average Cost |
| `beginning_value` | decimal string | Beginning Inv On-Hand Value |
| `receipts_qty` | decimal string | Receipts |
| `other_inputs_qty` | decimal string | Other Inv Inputs |
| `total_input_qty` | decimal string | Total Input Quantity |
| `value_of_inputs` | decimal string | Value of Inputs |
| `last_receipt_date` | date? | Last Receipt Date |
| `sales_qty` | decimal string | Sales |
| `other_outputs_qty` | decimal string | Other Inv Outputs |
| `total_output_qty` | decimal string | Total Output Quantity |
| `value_of_outputs` | decimal string | Value of Outputs |
| `last_sales_date` | date? | Last Sales Date |
| `ending_qty_on_hand` | decimal string | Ending Inv Qty On-Hand |
| `ending_average_cost` | decimal string? | Ending Average Cost |
| `ending_value` | decimal string | Ending Inv On-Hand Value |

Row grain: `(item_id, location_id, class_ref, department_ref, subsidiary_ref)`; blank/whitespace-only dimensions
are normalised to `null` (`NULLIF(BTRIM(...), '')`), so an absent class and an empty-string class are one grain.
A grain is emitted when it has a non-zero beginning/ending value/quantity or period activity; a fully zeroed
historical grain (beginning 0, no period flows) is omitted.

Deterministic order: `item_id, location_id, class_ref, department_ref, subsidiary_ref` ascending (text dims
coalesced to `''` for ordering and cursors, `null` in the payload); the cursor comparison uses the same
expressions, so paging is stable and duplicate-free.

Errors: missing/malformed date or out-of-range limit → framework `422 VALIDATION_ERROR`; `date_from > date_to` →
`422 REPORT_DATE_RANGE_INVALID`; malformed `item_id`/`location_id`/`status_id` UUID or unknown `ownership` →
`422 REPORT_FILTER_INVALID`; malformed cursor → `400 REPORT_CURSOR_INVALID`; missing `reporting.cost.view` →
`403 FORBIDDEN_SCOPE`. Unknown report names on the existing export route remain `404 REPORT_NOT_FOUND`.

### 2.3 Catalogue (`GET /api/v1/reports`)

* `items`: unchanged **21** views (`V-01..V-21`), same `view_number`, `slug`, `purpose`, `materialized`,
  `cost_visible`, `order_key`, `freshness`; `total` stays 21; `REPORT_SLUGS` / `REPORT_ALIASES` are unchanged.
* New **additive** `derived` list (`ReportCatalogueDerivedEntry`) with one entry for the computed report:
  `path: "/api/v1/reports/stock-ledger-summary"`, `slug: "stock-ledger-summary"`, `purpose`, `scope:
  "reporting.cost.view"`, `cost_visible: true`, `filters`, `required_filters: ["date_from","date_to"]`,
  `exportable: false`. It is not a `reporting.v_*` view and is **not** in `REPORT_ALIASES`.
* `ENDPOINTS` gains the summary `EndpointSpec` (so `ROUTE_SCOPES` and the contract builder see it);
  `REPORT_SLUGS` still maps only the 21 views because the summary spec reuses the source view name
  `v_stock_ledger` and `setdefault` keeps the existing `stock-ledger` slug.

### 2.4 Reporting-filter binding fixes required by this slice (no route/scope change)

Testing the documented filters exposed three pre-existing defects in `ReportService._filters`; the summary and
the existing view reports share the same filter/scope machinery, so they are fixed here (additive, no contract
removal):

1. **Date / timestamptz / boolean bind parameters:** HTTP strings were bound directly to `CAST(:p AS date|
   timestamptz|boolean)`, which asyncpg rejects (`'str' object has no attribute 'toordinal'`), so `date_from`,
   `date_to`, `period_*`, `occurred_*`, `layer_date_*`, `bucket_*` and `include_estimated` filters raised DB
   errors. `_coerce_filter_value` now parses date/timestamp filters to `date`/`datetime` (422
   `REPORT_FILTER_INVALID` on bad input) and passes booleans as `bool`.
2. **Data-scope SQL placeholder:** scope clauses referenced `scope_location`/`scope_class` without the leading
   `:` (undefined column), so user data-scope rows were never applied to any report. Fixed to `:scope_*`.
3. **LOCATION data scope (uuid column):** the comparison `location_id = ANY(text[])` raised
   `operator does not exist: uuid = text`; the column is now cast to text (no-op for the text
   class/department/subsidiary columns).
4. `transaction_type` and `source_doc_type` were declared filters with `FILTER_COLUMNS` entries but missing from
   `FILTER_TYPES`, so `_page` silently dropped them; they are now registered and the documented stock-ledger
   filters actually filter. `class_ref`/`department_ref`/`subsidiary_ref` were added to both maps so the new
   dimension filters work on the posting-line report and the summary.
5. **Cursor bind values:** JSON cursor components for date/timestamptz/integer/numeric order keys (e.g. V-04
   `layer_date`, V-18 `occurred_at`, V-11/V-12 `period_start`, V-13 `bucket_date`) were bound as raw strings to
   `CAST(:cursor_i AS date|timestamptz|…)`, which asyncpg rejects. `_coerce_cursor_value` now parses them to
   `date`/`datetime`/`int`/`Decimal` (invalid → `400 REPORT_CURSOR_INVALID`); uuid/text cursor components are
   unchanged. Stock-ledger's own order key is `(transaction_id, line_id)` (uuid/uuid) and was already working.

Tenant filter + user data-scope filter (AND across scope types, ANY within a type) + `reporting.cost.view` scope
are applied to the summary's ledger line set before aggregation, exactly as for the views.

---

## 3. Period semantics (repo definition)

NetSuite's page does not state the exact boundary convention, so the repo defines it explicitly:

* `date_from` and `date_to` are **inclusive** and required; `date_from <= date_to` (equal bounds = one day).
* **Beginning** = sum over `ON_HAND` ledger lines with `transaction_date < date_from`.
* **Period flows** = `ON_HAND` ledger lines with `date_from <= transaction_date <= date_to` — a posting dated
  exactly on `date_from` is a flow, not beginning; one dated exactly on `date_to` is included.
* **Ending** = beginning + total input − total output by quantity, and beginning + value_of_inputs −
  value_of_outputs by value. The same expressions are also directly the sums of the signed facts, so both
  identities hold **exactly** (see tests).
* `last_receipt_date` / `last_sales_date` = latest `transaction_date` in the period in the **Receipts** / **Sales**
  bucket only (not Other Inv Inputs / Other Inv Outputs); `null` when that bucket has no in-period activity.
* **Average cost** = `value / quantity`, rounded to 12 decimal places; `null` when the quantity is 0 (both
  beginning and ending, including a zero-ending item). Negative quantities/values use the same formula (a negative
  ending quantity gives `ending_value / ending_qty`; a negative ending value gives a negative average), never a
  divide-by-zero. This is a period reference like NetSuite's, not `costing.item_cost.avg_cost`.
* **Row inclusion** as in §2.2. All values are rounded to 12 dp (`ROUND(..., 12)`); quantities are stock units
  (`qty_base`); values are the tenant base/primary currency (`value_base`, no FX conversion).
* **Ownership:** default aggregates every ownership (`OWNED` + `CONSIGNED`); `ownership=` restricts the line set
  before aggregation. A same-location `CONSIGNED_OWNERSHIP` pair (T-22) nets in the aggregate and shows as one
  Other Inv Output + one Other Inv Input; filter `ownership=OWNED` to approximate an owned-only inventory view.
  **Consigned stock is included by default** (repo balance/qty semantics) — a labelled difference from NetSuite's
  owned inventory asset.
* **Status:** default aggregates all inventory statuses (STATUS_CHANGE pairs net out at the item/location grain);
  `status_id=` restricts to one status.
* **`qty_class`:** only `ON_HAND` lines are included. `IN_TRANSIT` lines (T-10/T-11 in-transit legs) are
  excluded: a transfer-order fulfilment is an Other Inv Output at the source and the transfer-order receipt is an
  Other Inv Input at the destination when it lands on-hand. This is an on-hand report.
* **`as_of`** is the UTC instant at which the summary query was computed; `date_from`/`date_to` are the period;
  `freshness` describes the source posting-line read model (`v_stock_ledger`, live/`materialized: false`,
  `max_staleness_seconds: 0`). The summary is computed live from ledger facts at request time.
* **Date basis:** `inventory_transaction.transaction_date` (the header date exposed as `transaction_date` on
  `v_stock_ledger`; the same column the existing stock-ledger date filters use). Line and header dates are written
  identically by the ledger writer.

---

## 4. Mapping: NetSuite columns → repo facts

| NetSuite column | DTO field | Repo formula (over `reporting.v_stock_ledger`, `qty_class='ON_HAND'`, tenant/data-scope/filters applied) |
|---|---|---|
| Location | `location_id`, `location_code` | line `location_id`; `traceability.location.code` |
| Description | `item_name` (+ `item_number`) | item `display_name`; `item_number` identity |
| Class | `class_ref` | line `class_ref` (trimmed; `null` when absent) |
| Department | `department_ref` | line `department_ref` |
| Subsidiary | `subsidiary_ref` | line `subsidiary_ref` |
| Beginning Inv Qty On-Hand | `beginning_qty_on_hand` | `SUM(qty_base)` where `transaction_date < date_from` |
| Beginning Average Cost | `beginning_average_cost` | `ROUND(beginning_value / NULLIF(beginning_qty_on_hand, 0), 12)` |
| Beginning Inv On-Hand Value | `beginning_value` | `SUM(value_base)` where `transaction_date < date_from`, inventory-affecting lines only (physical + capitalising value-only) |
| Receipts | `receipts_qty` | `SUM(qty_base)` of `RECEIPT`, `ASSEMBLY_BUILD`, `WIP_COMPLETION` lines moving **IN**, in period |
| Other Inv Inputs | `other_inputs_qty` | `SUM(qty_base)` of all other physical lines moving **IN**, in period |
| Total Input Quantity | `total_input_qty` | `receipts_qty + other_inputs_qty` |
| Value of Inputs | `value_of_inputs` | `SUM(value_base)` of the Receipts + Other Inv Inputs lines + capitalising value-only lines with `value_base >= 0` (signed) |
| Last Receipt Date | `last_receipt_date` | `MAX(transaction_date)` in period in the **Receipts** bucket, else `null` |
| Sales | `sales_qty` | `SUM(-qty_base)` of `FULFILLMENT`, `KIT_FULFILLMENT` lines moving **OUT**, in period |
| Other Inv Outputs | `other_outputs_qty` | `SUM(-qty_base)` of all other physical lines moving **OUT**, in period |
| Total Output Quantity | `total_output_qty` | `sales_qty + other_outputs_qty` |
| Value of Outputs | `value_of_outputs` | `-SUM(value_base)` of the Sales + Other Inv Outputs lines + capitalising value-only lines with `value_base < 0` (reported as `-value_base`) |
| Last Sales Date | `last_sales_date` | `MAX(transaction_date)` in period in the **Sales** bucket, else `null` |
| Ending Inv Qty On-Hand | `ending_qty_on_hand` | `beginning_qty_on_hand + total_input_qty - total_output_qty` (= signed sum of all ON_HAND lines `<= date_to`) |
| Ending Average Cost | `ending_average_cost` | `ROUND(ending_value / NULLIF(ending_qty_on_hand, 0), 12)` |
| Ending Inv On-Hand Value | `ending_value` | `beginning_value + value_of_inputs - value_of_outputs` |

### 4.1 Movement classification (repo mapping; page citation in §1)

A line is in exactly one bucket. `value_base` is reported **signed** for the physical buckets and the roll-forward
stays exact even for a negative input value / positive output value. Direction is authoritative for input vs
output; if a physical line has a missing/foreign direction the sign of `qty_base` is the fallback, and unknown
movement types fall back by direction — **no physical ON_HAND line is dropped from the roll-forward**.

| `movement_type` | Moving **IN** | Moving **OUT** | NetSuite reference / note |
|---|---|---|---|
| `RECEIPT` | **Receipts** | Other Inv Outputs | "item receipts" (normal IN) |
| `ASSEMBLY_BUILD` | **Receipts** | Other Inv Outputs | "assembly builds": assembly leg IN is Receipts; component consumption OUT is a non-sale output (not named on the page) |
| `WIP_COMPLETION` | **Receipts** | Other Inv Outputs | "work order completions": FG leg IN is Receipts; backflush OUT is a non-sale output |
| `FULFILLMENT` | Other Inv Inputs | **Sales** | "item fulfillments" (normal OUT) |
| `KIT_FULFILLMENT` | Other Inv Inputs | **Sales** | kit component fulfilment is a sale output (T-14) |
| `ADJUSTMENT` | Other Inv Inputs | Other Inv Outputs | positive / negative inventory adjustments |
| `WORKSHEET` | Other Inv Inputs | Other Inv Outputs | positive / negative worksheet adjustments |
| `TRANSFER` | Other Inv Inputs | Other Inv Outputs | positive / negative inventory transfers (source OUT, destination IN) |
| `RETURN` | Other Inv Inputs | Other Inv Outputs | customer returns (normal IN) |
| `VENDOR_RETURN` | Other Inv Inputs | Other Inv Outputs | repo T-03 non-sale stock output (not named on the page) |
| `TO_FULFILLMENT` | Other Inv Inputs | Other Inv Outputs | transfer-order fulfilment leg is transfer activity, not Sales; the IN_TRANSIT leg is excluded |
| `TO_RECEIPT` | Other Inv Inputs | Other Inv Outputs | transfer-order receipt is transfer activity, not Receipts; the IN_TRANSIT leg is excluded |
| `ASSEMBLY_UNBUILD` | Other Inv Inputs | Other Inv Outputs | "assembly unbuilds": assembly OUT is Other Inv Outputs; returned components IN are Other Inv Inputs |
| `WIP_ISSUE` | Other Inv Inputs | Other Inv Outputs | "work order issues" (normal OUT) |
| `COUNT_VARIANCE` | Other Inv Inputs | Other Inv Outputs | count variance is adjustment-like; page does not explicitly list it |
| `CONSIGNED_RECEIPT` | Other Inv Inputs | Other Inv Outputs | consignment receipt is not a NetSuite item receipt |
| `CONSIGNED_OWNERSHIP` | Other Inv Inputs | Other Inv Outputs | ownership reclassification (CONSIGNED leg OUT, OWNED leg IN); nets in the default all-ownership grain |
| `CONSIGNED_ADJUST` | Other Inv Inputs | Other Inv Outputs | consigned adjustment by sign |
| `BOOTSTRAP_DISTRIBUTION` | Other Inv Inputs | Other Inv Outputs | bootstrap distribution IN at destination / OUT at the unallocated sentinel |
| `BIN_TRANSFER`, `STATUS_CHANGE` | Other Inv Inputs | Other Inv Outputs | internal move pairs; net zero at the item/location grain (unless `status_id=` filters one leg) |
| `REVERSAL` | Other Inv Inputs | Other Inv Outputs | physical reversal classified by direction (reversal of a receipt = Other Inv Output; reversal of a fulfilment = Other Inv Input); not netted into the original bucket |
| `REVALUATION`, `STANDARD_REVALUATION`, `LANDED_COST`, `LANDED_COST_EST` | **Value of Inputs** | **Value of Outputs** | value-only, `qty_base = 0`; included in beginning/ending **value** by the sign of `value_base` (no quantity). A reversal of a value document keeps the original value-only type and is included with the opposite sign |
| `COST_ONLY`, `VARIANCE`, `COGS_ADJUST`, `DROP_SHIP` | **excluded** | **excluded** | value-only, `qty_base = 0`; AP/accrual, variance, COGS or drop-ship reclasses — **not** inventory value. Excluded from beginning/ending value and Value of Inputs/Outputs (same basis as the C-10 cost gate excluding `COGS_ADJUST`/`VARIANCE` from `item_cost.value_base`) |

Directional rule in SQL: `qty_base = 0` → value-only mapping above; otherwise `IN` → Receipts if
`movement_type ∈ {RECEIPT, ASSEMBLY_BUILD, WIP_COMPLETION}` else Other Inv Inputs; `OUT` → Sales if
`movement_type ∈ {FULFILLMENT, KIT_FULFILLMENT}` else Other Inv Outputs; else by quantity sign. The pure mirror is
`movement_bucket()` in `app/modules/reporting/summary.py`; the SQL `CASE` is `bucket_case_sql()`.

### 4.2 Labelled repo differences (no parity claim)

* **No GL / "Inventory Asset Account":** beginning/ending value is **ledger value truth** over `value_base` of
  inventory-affecting ON_HAND lines (physical lines + capitalising value-only lines), not a GL account balance.
  Non-capitalising value-only postings are excluded (see table). If the repo later gains a GL or needs the
  COGS/variance/AP value-only classes in a report, that is a follow-up definition.
* **Cost-truth basis / balance projection:** the chosen capitalisation basis mirrors the C-10 cost gate's
  `item_cost.value_base = SUM(cost_ledger_entry.value_delta excluding COGS_ADJUST/VARIANCE)`: physical cost entries
  plus `REVALUE`/`LANDED` value-only entries, with `COGS_ADJUST`/`VARIANCE` excluded and `COST_ONLY`/drop-ship
  having no inventory-value effect. So beginning/ending value is intended to reconcile to the cost-truth basis
  over the same ledger flows. It is **not** expected to equal W1's `inventory_balance.value_base`, which is the
  detail-truth value of *physical* units only and does not include value-only capitalisation (landed costs,
  revaluations). Cost-adapter reconciliation of the summary's value columns was not asserted here because the
  fixtures post through `LedgerService` without the costing adapter; the summary's quantity cross-check against
  `inventory_balance.qty_on_hand` is asserted in the positive test (ending 11 + 12-01 receipt 5 = balance 16).
* **Value-only capitalisation is a repo decision:** only `REVALUATION`/`STANDARD_REVALUATION`/`LANDED_COST`/
  `LANDED_COST_EST` change inventory value here; this was chosen to match the C-10 cost-gate basis. It is
  documented as a repo mapping, not a NetSuite statement.
* **Build/WIP component legs, vendor returns, transfer-order legs, count variances, consigned flows and reversals**
  are not individually enumerated by the NetSuite page; the table above is the explicit repo mapping. In
  particular transfer-order receipt/fulfilment are transfer activity (Other Inv Inputs/Outputs), not
  Receipts/Sales; consigned receipt is an Other Inv Input; reversals are Other Inv Inputs/Outputs by direction.
* **No Multi-Book / no per-subsidiary primary currency:** values are tenant base currency (`currency_code` from
  `platform.tenant.base_currency_code`); `subsidiary_ref` is a text line dimension, not a OneWorld subsidiary
  context or currency. No "Balance Location Costing Groups Accounts" as-of requirement; average cost is the
  period formula on ledger value, not `item_cost.avg_cost` or a costing-group balance.
* **No cash-sale/standalone-invoice documents:** repo Sales = `FULFILLMENT` + `KIT_FULFILLMENT`; repo Receipts =
  `RECEIPT` + `ASSEMBLY_BUILD` + `WIP_COMPLETION`.
* **Consigned stock** is included by default in the item/location grain (repo on-hand includes consigned
  ownership); use `ownership=OWNED` for an owned-only view. `IN_TRANSIT` is excluded (`qty_class='ON_HAND'`).
* **Period boundary** (`beginning < date_from`, flows inclusive) is repo-defined; the page is not explicit.

---

## 5. Tests and evidence

All DB tests ran on a disposable `postgres:17-alpine` container (`inv-p4-reporting-pg`, 127.0.0.1:55448, DB
`inventory`, user `inventory`), `alembic upgrade head` → `0040_phase3_closure`, then upgraded to
`0041_group_average_consolidation` (P4-1) and the reporting suites re-run green. `inv-s0-gate` and production DBs
were never touched; the container was removed at the end. No commit was made.

### 5.1 New tests (this slice)

* **`app/modules/reporting/tests/test_reporting_period_summary.py`** — **13 passed** (no DB):
  * every one of the 30 ledger `MOVEMENT_TYPES` maps to exactly one bucket for both directions (receipt/sales sets
    explicit; all others Other Inv Inputs/Outputs; no physical line maps to value-only/excluded buckets);
  * value-only mapping: all 8 value-only classes explicit; `REVALUATION`/`STANDARD_REVALUATION`/`LANDED_COST`/
    `LANDED_COST_EST` → Value of Inputs/Outputs by sign; `COST_ONLY`/`VARIANCE`/`COGS_ADJUST`/`DROP_SHIP` →
    `EXCLUDED`; unknown movement types and inconsistent directions fall back without dropping a physical line;
    `bucket_case_sql()` contains every mapping set;
  * date validation: required, ISO format, invalid calendar dates, reversed range (`REPORT_DATE_RANGE_INVALID`),
    equal bounds; filter validation/normalisation (UUID, ownership, trimmed text, unknown filter, bad values);
  * asyncpg bind coercion: date/timestamptz/bool filter values and date/timestamp/integer/numeric cursor values
    (bad input → `REPORT_FILTER_INVALID` / `REPORT_CURSOR_INVALID`), the filter/date-scope fixes listed in §2.4;
  * SQL shape: tenant + `ON_HAND` + `date_from`/`date_to` bounds, beginning `< date_from` vs flow `>= date_from`,
    filter/scope parameterisation, location scope cast, 5-column cursor predicate, deterministic `ORDER BY`,
    clamped limit, average-cost roll-forward expressions, `EXCLUDED` handling, non-empty-grain filter;
  * typed DTOs: `StockLedgerRow` has exactly the 37 V-01 columns with typed annotations; fixed-12dp decimal strings
    (incl. `0.000000000000`, never scientific notation), `+00:00` timestamps, ISO dates, UUID strings, `fields`
    projection via unset fields, unknown row field rejected; `StockLedgerSummaryRow` 24 fields required/nullable
    as specified; `ReportPage` remains `list[dict[str, Any]]` for the other 20 reports;
  * catalogue/route: derived entry, cost scope, required filters, 21 views untouched, `REPORT_SLUGS` unchanged.

* **`app/tests/integration/reporting/test_stock_ledger_reporting.py`** — **9 passed** on disposable Postgres.
  Fixtures are posted through the **real `LedgerService.post`** writer (no costing adapter; explicit
  `value_base`); tenants are isolated and each test's `db_session` rolls back. Independent expected values are
  hard-coded, not recomputed with the production mapping.
  1. `test_typed_stock_ledger_rows_projection_paging_filters_and_scope`: typed rows against the live
     `information_schema` (37 columns), fixed decimal/`+00:00`/UUID/date types, `?fields=` projection exact keys,
     cursor pages over `(transaction_id, line_id)`, old + new filters (`item_id`, `transaction_type`,
     `source_doc_type`, `date_from`, `class_ref`, `department_ref`, `subsidiary_ref`, `ownership`), unknown field
     422, bad cursor 400, tenant isolation, cost-scope 403 (`reporting.read` only), `ReportPage` compatibility.
  2. `test_period_summary_positive_fixture_and_date_bounds`: opening receipt + opening landed cost (beginning
     10 qty / 110 value / 11 avg); in-period RECEIPT, ADJUSTMENT+, RETURN, TRANSFER±, FULFILLMENT,
     VENDOR_RETURN, WIP_ISSUE, REVALUATION ±, ASSEMBLY_BUILD (+FG, −components), ASSEMBLY_UNBUILD
     (−assembly, +components), WIP_COMPLETION (+FG, −backflush), KIT_FULFILLMENT, WORKSHEET−,
     COUNT_VARIANCE+, receipts on the inclusive bounds, an out-of-period 12-01 receipt. Expected A@L1:
     beginning 10 / 110 / 11, receipts 8 (95), other inputs 8 (88), total input 16, value of inputs 189,
     last receipt 2026-11-30, sales 7 (77), other outputs 8 (88), total output 15, value of outputs 169,
     last sales 2026-11-20, ending 11 / 130 / 11.818181818182; A@L2 (transfer), B@L1 (build/unbuild, ending qty 0
     → `ending_average_cost` null), C@L1 (WIP completion) rows; deterministic ordering + repeat; cursor 2+2;
     narrow window `2026-11-05..2026-11-10` proves beginning/flow boundaries and exclusion of later/after-period
     postings (A@L1 beginning 17/191/11.235294117647, inputs 6, outputs 103, ending 8/94/11.75; A@L2 opening
     carry; B@L1 receipt on `date_to`; C absent).
  3. `test_period_summary_transfer_order_intransit_and_reversal_mapping`: T-10 `TO_FULFILLMENT` ON_HAND OUT at L1
     + IN_TRANSIT at L2, T-11 `TO_RECEIPT` IN_TRANSIT + ON_HAND IN at L2; asserts L2 other inputs = 2 (not 4) /
     other outputs = 0 (IN_TRANSIT excluded), TO_RECEIPT is Other Inv Inputs (not Receipts), L1 other outputs 2;
     a real adjustment + `service.reverse` pair nets +3 input / −3 output (REVERSAL by direction); raw stock-ledger
     still shows the IN_TRANSIT and REVERSAL rows.
  4. `test_period_summary_value_only_classes`: T-24 ±, T-26 in period, opening T-24; asserts beginning 105,
     value of inputs 29 (20 receipt + 6 reval + 3 landed), value of outputs 4, ending 130 / 12 /
     10.833333333333; T-25 COGS_ADJUST ±, T-04 COST_ONLY, T-06 VARIANCE, T-28 DROP_SHIP, T-19 COST_ONLY exist in
     `v_stock_ledger` (counts asserted) but do not move the summary value columns.
  5. `test_period_summary_zero_and_negative_values`: zero ending qty → ending 0/0 and `ending_average_cost` null;
     negative ending value (opening 50, −80 revaluation, zero-value +1 adjustment) → ending 6 / −30 / −5;
     negative ending qty (tenant setting `negative_inventory_policy=ALLOW`; opening 1/10, sale −3/−20) → ending
     −2 / −10 / 5; roll-forward identities asserted with `Decimal`.
  6. `test_period_summary_dimension_grain_filters_and_cursor`: grain `(item, location, class, department,
     subsidiary)` with 5 rows (incl. a null-dimension row and a second status), every optional filter (item,
     location, class, department, subsidiary, status, ownership, combinations), status filter splits the
     HOLD/AVAILABLE lines (receipts 4 → 3 vs 1), cursor 2+2+1 reproduces the full ordering, repeat is identical.
  7. `test_period_summary_ownership_filter_and_consigned_mapping`: OWNED T-01 receipt 10/100; T-21
     CONSIGNED_RECEIPT 5/50 (Other Inv Input); T-23 CONSIGNED_ADJUST −1/−10; T-22 CONSIGNED_OWNERSHIP
     −2/−20 + 2/+20. Default 10 receipts, 7 other inputs (70), 3 other outputs (30), ending 14/140/10;
     `ownership=OWNED` → 12/120; `ownership=CONSIGNED` → ending 2/20, receipts 0, other input 5; `IN_TRANSIT`
     empty.
  8. `test_period_summary_data_scope_and_tenant_isolation`: `platform.user_data_scope` LOCATION scope filters
     both the summary and the posting-line report to L1 (uuid scope cast + `:scope_*` placeholder fix); CLASS
     scope filters to the CLASS-B/L2 row; a different tenant sees nothing.
  9. `test_period_summary_request_validation_and_unknown_report`: missing bounds → 422 `VALIDATION_ERROR`;
     malformed / impossible calendar dates → 422 `VALIDATION_ERROR`; `date_from > date_to` → 422
     `REPORT_DATE_RANGE_INVALID`; equal bounds accepted (empty); bad `item_id`/`location_id`/`status_id`/ownership
     → 422 `REPORT_FILTER_INVALID`; malformed cursor → 400 `REPORT_CURSOR_INVALID`; unknown report on the export
     route → 404 `REPORT_NOT_FOUND`; unknown report path → 404.

  `app/tests/integration/reporting/conftest.py` gained a `reporting_client_for(tenant_id=..., app_user_id=...,
  scopes=...)` factory (the fixed zero-tenant `reporting_client` fixture is unchanged).

### 5.2 Existing suites / commands

```
# disposable DB
docker run -d --name inv-p4-reporting-pg -p 127.0.0.1:55448:5432 \
  -e POSTGRES_USER=inventory -e POSTGRES_PASSWORD=inventory-dev-password -e POSTGRES_DB=inventory postgres:17-alpine
DATABASE_URL=postgresql+asyncpg://inventory:inventory-dev-password@127.0.0.1:55448/inventory python3 -m alembic -c alembic.ini upgrade head

# reporting suites (module tests + reporting API integration + unit + reporting-readonly invariant)
TEST_DB_PROFILE=url TEST_DATABASE_URL=… python3 -m pytest \
  app/modules/reporting/tests app/tests/integration/reporting app/tests/unit/reporting \
  app/tests/invariants/test_reporting_readonly.py \
  --deselect app/tests/integration/reporting/test_available_to_build_passthrough.py::test_v21_projects_latest_fs09_atb_event
→ 47 passed   (head 0041; the DB tests were also green at 0040 before the 0041 upgrade, then re-run
              green after the upgrade)
```

* **Known pre-existing failure:** `app/tests/integration/reporting/test_available_to_build_passthrough.py::
  test_v21_projects_latest_fs09_atb_event` still fails with `CheckViolationError: no partition of relation
  "outbox_event" found for row (occurred_at=2026-10-22…)` — the same pre-existing reporting ATB failure recorded in
  `RELEASE-READINESS.md` §4.8; not touched by this slice (ATB file: 1 failed, 2 passed).
* `app/tests/unit` (TEST_DB_PROFILE=skip): **849 passed, 45 skipped**.
* `app/tests/invariants`: **135 passed, 1 skipped** (disposable DB).
* `python3 -m ruff check app/modules/reporting app/api/routers/reporting app/api/schemas/reporting.py
  app/tests/integration/reporting` → **All checks passed**.
* Contract/runtime artifacts at time of writing: the committed reporting fragment is still the pre-slice
  24-path fragment (stale); the provider/fragment/builder/runtime-OpenAPI checks therefore fail **as expected**
  until the lead regenerates. In-memory `app.contracts.reporting.build_from_app.build_fragment()` yields
  **25 paths**, exactly matching the router's 25 runtime paths, with the summary operation carrying
  `x-required-scopes: ["reporting.cost.view"]` and `x-implemented: true`; the stock-ledger 200 schema is the typed
  `StockLedgerPage` and the summary 200 schema is the typed `StockLedgerSummaryPage`.
* Approved out-of-scope count assertions updated for the new report operation (lead-approved):
  `app/tests/contracts/test_fs15_readmodel_contracts.py` (24→25 fragment paths),
  `app/tests/contracts/test_phase1_contract_hardening.py` (target 91→92; 25 reporting ops),
  `app/tests/integration/platform_integrations/test_mcp.py` (reports paths 22→23). In-scope count updates:
  `test_reporting_catalogue.py` (22→23 non-export endpoints; `endpoint_paths` 23→24), `test_reporting_views_db.py`
  (23→24).
* Contract/design/migrations/tools/baseline were not edited; no migration was added.

---

## 6. Files changed

| File | Change |
|---|---|
| `app/api/schemas/reporting.py` | `StockLedgerRow`, `StockLedgerPage`, `StockLedgerSummaryRow`, `StockLedgerSummaryPage`, `ReportCatalogueDerivedEntry`, `ReportCatalogue.derived`, `DecimalString`/`TimestampString`; `ReportPage` unchanged |
| `app/modules/reporting/summary.py` | **new**: mapping constants + `movement_bucket`/`bucket_case_sql`, date/filter validation, summary SQL builder, `run_stock_ledger_summary`, `SummaryPage` |
| `app/modules/reporting/service.py` | `ReportService.stock_ledger_summary`; catalogue `derived`; filter date/timestamptz/bool coercion; cursor date/timestamp/int/numeric coercion; data-scope `:param` + uuid cast fixes |
| `app/modules/reporting/catalogue.py` | summary `EndpointSpec` + stock-ledger `class_ref`/`department_ref`/`subsidiary_ref` filters; `FILTER_TYPES`/`FILTER_COLUMNS` additions (`class_ref`, `department_ref`, `subsidiary_ref`, `transaction_type`, `source_doc_type`); `DERIVED_REPORTS`/`DerivedReportSpec` |
| `app/api/routers/reporting/router.py` | typed stock-ledger response (`StockLedgerPage`, `response_model_exclude_unset=True`) + dimension params; new `GET /reports/stock-ledger-summary` |
| `app/tests/integration/reporting/conftest.py` | `reporting_client_for` principal/scope factory (existing fixtures unchanged) |
| `app/tests/integration/reporting/test_stock_ledger_reporting.py` | **new**: 9 DB integration tests |
| `app/modules/reporting/tests/test_reporting_period_summary.py` | **new**: 13 pure tests |
| `app/modules/reporting/tests/test_reporting_catalogue.py`, `test_reporting_views_db.py` | endpoint-path counts + summary catalogue assertions |
| `app/tests/contracts/test_fs15_readmodel_contracts.py`, `app/tests/contracts/test_phase1_contract_hardening.py`, `app/tests/integration/platform_integrations/test_mcp.py` | approved count-only updates for the new report op |
| `inventory-data-model/phase4/reporting.md` | this record |

---

## 7. Residual / remaining D-13 follow-up

1. **Other 20 reports remain untyped:** they still use the generic `ReportPage` (`list[dict[str, Any]]`), as the
   plan allows ("other report rows remain typed read models as built"); per-report row DTOs for them are the
   remaining D-13 follow-up. `ReportPage` is intentionally retained and tested.
2. **No export for the summary:** `exportable: false` in the catalogue; `REPORT_ALIASES`/`REPORT_SLUGS` still cover
   only the 21 views. The generic `/reports/{report}/export` route pages view rows and carries no period/filter
   parameters, so `GET /reports/stock-ledger-summary/export` returns 404. A period-aware export (or a dedicated
   summary export) is a follow-up.
3. **Request-time aggregation vs DM-RPT-04:** the summary is a computed read model over `reporting.v_stock_ledger`
   (no new view/table, because this slice is explicitly no-migration). It aggregates the date-bounded prefix of the
   ledger per request (`transaction_date <= date_to`, filters applied) — no benchmark or `EXPLAIN` was run. At
   pilot volume this is acceptable and preserves ledger truth; if volume/history grows, materialise a period
   summary or add a refresh-backed read model (P4-4 volume / D-01 follow-up). `v_stock_ledger` remains the
   posting-line view (V-01) and the 21-view contract is unchanged.
4. **Accounting definitions:** no GL → beginning/ending value is ledger value truth (physical + capitalising
   value-only classes), not an Inventory Asset account balance; non-capitalising value-only classes
   (`COST_ONLY`, `VARIANCE`, `COGS_ADJUST`, `DROP_SHIP`) are excluded. If finance wants those included/exposed
   separately, define it explicitly (same basis as C-10 was chosen here).
5. **NetSuite differences** in §4.2: no Multi-Book / FX / per-subsidiary primary currency; `subsidiary_ref` is a
   text dimension; no cash-sale/standalone-invoice documents; transfer-order legs and consigned receipt map to
   Other Inv Inputs/Outputs; reversals are classified by direction (not netted into the original bucket);
   build/WIP component legs and count variances use repo mappings not enumerated on the page; consigned stock is
   included by default; in-transit is excluded; average cost is the period `value/qty` formula, not
   `item_cost.avg_cost`; the period boundary is repo-defined.
6. **Data scopes:** only `platform.user_data_scope` rows for `user_id` are applied (role-level rows and
   `include_descendants` were already not honoured by the reporting service — unchanged). Tenant filter, user
   data scope and `reporting.cost.view` are enforced on both Stock Ledger endpoints. `ownership` filter values are
   the ledger enum (`OWNED`/`CONSIGNED`/`IN_TRANSIT`); `IN_TRANSIT` yields no on-hand rows.
7. **`as_of` / freshness semantics:** `as_of` is the UTC computation instant, not an accounting close date;
   `freshness` is the source `v_stock_ledger` metadata (live view, `materialized: false`,
   `max_staleness_seconds: 0`). The summary is not itself a refreshed materialised view.
8. **`fields=` / projection on summary:** only the posting-line report supports `fields=`; the summary always
   returns the full typed row. No summary `total` count (cursor only).
9. **Field naming / route review (flagged for the lead/reviewer):** endpoint is the flat sibling
   `GET /api/v1/reports/stock-ledger-summary` (suggested `/reports/stock-ledger/period-summary` alternative not
   used); value fields are `beginning_value` / `ending_value` (NetSuite labels "Beginning/Ending Inv On-Hand
   Value"); quantity fields carry `_qty` (`receipts_qty`, `sales_qty`, `other_inputs_qty`, `other_outputs_qty`,
   `total_input_qty`, `total_output_qty`) while beginning/ending use `_qty_on_hand`; the catalogue addition is
   named `derived`; `currency_code` is the tenant base/primary currency. No contract was edited for these; if a
   different naming/route is preferred, it should be decided before the lead's contract regen.
10. **Not in this slice:** Inventory Revenue/Revenue Detail reports and typed rows for the other 20 reports stay
    the remaining D-13/M-11 follow-up; valuation detail remains layer-based; D-09 provenance, P4-3..P4-5 remain
    out of scope; no commit/push and no production DB.

---

# P4-2b — D-13 remaining: typed rows for all views, summary export, role/descendant data scopes, Revenue decision

**Owner:** `p4-reporting-b` (task-50) · **Date:** 2026-12-27 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–4 tree; head **`0042_source_document_registry`**.
**Authority:** [`phase4/PHASE4-PLAN.md`](PHASE4-PLAN.md) P4-2; `GAP-REMEDIATION-PLAN.md` M-11 / D-13 / I-10; NetSuite
*Inventory Revenue* / *Inventory Revenue Detail* / *Viewing the Stock Ledger*; prior slice in this file.
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL 17 only (local Homebrew PG17 on
`127.0.0.1:55449`, DB `inventory`; Docker storage was full so the disposable cluster ran locally and was
stopped/removed at the end); `inv-s0-gate` untouched; **no migration, no contracts/design/tools/baseline edits
by this task** (contract regen by `p4-residual`/lead); read-only reporting surface; no new tables/views/columns.

This is the follow-up to the P4-2 slice above (which typed only V-01 Stock Ledger and added the period summary).
It does **not** rewrite the P4-2 record; the slice-1 sections stand.

## 1. Decisions implemented

| Item | Decision |
|---|---|
| Remaining 20 report views | **All 20 now have typed row + page DTOs** (V-02..V-21), covering **21 view-backed endpoints** (V-10 is shared by `/reports/inventory-activity` and `/inventory/details/search`; the V-01 summary keeps its existing typed page). No migration; `fields=`/filters/paging/scopes/routes preserved. |
| Summary export | Added `GET /api/v1/reports/stock-ledger-summary/export` (JSON/CSV; required `date_from`/`date_to`; same optional filters; `reporting.export` scope; `cursor`/`limit`). Catalogue `derived` entry now `exportable: true` with `export_path`. |
| Role-level data scopes / `include_descendants` | Reporting now applies `platform.user_data_scope` rows owned by the user **and** by the user's currently effective role assignments; `include_descendants=true` on `LOCATION` expands through the FS-03 location hierarchy (`LocationResolver.expand_location_scope`). Bad/unresolvable location values fail closed. CLASS/DEPARTMENT/SUBSIDIARY stay exact (flat text dimensions). |
| Revenue / Revenue Detail | **Recorded deferral, no invented routes/data.** The repo has no sales-order/invoice/revenue transaction source; `v_inventory_profitability_inputs.revenue_base` is the existing zero placeholder. NetSuite-shaped Revenue/Revenue Detail need a real sales-revenue source first (§4). |
| Request-time aggregation | **No materialisation.** Period summary remains a computed read model over `v_stock_ledger`; no benchmark/EXPLAIN evidence justifies a new materialised view. Revisit if volume/history grows (§5). |
| Pre-existing ATB failure | Fixed **test-only** in `test_available_to_build_passthrough.py` (hard-coded 2026-10-22 event fell outside the migration-created `outbox_event` partitions; now uses recent timestamps inside the current month partition). Outbox/platform code untouched. |

No new route or DTO touches tenant isolation or RLS: every query still filters `tenant_id` and uses the
read-only `reporting.v_*` views; no writes were added.

## 2. Typed rows for every remaining reporting view

### 2.1 DTOs (`app/api/schemas/reporting.py`)

* New `TypedReportRow` base (`extra="forbid"`, all fields optional so `fields=` projections validate) and
  `NumericString` (same fixed-point serializer as `DecimalString`, JSON-schema pattern
  `^-?[0-9]+(\.[0-9]+)?$` for unconstrained `numeric` aggregate/expression columns whose scale is not fixed).
* **20 row models + 20 page models**, generated from the live head-0042 view columns and written explicitly
  (column order preserved):

  | View | Row / Page model | Endpoint(s) |
  |---|---|---|
  | V-02 `v_inventory_balance` | `InventoryBalanceRow` / `InventoryBalancePage` | `/inventory/balances/search` |
  | V-03 `v_inventory_valuation` | `InventoryValuationRow` / `InventoryValuationPage` | `/reports/inventory-valuation` |
  | V-04 `v_inventory_valuation_detail` | `InventoryValuationDetailRow` / `InventoryValuationDetailPage` | `/reports/inventory-valuation-detail` |
  | V-05 `v_inventory_snapshot` | `InventorySnapshotRow` / `InventorySnapshotPage` | `/reports/inventory-snapshot` |
  | V-06 `v_negative_inventory` | `NegativeInventoryRow` / `NegativeInventoryPage` | `/reports/negative-inventory` |
  | V-07 `v_open_commitments` | `OpenCommitmentsRow` / `OpenCommitmentsPage` | `/reports/open-commitments` |
  | V-08 `v_backorders` | `BackordersRow` / `BackordersPage` | `/reports/backorders` |
  | V-09 `v_pending_fulfillment` | `PendingFulfillmentRow` / `PendingFulfillmentPage` | `/reports/pending-fulfillment` |
  | V-10 `v_inventory_activity_detail` | `InventoryActivityDetailRow` / `InventoryActivityDetailPage` | `/reports/inventory-activity`, `/inventory/details/search` |
  | V-11 `v_inventory_turnover_inputs` | `TurnoverInputsRow` / `TurnoverInputsPage` | `/reports/turnover` |
  | V-12 `v_inventory_profitability_inputs` | `ProfitabilityInputsRow` / `ProfitabilityInputsPage` | `/reports/profitability` |
  | V-13 `v_atp_current` | `AtpWorkbenchRow` / `AtpWorkbenchPage` | `/reports/atp-workbench` |
  | V-14 `v_planning_workbench` | `PlanningWorkbenchRow` / `PlanningWorkbenchPage` | `/reports/planning-workbench` |
  | V-15 `v_purchase_history` | `PurchaseHistoryRow` / `PurchaseHistoryPage` | `/reports/purchase-history` |
  | V-16 `v_manufacturing_workbench` | `ManufacturingWorkbenchRow` / `ManufacturingWorkbenchPage` | `/reports/manufacturing-workbench` |
  | V-17 `v_lot_expiry` | `LotExpiryRow` / `LotExpiryPage` | `/reports/lot-expiry` |
  | V-18 `v_serial_history` | `SerialHistoryRow` / `SerialHistoryPage` | `/reports/serial-history` |
  | V-19 `v_consigned_balance` | `ConsignedBalanceRow` / `ConsignedBalancePage` | `/reports/consigned-balance` |
  | V-20 `v_quality_inspection_status` | `QualityInspectionStatusRow` / `QualityInspectionStatusPage` | `/reports/quality-inspections` |
  | V-21 `v_available_to_build` | `AvailableToBuildRow` / `AvailableToBuildPage` | `/reports/available-to-build` |

  `TYPED_VIEW_MODELS` maps every view name (V-01..V-21) to `(row_model, page_model)` for routes/tests.
  `StockLedgerRow` now inherits `TypedReportRow` (same fields/behaviour as P4-2); `StockLedgerSummaryRow`
  and `StockLedgerSummaryPage` are unchanged.
* **Types:** `uuid` → UUID (canonical string); `text` → str; `date` → date (`YYYY-MM-DD`);
  `timestamptz` → `TimestampString` (pre-typed `+00:00` ISO representation); `boolean` → bool;
  `integer`/`bigint` → int; `numeric(38,12)` → `DecimalString` (fixed 12-dp string, never `0E-12`);
  unconstrained `numeric` → `NumericString` (fixed-point string, source scale preserved e.g. `"0"`, `"2"`);
  `jsonb` → `list[dict[str, Any]]` (`per_level`, V-21) or `dict[str, Any]` (`result_summary`, V-20).
* V-17/V-18 row models match the current (uncommitted tree) view definitions: 13 and 20 columns respectively
  (the views no longer select the removed lot `qty_committed`/`qty_available` or serial `customer_ref`).
* `ReportPage` is **retained importable** for backward compatibility (`list[dict[str, Any]]`) but **no mounted
  route returns it anymore**; the runtime/aggregate OpenAPI has zero `ReportPage` references.

### 2.2 Routes (`app/api/routers/reporting/router.py`)

* All 21 view-backed routes now declare their typed page response model and
  `response_model_exclude_unset=True` (the V-01 summary keeps its existing typed model).
* **`fields=` compatibility preserved:** rows are still selected as an allow-list; every typed column is
  optional, so `response_model_exclude_unset=True` emits only selected keys (no null padding). A full
  request emits every column with explicit `null`s. Unknown field → `422 REPORT_FIELD_NOT_ALLOWED`.
* Filters, cursor/limit paging, ordering, error envelopes, and per-route scopes are unchanged (all verified
  by existing P4-2 tests + new cross-view tests). `ROUTE_SCOPES` now derives every route path from the
  catalogue spec (including both exports) instead of hard-coding the generic export path; the generic export
  spec path was aligned to the mounted `/reports/{report}/export` (was `{report_name}`) so
  `contract.endpoint_paths()` names the real path.
* Cost/read scopes preserved: e.g. `reporting.read`-only → 403 on valuation/turnover/profitability and 200 on
  snapshot; V-01 summary still `reporting.cost.view`.

## 3. Summary export (D-13)

`GET /api/v1/reports/stock-ledger-summary/export` · scope **`reporting.export`** · read-only · declared before
the generic `/reports/{report}/export` so it is never shadowed.

| Parameter | Required | Notes |
|---|---|---|
| `date_from`, `date_to` | **yes** | inclusive period bounds; same validation as the summary (`REPORT_DATE_RANGE_INVALID` when reversed) |
| `format` | no | `json` (default) or `csv` |
| `item_id`, `location_id`, `class_ref`, `department_ref`, `subsidiary_ref`, `status_id`, `ownership` | no | same filters as `/reports/stock-ledger-summary` |
| `cursor` | no | follow `next_cursor` from a JSON export |
| `limit` | no | 1..500, default 500 (same as the generic export) |

* **JSON:** exactly the `StockLedgerSummaryPage` wire model — `{items, next_cursor, freshness, as_of,
  date_from, date_to, currency_code}` with the same UUID/date/fixed-12dp/`as_of …Z` serialization as the GET
  summary endpoint. `next_cursor` is populated when the page is truncated at `limit` (single page; caller
  follows the cursor like the generic export).
* **CSV:** one row per summary grain with the 24 typed row columns in model order; JSON-safe cell values
  (`null` → empty cell); header + rows only when rows exist (an empty CSV is `""`, matching the generic
  export route's behaviour). CSV exports **one page** (no automatic cursor loop) — same pattern as the
  generic `/reports/{report}/export`; `limit` bounds it.
* **Scope:** `reporting.export` only, deliberately identical to the existing export route (a principal with
  `reporting.read` + `reporting.cost.view` but no `reporting.export` gets 403; an export-only principal can
  export the summary, just as it can already export V-01/valuation through the generic route). The summary
  report endpoint itself remains `reporting.cost.view`.
* **Catalogue:** `derived[0]` now carries `exportable: true` and `export_path:
  "/api/v1/reports/stock-ledger-summary/export"` (`ReportCatalogueDerivedEntry.export_path` additive field).
  `REPORT_ALIASES`/`REPORT_SLUGS` are unchanged (the summary is not a view alias; generic
  `/reports/stock-ledger-summary/export` is not routed — the dedicated route owns it).
* Errors mirror the summary endpoint + export conventions: missing/malformed bounds or bad `format` →
  `422 VALIDATION_ERROR`; reversed range → `422 REPORT_DATE_RANGE_INVALID`; bad filter → `422
  REPORT_FILTER_INVALID`; bad cursor → `400 REPORT_CURSOR_INVALID`; unknown report on the generic export →
  `404 REPORT_NOT_FOUND`.

## 4. Revenue / Revenue Detail — decision and follow-up (no source, no invented data)

NetSuite reference (fetched 2026-12-27):
* **Inventory Revenue Report** — https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2359520.html:
  shows total sales amounts for inventory items and overall revenue; used to view/analyse **sales quantities
  and value** of active, on-hand inventory items.
* **Inventory Revenue Detail Report** — https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2359826.html:
  revenue for a period **by sales transaction**; per transaction it shows item name, date sold, transaction
  number, quantity sold, **sales price** and **total revenue**.

Repo inspection at head 0042:
* No sales-order, sales-invoice, customer-sales-transaction or revenue-recognition table/module exists in the
  16 feature sets (`FS-00..FS-15`); only procurement (purchase orders/receipts/vendor bills) and the
  inventory ledger's fulfilment documents exist. `FS-02 pricing` has **price-list** rows
  (`pricing.item_price` with `unit_price`, price level, qty band, effective dates) and price schedules — these
  are list prices, **not** transaction sales prices or realised revenue.
* Fulfilment posting (`ORDER_FULFILLMENT`, T-12) writes ledger qty at **cost** (`value_base`, `qty_base`);
  `v_stock_ledger.value_txn` is the transaction-currency cost value, not sales revenue.
* `v_inventory_profitability_inputs` already exposes `0::numeric(38,12) AS revenue_base`; `v_inventory_turnover_inputs`
  is COGS/quantity only. `item_master.item` has `deferred_revenue_account_ref` / `revenue_recognition_template`
  metadata fields only (no GL or revenue postings).

**Decision:** do **not** add `/reports/revenue` or `/reports/revenue-detail` routes, and do **not** derive
"revenue" from price lists × fulfilled quantity (that would be an unearned, policy-invented number and is not
what the NetSuite reports show). Profitability remains a COGS/quantity input report with the explicit zero
`revenue_base` placeholder; its name/DTO are unchanged.

**Follow-up (needs a product/finance decision + source data):** add a sales-transaction/revenue source (e.g.
an FS-16 sales order/invoice or external revenue feed) with item, date sold, transaction number, quantity
sold, sales price and total revenue, then add read models/routes for Inventory Revenue (aggregate) and
Revenue Detail (per transaction), replacing the profitability `revenue_base` placeholder and updating the
catalogue/contracts. Until then the deferred status is recorded here and pinned by tests (404 + zero
placeholder).

## 5. Request-time aggregation / benchmark — decision note

The period summary remains computed at request time from `reporting.v_stock_ledger` (date-prefix +
`ON_HAND`), with `as_of` = computation instant and `freshness` describing the live source view. No new
materialised view/table was added (no migration), and **no benchmark/EXPLAIN evidence was collected** for
pilot volumes — a synthetic volume test would not represent production cardinality/index state. Decision:
accept request-time aggregation at pilot/current volume; if history or tenant volume grows, run a real
benchmark on representative data and then consider a period-summary read model/refresh job (P4-4/D-01
follow-up) — record evidence before materialising. The existing 21-view contract and refresh job are
unchanged.

## 6. Role-level data scopes and `include_descendants`

`ReportService._data_scope_columns` (`app/modules/reporting/service.py`) now:

* Selects `platform.user_data_scope` rows for the acting `app_user_id` **and** rows attached to the user's
  currently effective `platform.user_role` assignments (`effective_from <= now()` and `effective_to IS NULL OR
  effective_to > now()`), mirroring the auth/membership resolution and item-master `_location_data_scope_ids`
  (role + user rows combine; ANY within a scope type; AND across types).
* For `LOCATION` rows with `include_descendants=true`, expands each value through FS-03
  `LocationResolver.expand_location_scope` (tenant-scoped recursive location hierarchy, max depth 10,
  includes inactive descendants). User-level and role-level rows both honour the flag.
* `CLASS` / `DEPARTMENT` / `SUBSIDIARY` have no hierarchy in the repo (flat text line dimensions); their
  values stay exact even when `include_descendants=true` (no widening, no error).
* **Fail closed on bad location values:** malformed UUIDs or valid UUIDs that do not resolve are kept verbatim
  in the scope list (match nothing); an unresolvable root never disappears and widens access. Invalid +
  valid values keep only the valid matches.
* Existing tenant filter + ANY/AND scope semantics + `reporting.cost.view` gating are unchanged; a missing
  scope-row set still means unrestricted. Both `reporting.v_*` queries (`_filters`) and the period summary
  (which receives the resolved scope) use the same logic.
* **Precedence note:** this follows the actual auth/membership + item-master enforcement (role and user rows
  combine); the unused `effective_data_scopes()` helper's docstring says "user-level wins per dimension" —
  reporting does not implement that aspirational override. Flagged for the platform owner.

**Known pre-existing limitation (unchanged, documented + pinned by test):** data scopes are row filters only
where the report view exposes the dimension column. `class_ref`/`department_ref`/`subsidiary_ref` exist only
on V-01 `v_stock_ledger` (and the period summary built over V-01); the other 19 views carry none of them, so a
CLASS/DEPARTMENT/SUBSIDIARY-scoped principal is still unfiltered on those views. `location_id` is absent on
V-11 turnover, V-12 profitability, V-15 purchase-history, V-16 manufacturing-workbench and V-18
serial-history (V-18 has only from/to locations), so LOCATION scopes are not applied there. This is the same
fail-open gap as before this slice (role scopes were previously ignored everywhere, so no previously-honoured
filter was removed); closing it needs a signed decision to either fail-close reports that cannot express the
scope or add the dimension columns/filters (e.g. join location via work order/WIP, serial from/to, PO
locations). Recommended follow-up; not silently changed here to avoid breaking existing scoped users.

## 7. Tests and evidence (disposable PostgreSQL 17, head 0042)

All runs on a disposable local Postgres 17 cluster (`127.0.0.1:55449`, DB `inventory`, `alembic upgrade head` →
`0042_source_document_registry`), rolled back per test; container/cluster removed at the end.

**New/changed tests** (`app/modules/reporting/tests/`, `app/tests/integration/reporting/`):

* `test_reporting_typed_rows.py` (**11 passed**, no DB): every remaining view has a row/page model with exact
  column order + type category (uuid/text/date/timestamptz/bool/int/decimal12/numeric/jsonb list/dict) from a
  static 350-column map; every view-backed route declares its typed page + `response_model_exclude_unset`;
  `ReportPage` unused but importable; all optional projection behaviour + `extra=forbid` drift guard;
  `NumericString`/`DecimalString` fixed-point serialization; summary export JSON parity with the typed page
  and CSV columns/nulls/empty behaviour; summary export route order/scope/catalogue; no revenue routes and
  the profitability placeholder.
* `test_reporting_typed_pages.py` (**4 passed**, real DB): seeds one real row per remaining view (real
  `LedgerService` postings for balance/snapshot/activity + minimal guarded base-table rows for costing, ATP,
  planning, procurement, manufacturing, lot, serial, consignment, quality, ATB; matviews refreshed) and hits
  **all 21 remaining view endpoints**: every response validates as its typed page with exactly the live
  `pg_attribute` columns and type formats; `fields=` projection exact keys (no padding) + unknown field 422
  on every endpoint; real-value checks per view (fixed 12-dp decimals, `in_transit="0"` non-scientific,
  `+00:00` timestamps, ISO dates, bool/int/bigint, `per_level` list, `result_summary` dict); cursor paging on
  open-commitments; filters on valuation; read-only 403 on cost reports; tenant isolation; summary export
  end-to-end (JSON equals GET summary apart from `as_of`; CSV equals typed rows; filters; cursor/limit paging;
  empty period; validation errors; export-scope checks; generic export unchanged); Revenue routes 404 +
  profitability zero placeholder with real COGS.
* `test_reporting_data_scopes.py` (**4 passed**, real DB): role-level LOCATION scope restricts stock-ledger,
  snapshot and period summary; `include_descendants=true` expands root→child→grandchild and excludes an
  unrelated location; `include_descendants=false` is exact; expired and future-dated role assignments do not
  grant scopes; user+role rows union; user-only descendants; malformed/non-existent/ mixed location values
  fail closed; role-level CLASS exact (no hierarchy), AND across LOCATION+CLASS; the documented absent-column
  views/limitation pinned against live columns.
* `test_available_to_build_passthrough.py` (**3 passed**; was 2 passed / 1 failed): fixed the known
  pre-existing ATB failure by using recent `occurred_at` values inside the current `outbox_event` month
  partition (plus dynamic `as_of`) instead of the hard-coded 2026-10-22 date; all ordering/isolation/column
  assertions preserved (no weakening).
* `test_reporting_period_summary.py` / `test_reporting_catalogue.py` / `test_reporting_views_db.py`: updated
  for `derived.exportable=true`+`export_path`, two export routes, `endpoint_paths()` 25, typed pages for the
  remaining views (11 + 13 + 9 + 5 = 38 module tests incl. DB view tests).

**Reporting suites (DB-backed):** `pytest app/modules/reporting/tests app/tests/integration/reporting
app/tests/unit/reporting app/tests/invariants/test_reporting_readonly.py -o addopts=''` → **67 passed**
(reporting per-file: period summary 13, catalogue 9, views DB 5, typed rows 11, typed pages 4, data scopes 4,
ATB passthrough 3, reporting API 5, stock-ledger 9; unit/invariant reporting 4). The previously known ATB
failure is now **passing**, so the reporting suite is fully green (no deselections).

**Adjacent/regression checks:** `app/tests/unit` (TEST_DB_PROFILE=skip) → all passed (no failures);
`app/tests/invariants` → all passed (1 pre-existing skip); `item_master/test_fs01_guards.py` +
`platform_extras/test_custom_fields_and_scopes.py` → 9 passed; `app/tests/contracts` → **159 passed** after
`p4-residual` finished regenerating the runtime/aggregate artifacts; `test_r5_must_fixes.py` → 7 passed;
`test_mcp.py` → 9 passed; `ruff check` on reporting paths → clean; `mypy app` → success (293 files).
`p4-residual` updated the one out-of-scope count in `test_mcp.py:308` (reports paths 23→24) and the
`reporting.readmodels` fragment/runtime/aggregate; all contract tests are green at handoff. No test weakening;
the only changed old assertion values are counts/paths affected by the new route/typed envelopes and the ATB
timestamps.

## 8. Files changed (this slice)

| File | Change |
|---|---|
| `app/api/schemas/reporting.py` | `TypedReportRow`, `NumericString`, 20 row + 20 page models, `TYPED_VIEW_MODELS`, `ReportCatalogueDerivedEntry.export_path`, docstrings; `ReportPage` retained; `StockLedgerRow` now inherits `TypedReportRow` |
| `app/api/routers/reporting/router.py` | typed response models + `response_model_exclude_unset=True` on all 21 view routes; new `GET /reports/stock-ledger-summary/export` + `_summary_export_body`; `ROUTE_SCOPES` from spec paths |
| `app/modules/reporting/catalogue.py` | summary export `EndpointSpec`, generic export spec path aligned to `{report}`, `DerivedReportSpec.export_path`, derived `exportable=True`/`export_path` |
| `app/modules/reporting/service.py` | role-level + `include_descendants` data scopes (`_data_scope_columns`, `_expand_location_scope`); catalogue `export_path` |
| `app/modules/reporting/tests/test_reporting_typed_rows.py` | **new** 11 pure tests |
| `app/modules/reporting/tests/test_reporting_catalogue.py`, `test_reporting_views_db.py`, `test_reporting_period_summary.py` | count/catalogue/typed-page updates |
| `app/tests/integration/reporting/test_reporting_typed_pages.py` | **new** 4 DB tests (all views, real rows, projection, paging, filters, export, revenue, scopes) |
| `app/tests/integration/reporting/test_reporting_data_scopes.py` | **new** 4 DB tests (role scopes, descendants, fail-closed, documented limitations) |
| `app/tests/integration/reporting/test_available_to_build_passthrough.py` | ATB test-only partition-window fix |
| `inventory-data-model/phase4/reporting.md` | this P4-2b record |

Not edited by this task: contracts (`app/contracts/**`, `contracts/openapi/**`, `deployment/**`), design,
migrations, tools, baseline/model counts, feature-sets. `p4-residual` regenerated the contract artifacts
(see §9).

## 9. Contract / runtime impact (for lead + p4-residual regen)

* **New route:** `GET /api/v1/reports/stock-ledger-summary/export` (`reporting.export`, operation
  `fs15_get_api_v1_reports_stock-ledger-summary_export`, `x-required-scopes: ["reporting.export"]`,
  `x-implemented: true`). Reporting fragment: **26 paths / 26 ops** (was 25/25); router has 26 routes.
* **Changed response schemas (21 view routes):** `ReportPage` → typed `*Page` (`StockLedgerPage` unchanged;
  `InventoryBalancePage`, `InventoryValuationPage`, `InventoryValuationDetailPage`, `InventorySnapshotPage`,
  `NegativeInventoryPage`, `OpenCommitmentsPage`, `BackordersPage`, `PendingFulfillmentPage`,
  `InventoryActivityDetailPage`, `TurnoverInputsPage`, `ProfitabilityInputsPage`, `AtpWorkbenchPage`,
  `PlanningWorkbenchPage`, `PurchaseHistoryPage`, `ManufacturingWorkbenchPage`, `LotExpiryPage`,
  `SerialHistoryPage`, `ConsignedBalancePage`, `QualityInspectionStatusPage`, `AvailableToBuildPage`); the
  V-01 summary keeps `StockLedgerSummaryPage`. `ReportPage` remains in the schema module but has zero
  runtime/aggregate references.
* **Catalogue:** `ReportCatalogueDerivedEntry` gains additive `export_path`; derived entry carries
  `exportable: true`, `export_path: "/api/v1/reports/stock-ledger-summary/export"`.
* **`contract.endpoint_paths()`** 24→25 (new summary export; generic export path now `{report}`).
* **Regenerated state (by `p4-residual`, verified read-only):** reporting fragment **26/26** (`--check`
  stale:false); `deployment/runtime.openapi.json` **988 paths / 1,266 ops**; aggregate
  `contracts/openapi/openapi.json` **988 / 1,266**; `contract_runtime_diff` ok (0 mounted-not-declared, 0
  skeletons); report paths **24**; typed page refs present; `ReportPage` 0. (Totals include concurrent
  changes by other Phase 4 agents; the reporting delta is +1 path/+1 op; prior P4-2 reporting surface was
  25/25.)
* Out-of-scope updates handled by `p4-residual`: `test_mcp.py:308` reports paths 23→24 (now 24); full
  contracts suite **159 passed**; `test_mcp.py` 9 passed. No `feature-sets.json`/`design`/baseline/model edits
  by this task.

## 10. Risks / residual (explicit)

1. **Scope dimension gaps (pre-existing, unchanged):** CLASS/DEPARTMENT/SUBSIDIARY scopes are only enforced
   on V-01 stock-ledger and the summary; LOCATION is not enforced on V-11/V-12/V-15/V-16/V-18 (no
   `location_id` column). See §6; recommended follow-up: fail-close or add dimensions.
2. **Role/user precedence:** reporting unions role and user scope rows (matches auth membership + item-master
   enforcement); the unused `effective_data_scopes()` docstring's "user-level wins per dimension" is not
   implemented. Needs platform-owner confirmation if a different precedence is intended.
3. **Revenue / Revenue Detail remain absent** (no sales-revenue source). Profitability's `revenue_base` is a
   zero placeholder, not revenue; follow-up in §4. No fake report added.
4. **Request-time aggregation** not benchmarked/materialised; revisit with real volume evidence (§5).
5. **Summary export** is one page (JSON `next_cursor`/CSV `limit` row cap, no auto-pagination loop) and
   requires `reporting.export` only (same as the generic export route; an export-only principal can export
   cost-bearing reports). `fields=`/`total` are not supported on summary endpoints (same as P4-2).
6. **Typed-row drift:** explicit DTOs + `extra="forbid"` + live-column tests mean a future view column
   change must update the row model + static map + contract (this is intentional; no silent untyped
   fallback). `ReportPage` stays exported but unused.
7. **JSONB/aggregate column shapes** are typed to their canonical writers (`per_level` list, `result_summary`
   dict); malformed legacy/event rows would fail response validation (signals bad data rather than
   silently passing it through). Unconstrained numeric columns keep source scale (`"2"` vs
   `"2.000000000000"`) but are always fixed-point strings (no scientific notation); fixed `numeric(38,12)`
   columns are always 12-dp.
8. **No NetSuite parity claim** for revenue/profitability, GL/FX/Multi-Book, or the existing period-summary
   mappings; Revenue pages were fetched only to define the deferral.
9. **ATB test** fix is test-only and uses current-month outbox partitions; if a DB is left migrated for
   months without maintenance, partition-window assumptions in other outbox tests could still bite (out of
   scope; no outbox maintenance exists today).
10. **No migration / no production DB / no commit**, aggregate/runtime regeneration is owned by
    `p4-residual`; `verification/evidence/RESIDUALS/contract-runtime-diff.json` was refreshed by the current
    contract state (see p4-residual handoff).

---

# P4-2c — D-13 residual closure: fail-closed data scopes, Revenue confirmation, export continuation, aggregation note

**Owner:** `p4-reporting-c` (task-57) · **Date:** 2026-12-28 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–4 tree; head **`0042_source_document_registry`**
(no migration by this task; migration `0043_partition_defaults` is owned by `p4-partition`, untouched).
**Authority:** P4-2/P4-2b above; `GAP-REMEDIATION-PLAN.md` M-11 / D-13 / I-10; `RESIDUAL-REGISTER.md` D-13 row;
review 17 §4/§7; FS-15 DM-RPT-03/DM-RPT-04.
**Guardrails:** no commit/push; no production DB; `inv-s0-gate` untouched; disposable PostgreSQL 17 only
(local Homebrew PG 17.10 cluster at `127.0.0.1:55497`, DB `inventory`, `alembic upgrade 0042_source_document_registry`;
the earlier disposable Docker container `inv-p4-rep2-pg` was removed when the shared Docker VM filled up, and the
suites were re-run green on the local cluster); **no migration, no contracts/feature-sets/design/tools/baseline edits,
no route/scope/DTO change** (see §6/§7); read-only reporting surface; no new tables/views/columns.

This closes the D-13 residual items left by P4-2/P4-2b. The prior sections are kept as the delivery record;
where this section changes an earlier documented limitation it says so explicitly.

## 1. Fail-closed data-scope enforcement (supersedes P4-2b §6 limitation and §10.1)

**Rule implemented.** `ReportService._filters` now resolves the principal's effective data scopes first and calls the
new pure helper `unenforceable_scope_types(columns, scope)` (`app/modules/reporting/service.py`). If the principal
has a non-empty scope of a type whose dimension column is not present in the target view, the request is denied
**before any row query** (and before filter validation) with HTTP **403** problem+json:

```json
{"code": "REPORT_SCOPE_UNENFORCEABLE", "status": 403,
 "message": "report 'v_inventory_turnover_inputs' cannot be constrained by LOCATION data scope; access denied",
 "details": [{"view": "v_inventory_turnover_inputs", "scope_types": ["LOCATION"],
              "reason": "view_lacks_scope_dimension"}]}
```

* **Scope of the check is general, not LOCATION-only.** Any scope type the view cannot express fails closed:
  * **LOCATION** is unenforceable on **V-11 `v_inventory_turnover_inputs`**, **V-12
    `v_inventory_profitability_inputs`**, **V-15 `v_purchase_history`**, **V-16 `v_manufacturing_workbench`** and
    **V-18 `v_serial_history`** (these five carry no single `location_id` column; V-18 has only nullable
    `from_location_id`/`to_location_id`). The other 16 views carry `location_id` and stay location-filtered.
  * **CLASS / DEPARTMENT / SUBSIDIARY** columns exist only on **V-01 `v_stock_ledger`** (and the period summary /
    summary export computed over V-01). The other 20 views therefore now deny a principal carrying any of those flat
    dimension scopes instead of returning unfiltered rows. (V-01/summary enforce all four dimensions.)
  * An **unknown** scope type (no column mapping) is also unenforceable (fail closed); empty scope values / no scope
    rows still mean unrestricted, and a missing `app_user_id` (service principal) remains unrestricted as before.
    The period summary SQL (`build_summary_sql`) rejects an unmapped scope type with the same 403 rather than
    silently skipping it.
  * `include_descendants` is resolved before the check and cannot make an unenforceable view enforceable; it only
    widens the value set of a LOCATION scope on views that do carry `location_id`.
* **Where enforced:** every view query goes through `ReportService.query` → `_filters`, so the rule covers all 21
  view-backed report/search routes, both shared endpoints, the generic `GET /reports/{report}/export` (JSON and CSV),
  and the service/contract facade (`query_view`/`export_view`). The period summary `GET /reports/stock-ledger-summary`
  and `GET /reports/stock-ledger-summary/export` run over `v_stock_ledger` and keep enforcing all four dimensions.
* **Positive path unchanged:** an unscoped principal reads every view (the five location-less views return their
  real rows); existing location-scoped principals keep working on the 16 location-bearing views and the summary;
  explicit `item_id`/`location_id`/etc. filters, cursor paging and `fields=` are unchanged.
* **Why fail-closed rather than adding a dimension now:** the repo views are created by migration `0029` (and
  refreshed by `0030`); this task is explicitly no-migration and head 0042 plus `0043_partition_defaults` is owned by
  `p4-partition`. A safe dimension is also not a mechanical add:
  * V-11/V-12 aggregate `costing.cost_ledger_entry` joined `costing.item_cost` at **(item, period)** grain; `item_cost`
    does carry `location_id`, but adding it would change the row grain (to item+location+period) and the typed DTOs.
  * V-15 spans `purchase_order` (header and line each have a nullable `ship_to_location_id`) and receipt lines
    (`location_id`, nullable); there is no single unambiguous location for a PO/receipt/bill row.
  * V-16 `work_order` has only a nullable `wip_location_id` (WIP location, not a WO location); no WO location column.
  * V-18 `serial_number_history` has two nullable locations (`from_location_id`, `to_location_id`); the current
    location lives on `serial_number.current_location_id` and is not selected. Filtering from-OR-to would be
    ambiguous and would still expose the other location's code in the row.
  * A future additive migration could add location column(s) (and for V-11/V-12 change/augment the grain); once a view
    exposes the dimension the same rule applies automatically and the 403 disappears for that view.
* **Pre-existing filter-surface quirk (left unchanged to avoid a route/contract change):** the catalogue filter list
  for `/reports/turnover` (and the `location_id` query parameter on `/reports/turnover` and
  `/reports/manufacturing-workbench`) names a column those views do not expose. An **unscoped** caller passing
  `location_id` there still gets `422 REPORT_FILTER_NOT_ALLOWED`; a scoped caller now gets the 403 above first.
  Recommended follow-up: drop the dead `location_id` filter/param in a contract-regen window.

## 2. Role/user scope precedence (confirmed; supersedes P4-2b §10.2)

The rule is **union within a dimension, AND across dimensions**, with no user-overrides-role precedence:

* **Effective roles:** `platform.user_role` rows for the user with `effective_from <= now()` and
  (`effective_to IS NULL OR effective_to > now()`). Expired and future-dated assignments contribute no scope rows.
* **Combination:** scope rows where `user_id = app_user_id` (user-level) and rows where `role_id` is one of those
  effective roles (role-level) are combined per scope type and deduplicated — **ANY/OR within the same scope type**
  (user-level does not replace or intersect role-level values). Different scope types are **ANDed** at the row level.
  `include_descendants` is honoured per row: LOCATION values expand via FS-03
  `LocationResolver.expand_location_scope` (tenant-scoped hierarchy); CLASS/DEPARTMENT/SUBSIDIARY are flat text and
  stay exact. Unresolvable/malformed LOCATION values stay verbatim (match nothing; cannot widen access). No scope
  rows at all = unrestricted.
* **Consistency check (platform, not changed here):** this follows `AuthRepository.data_scopes` (union of user + role
  rows) and `ItemMasterService._location_data_scope_ids` (union of user + role rows). Their effective-date handling
  differs slightly: `auth.data_scopes` selects role rows with no effective-date predicate; item-master checks
  `effective_to` only; reporting checks both `effective_from` and `effective_to` (matching the auth role/scope
  resolution `_roles_and_scopes`). Flagged for the platform owner.
* **Unused helper mismatch:** `app/core/security/tenant_context.py::effective_data_scopes()` is not called by the
  live request path (definition + one unit test only) and its docstring/test assert "user-level wins per dimension".
  Reporting deliberately does **not** implement that aspirational override; it follows the actual auth/item-master
  union. If product wants user-level override or intersection, that must be decided platform-wide first and reporting
  would then mirror it. Flagged for the platform owner.

## 3. Revenue / Revenue Detail — deferral confirmed (no revenue source, no invented data)

Re-inspection at head 0042 confirms the P4-2b rationale:

* `app/modules/` has no sales-order, sales-invoice, customer-sale, GL or revenue-recognition module; the 16 feature sets
  cover procurement and the inventory ledger only. `pricing` is price lists (`pricing.item_price`/price schedules) —
  list prices, not transaction sales prices or realised revenue.
* Fulfilment postings write ledger quantity at **cost** (`value_base`, `qty_base`); `v_stock_ledger.value_txn` is the
  transaction-currency cost value, not sales revenue. `item_master.item.deferred_revenue_account_ref` /
  `revenue_recognition_template` are metadata fields only.
* `v_inventory_profitability_inputs.revenue_base` remains `0::numeric(38,12)` (explicit placeholder), and
  `v_inventory_turnover_inputs` is COGS/quantity only.

**Decision:** keep Revenue / Revenue Detail deferred; no `/reports/revenue`, `/reports/revenue-detail`,
`/reports/inventory-revenue*` routes, aliases, slugs or catalogue entries are added, and revenue is **not** derived
from price lists × fulfilled quantity. Behaviour before/after: plain report paths return 404; generic export paths
return 404 `REPORT_NOT_FOUND`; profitability keeps the zero `revenue_base` placeholder. The deferral and follow-up
(a real sales-transaction/revenue source first, then aggregate + per-transaction read models/routes and replacing the
placeholder) are recorded here and pinned by tests in §6.

## 4. Summary export pagination/limit decision (exact behaviour)

**Decision: single-page HTTP response with an explicit continuation token** (no automatic server-side paging loop, no
silent truncation for CSV). `limit` is 1..500, default **500**; it bounds one page for both formats.

| Format | One response contains | Continuation |
|---|---|---|
| JSON | `StockLedgerSummaryPage` envelope (`items`, `next_cursor`, `freshness`, `as_of`, `date_from`, `date_to`, `currency_code`) | `next_cursor` in body when truncated (and the same value in `X-Next-Page-Token`); follow with same period/filters + `cursor=<token>` |
| CSV | one page of ≤ `limit` rows, 24 typed row columns in model order; empty result = empty body (`""`) | `X-Next-Page-Token` response header when truncated; follow with `?cursor=<token>`; header absent on the final page |

* The header name matches the FS-15 export continuation-token convention (`X-Next-Page-Token`); it is set on both
  formats only when `next_cursor` is non-null. Callers detect completion via `next_cursor == null` (JSON) or the
  absent header (CSV); there is no `total` count.
* `reporting.export` is still the only required scope (independent of `reporting.cost.view`, same as the generic
  export route); the report endpoint and JSON/CSV serialization are unchanged; errors are unchanged
  (`400 REPORT_CURSOR_INVALID`, `422 REPORT_DATE_RANGE_INVALID`, `422 REPORT_FILTER_INVALID`, framework 422 for
  malformed dates/format).
* Summary endpoints still have **no `fields=` projection**; the generic `GET /reports/{report}/export` keeps
  JSON/CSV + `fields=` + cursor/limit (P4-2d adds the same `X-Next-Page-Token` header there and fixes projected
  continuation; see “P4-2d” below).
* The pre-existing `app/tests/integration/reporting/test_reporting_typed_pages.py` expectation that CSV `limit=1`
  returns one row is preserved; the token now lets a CSV caller retrieve the rest instead of losing it.

## 5. Request-time aggregation / benchmark note (supersedes P4-2b §5 "no benchmark/EXPLAIN")

Decision unchanged: **no materialisation / no new table or view**; the period summary is computed live from
`reporting.v_stock_ledger` at request time (tenant + data scope + filters applied before aggregation; `ON_HAND`;
`transaction_date <= date_to` prefix; beginning = lines `< date_from`). `as_of` is the computation instant and
`freshness` describes the live source (`materialized: false`, `max_staleness_seconds: 0`).

**Lightweight plan-shape evidence (not a benchmark):** ran `EXPLAIN (COSTS OFF)` for the generated summary SQL on a
disposable **local Homebrew PostgreSQL 17.10** cluster (`127.0.0.1:55497`, head 0042) with a tiny synthetic tenant
(12 ledger lines, one location, one grain, Nov 2026 period, no ANALYZE/timing). Observed plan shape:

```
Limit
  -> Sort (summary grain)
    -> Subquery Scan on grouped
      -> HashAggregate (Group Key: item_id, location_id, btrim(class/dept/sub))
        -> Nested Loop Left Join (location)
          -> Nested Loop Left Join (item)
            -> Nested Loop
              -> Index Scan using ix_line_item_date on inventory_transaction_line l
                   Index Cond: tenant_id = ... ; Filter: qty_class = 'ON_HAND'
              -> Index Scan using uq_inventory_transaction_tenant_id_id on inventory_transaction t
                   Index Cond: tenant_id = ... ; Filter: transaction_date <= date_to
            -> Index Scan using uq_item_tenant_id_id on item i
          -> Index Scan using uq_location_tenant_id_id on location loc
```

**Honest reading:** the date bound appears as a filter on the joined transaction header while the line side uses
`ix_line_item_date` on `tenant_id` plus the `qty_class` filter; the aggregate groups the tenant's ON_HAND lines up to
`date_to`. Cost therefore grows with the tenant's ledger history up to `date_to` (beginning needs all prior history;
flows are bounded by the period). This plan is from a 12-row fixture and is **not** evidence of pilot/production
latency, cardinality or index behaviour; no p95/SLA target (`FS-15` p95 ≤ 500 ms / 1 s) was measured. Decision: accept
request-time aggregation at pilot/current volume (same as P4-2b), run a representative-volume benchmark before making
any SLA claim or deciding to materialise a period summary / add a refresh-backed read model (P4-4/D-01 follow-up).
Note `DM-RPT-04` ("no request-time full-ledger aggregation") is a **documented deviation** for this computed report:
it aggregates the tenant's `ON_HAND` prefix up to `date_to` on demand; the 21-view contract is unchanged.

## 6. Tests and evidence (disposable PostgreSQL 17.10 local cluster, head 0042)

* **New pure tests** `app/tests/unit/reporting/test_reporting_scope_policy.py` (**7 passed**, no DB):
  `unenforceable_scope_types` matrix (all four dimensions present → none; missing LOCATION; LOCATION present + flat
  dims missing; empty/unspecified scope unrestricted; unknown scope type denied; case normalisation; V-18's
  from/to columns do not satisfy the location dimension); static view-SQL guard (exactly V-11/V-12/V-15/V-16/V-18 lack
  a `location_id` identifier; only V-01 carries `class_ref`/`department_ref`/`subsidiary_ref`); catalogue/Routes
  guard that no Revenue/Revenue Detail alias/slug/endpoint/derived entry exists and summary/generic are the only
  export endpoints; summary SQL accepts all four mapped scope types and **fails closed** (403
  `REPORT_SCOPE_UNENFORCEABLE`) on an unmapped scope type instead of silently skipping it.
* **New real-Postgres tests** `app/tests/integration/reporting/test_phase4_reporting_scope_residual.py` (**5 passed**):
  real `LedgerService` four-location hierarchy + one real seeded row for each of V-11/V-12/V-15/V-16/V-18 (costing,
  PO/receipt/bill, WO/component/WIP, serial/history; matviews refreshed non-concurrent in-transaction):
  1. `test_location_scope_denies_views_without_location_dimension`: unscoped principal reads all five views + generic
     exports with real rows; user-level LOCATION scope (include_descendants=true) → 403 `REPORT_SCOPE_UNENFORCEABLE`
     on all five direct routes and all five generic exports (JSON + CSV), while stock-ledger/snapshot/summary/summary
     export remain 200 and filtered to the L1 subtree; role-level LOCATION scope (include descendants false/true) →
     same 403; expired and future-dated role assignments ignored (200 again).
  2. `test_role_user_precedence_union_within_type_and_and_across_types`: role LOCATION L1 + user LOCATION L4 → union
     `{L1,L4}` on stock-ledger/snapshot/summary (no user override/intersection); role L1 descendants + user L4 → full
     `{L1,L2,L3,L4}`; role LOCATION L1 + user CLASS-B → empty on V-01/summary (AND) and 403 on snapshot with
     `scope_types=["CLASS"]`; role LOCATION L2 + user CLASS-B → exactly the L2/CLASS-B row; V-11 names both missing
     `["CLASS","LOCATION"]`; removing user CLASS restores snapshot filtering by role LOCATION.
  3. `test_flat_dimension_scopes_are_enforced_only_where_views_expose_them`: role CLASS-B → V-01/summary filtered to
     `{L2,L4}`, snapshot + five location-less views 403 `["CLASS"]`; DEPARTMENT DEPT-1 → V-01 `{L1,L2}` (snapshot
     403 `["DEPARTMENT"]`); SUBSIDIARY SUB-1 → V-01 `{L1,L3}` (snapshot 403 `["SUBSIDIARY"]`); CLASS+LOCATION on V-01
     narrows to L2 and V-11 names both.
  4. `test_summary_export_single_page_with_continuation_token_header`: 4-row summary; default CSV = 4 rows, no token;
     CSV `limit=2` = 2 rows + `X-Next-Page-Token`; JSON `limit=2` `next_cursor` == header == CSV token; following the
     cursor returns the remaining 2 rows, no header on the final page, first+second CSV pages reconstruct the full
     ordered export; JSON final page has `next_cursor: null` and no header; CSV `limit=1` stays one row + token; empty
     period CSV `""` / JSON empty envelope with no token; bad cursor 400 `REPORT_CURSOR_INVALID`, bad format 422
     `VALIDATION_ERROR`, reversed range 422 `REPORT_DATE_RANGE_INVALID`; generic export CSV/JSON + `fields=` and JSON
     `next_cursor` unchanged.
  5. `test_revenue_reports_stay_deferred_and_export_paths_404`: runtime catalogue has 21 items, no revenue slug, only
     summary derived entry; four revenue report paths 404; four revenue export paths 404 `REPORT_NOT_FOUND`.
* **Updated** `app/tests/integration/reporting/test_reporting_data_scopes.py` (**4 passed**): existing location,
  descendants, role/user union, expired/future role and bad-location fail-closed tests unchanged; the CLASS test now
  asserts the fail-closed 403 on V-05 (including when LOCATION is also present, and a LOCATION-only role proves V-05
  filters again); the former "absent columns remain unfiltered" pin was replaced by
  `test_dimensions_absent_from_a_view_fail_closed` (CLASS scope denied on snapshot + five location-less views; LOCATION
  scope filters V-05 and denies the five; live-column assertions unchanged).

**Commands / results:**

```
# local disposable PG 17.10 (Homebrew), 127.0.0.1:55497, DB inventory, alembic upgrade 0042_source_document_registry
TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory@127.0.0.1:55497/inventory \
  python3 -m pytest app/modules/reporting/tests app/tests/integration/reporting \
  app/tests/unit/reporting app/tests/invariants/test_reporting_readonly.py -o addopts='' -q
→ 79 passed  (period summary 13, catalogue 9, views DB 5, typed rows 11, typed pages 4, data scopes 4,
              phase4 reporting scope residual 5, ATB passthrough 3, reporting API 5, stock-ledger 9,
              scope policy unit 7, invariant 4). The same suites were green on the disposable Docker PG17 container
              before it was removed when the shared Docker VM filled up (78 at that point, before the summary
              unknown-scope test was added); re-run green on local PG17.10 (79).
python3 -m ruff check app/modules/reporting app/api/routers/reporting app/api/schemas/reporting.py \
  app/tests/unit/reporting app/tests/integration/reporting → All checks passed
```

* No test weakening: the only changed old assertions are the two tests that previously pinned the fail-open
  limitation (now assert 403 fail-closed plus the positive unscoped path). No new route/alias/filter/DTO.
* **Head-0043 re-check:** after `p4-partition` landed `0043_partition_defaults`, a second disposable database in the
  same local PG 17.10 cluster was upgraded fresh to head (`0043_partition_defaults`) and the same reporting command
  re-run → **79 passed**; `app/tests/contracts/test_fs15_readmodel_contracts.py` +
  `test_fs15_provider_contract.py` → **8 passed**. (P4-2c itself adds no migration and does not edit 0043.)
* **Contract impact: none.** `app/contracts/reporting/build_from_app.py --check` → `stale: false`; reporting
  runtime OpenAPI paths match the stored artifact byte-for-byte (the `X-Next-Page-Token` response header is not part
  of the OpenAPI schema; the router docstring/description was deliberately left unchanged so the operation
  description is byte-identical). `tools/export_runtime_openapi.py --check` currently reports the artifact stale only
  for concurrent P4-5a worksheet schema edits (components `Worksheet*`/`Count*`), with **zero path diffs** and no
  reporting diff; lead regen owns that. No migration added by this task (head stays 0042; `0043_partition_defaults`
  is `p4-partition`'s).

## 7. Files changed (this slice)

| File | Change |
|---|---|
| `app/modules/reporting/service.py` | `unenforceable_scope_types()` helper; fail-closed data-scope denial (`403 REPORT_SCOPE_UNENFORCEABLE`) in `_filters` before filter validation/row query; docstrings/comments; `__all__` |
| `app/modules/reporting/summary.py` | `build_summary_sql` fails closed (`403 REPORT_SCOPE_UNENFORCEABLE`) on an unmapped scope type instead of silently skipping it (all four mapped scope types over V-01 unchanged) |
| `app/api/routers/reporting/router.py` | `X-Next-Page-Token` response header on `GET /reports/stock-ledger-summary/export` when the page is truncated (both formats; absent on final page); behavior comment only (no route/param/schema change; docstring restored to keep OpenAPI identical) |
| `app/tests/unit/reporting/test_reporting_scope_policy.py` | **new**: 7 pure tests (helper matrix, view-SQL dimension guard, summary unknown-scope guard, Revenue/catalogue guard) |
| `app/tests/integration/reporting/test_phase4_reporting_scope_residual.py` | **new**: 5 real-PG tests (fail-closed location/role/user, precedence, flat dims, export continuation, Revenue 404) |
| `app/tests/integration/reporting/test_reporting_data_scopes.py` | updated for fail-closed CLASS/DEPARTMENT/SUBSIDIARY/LOCATION behaviour on views lacking the dimension |
| `inventory-data-model/phase4/reporting.md` | this P4-2c record |

Not edited: `app/api/schemas/reporting.py`, `app/modules/reporting/catalogue.py`, `app/modules/reporting/views.py`,
`app/contracts/**`, `contracts/**`, `deployment/runtime.openapi.json`, `feature-sets/**`, `design/**`, migrations,
tools, baseline/model, `PHASE4-STATUS.md` (lead rebases; recommended status text in the task handoff).

## 8. Residual / follow-up (explicit, post-P4-2c)

1. **Location dimension gaps remain structural:** V-11/V-12/V-15/V-16/V-18 now **deny** LOCATION-scoped principals
   (403) rather than leak cross-location rows. Making them usable for location-scoped users needs an additive view
   dimension migration + semantics decision (V-11/V-12 grain change; V-15/V-16/V-18 unambiguous location semantics as
   in §1). Same for CLASS/DEPARTMENT/SUBSIDIARY on the 20 non-V-01 views (denied now).
2. **Role/user precedence** remains union within a dimension + AND across dimensions (confirmed/tested); the unused
   `effective_data_scopes()` helper implements user-override per dimension (its docstring is accurate to that code;
   P4-2d §2) and the auth/item-master effective-date differences need a platform-owner decision (reporting untouched
   unless that decision changes the platform rule).
3. **Filter surface quirk:** dead `location_id` filter/param on `/reports/turnover` and
   `/reports/manufacturing-workbench` (catalogue + router for both; file/line/proposed diff in P4-2d §4) remains
   (422 for unscoped callers); remove in a contract-regen window.
4. **Revenue / Revenue Detail remain deferred** (no sales-revenue source); profitability `revenue_base` is a zero
   placeholder; follow-up requires a real revenue source (product/finance).
5. **Summary and generic export are single-page** (JSON `next_cursor`; both formats `X-Next-Page-Token` header since
   P4-2d §1); no server-side pagination loop; generic `fields=` continuation now works; `fields=`/`total` unsupported
   on summary endpoints; FS-15 `reporting.export_max_rows`/`export_page_size` settings remain unimplemented (P4-2d
   §3; hard cap 500 per page).
6. **Request-time aggregation** remains unbenchmarked at representative volume; the EXPLAIN evidence in §5 is a
   tiny-fixture plan shape only; no materialised period view; `DM-RPT-04` deviation and FS-15 p95 targets unmeasured.
7. **No NetSuite GL/FX/Multi-Book parity**; no migration/commit/prod; `PHASE4-STATUS.md` not edited by this task.

---

# P4-2d — D-13 bounded reporting backlog tranche (task-67)

**Owner:** `backlog-reporting` (task-67) · **Date:** 2026-12-28 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–4 tree; head `0043_partition_defaults` (43 revisions).
**Guardrails:** no migration, no commit/push, no production DB, `inv-s0-gate` untouched; disposable local
PostgreSQL 17.10 cluster (`127.0.0.1:55531`, DB `inventory`, upgraded fresh to head 0043, removed afterwards);
**no route-signature/param/schema/DTO/contract/migration changes** (no contract regen; reporting OpenAPI paths
byte-identical). Only reporting module/router/integration tests and this file changed.

## 1. Generic export continuation header — implemented

Decision: the generic `GET /api/v1/reports/{report}/export` now follows the same single-page + explicit-continuation
semantics as the summary export (`P4-2c` §4), with **no route/param/schema/docstring change**.

| Format | One response contains | Continuation |
|---|---|---|
| JSON | `{items, next_cursor, freshness}` (unchanged) | `next_cursor` in body when truncated; same value in `X-Next-Page-Token` response header; follow with `?cursor=<token>` (plus the same `fields=` if used) |
| CSV | one page of ≤ `limit` rows, header row + requested columns; empty result = empty body `""` | `X-Next-Page-Token` response header when truncated; absent on the final page; follow with `?cursor=<token>` |

* `Limit` remains 1..500 (default 500); `X-Next-Page-Token` is set on **both** formats only when `next_cursor` is
  non-null and is absent on the final page and for an empty result. `reporting.export` remains the only required
  scope (unchanged); 404 `REPORT_NOT_FOUND` and 400 `REPORT_CURSOR_INVALID` behaviour is unchanged.
* **Implementation:** `ReportService.export_view_page()` returns a new `ExportPage(body, media_type, next_cursor)`
  dataclass; the router calls it and sets the header. `ReportService.export_view()` and the
  `app/contracts/reporting/contract.py` facade keep their existing `(body, media_type)` signature/return shape and
  delegate to the new method, so the provider facade is untouched.
* **Projected cursor fix:** `ReportService.query()` previously built `next_cursor` from the selected `fields=`
  columns; if a projection omitted the view ordering key (e.g. `fields=item_id,location_id` on V-01, ordered by
  `transaction_id,line_id`), the cursor encoded null keys and the next page was empty. `query()` now selects the
  ordering columns internally alongside the requested projection and strips them from `items`, so cursors are
  complete for projected pages while `items` still contain exactly the requested keys. This is a
  continuation-correctness fix, not an API shape change.
* The `X-Next-Page-Token` header is not declared in OpenAPI (same as the summary export); the generic export
  operation still has no description and identical parameters/responses (`app/contracts/reporting/build_from_app.py
  --check` → `stale: false`; runtime-vs-artifact diff for all 26 reporting paths = **0**).

## 2. `effective_data_scopes()` docstring — investigated; no edit (docstring is accurate)

The task premise (“docstring claims user-level wins but actual semantics are role/user union”) does **not** match
the code at `app/core/security/tenant_context.py:125`:

* The helper loops over `(role_data_scopes, user_data_scopes)` and assigns `merged[scope_type] = values`, i.e. for
  the **same** dimension the later user-level list **replaces** the role-level list (user-override within a
  dimension; absent dimensions from the other source are kept, so different dimensions combine). Its docstring
  “Merge role-level and membership-level data scopes (user-level wins per dimension)” accurately describes that
  implementation, and `app/tests/unit/platform_security/test_tenant_context.py:157-160` pins it
  (`effective_data_scopes({"LOCATION": ("LOC-1", "LOC-2")}, {"LOCATION": ("LOC-3",)})["LOCATION"] == ("LOC-3",)`).
* The **live reporting path** (`ReportService._data_scope_columns`) is different: it selects user rows **and**
  role rows in one query, so user+role rows **union within a scope type** (ANY) and scope types are **ANDed** across
  dimensions; `AuthRepository.data_scopes` and item-master follow the same union model. The helper is unused by the
  live request path (only `resolve_tenant_context()` calls it, and that function has no non-test callers).
* **Decision:** no docstring/behaviour change in this tranche. Changing the docstring to say “union” would make it
  contradict the code and its unit test, and the file is outside reporting ownership. The remaining question is
  the platform-owner decision in the decision table below: whether the unused helper should be changed to union
  (match live auth/item-master/reporting) or whether the live path should move to user-override. Reporting keeps
  its implemented/tested union semantics until then.

## 3. `reporting.export_max_rows` / `reporting.export_page_size` — investigated; not implemented (ambiguous, conflicts with current contract)

Current behaviour/evidence:

* Neither key is read anywhere in the codebase; `reporting` is not even in `app/core/settings.py`
  `ALLOWED_NAMESPACES`, and `app/seed/data/tenant_settings.json` has no reporting keys (only the DB
  `tenant_setting.namespace` check constraint lists `reporting`). `app/core/tenant_provisioning.py` only mentions
  the `reporting.readmodels.enabled` flag.
* Both export routes declare `limit: int = Query(500, ge=1, le=500)` and the service caps pages at
  `MAX_PAGE = 500` (summary export also clamps to `MAX_PAGE`). The effective behaviour today is **one page of
  ≤ 500 rows per request** with cursor continuation, and the OpenAPI schema exposes `maximum: 500`.
* `feature-sets/FS-15.md` §8 specifies `reporting.export_max_rows` default `100000` (“Hard cap per export; larger
  exports must page”) and `reporting.export_page_size` default `10000` (“Default page size for export endpoint”),
  while §5 `export_view` says “streams a bounded page of rows (max `reporting.export_max_rows`)”. The documented
  default page size (10000) is **larger than the current route/schema ceiling (500)**, so honouring it requires
  changing the export route `limit` default/maximum and the service export cap — an OpenAPI/contract change —
  plus adding the `reporting` namespace and the two setting definitions to the settings catalogue/seed.
* Genuinely ambiguous points: (a) whether `export_max_rows` caps **one response page** or **cumulative rows across
  a cursor chain** (the current cursor is a stateless keyset token with no exported-count state); (b) whether the
  caps apply to the summary export too; (c) whether exceeding a configured cap clamps silently or returns 422;
  (d) whether the 500-row global `MAX_PAGE` stays for non-export queries.
* **Decision:** do not implement in this bounded tranche (would require API-shape/config/contract changes and an
  owner decision). **Proposed minimal future semantics** for owner sign-off: declare both settings under a new
  allowed `reporting` namespace (defaults 100000 / 500 or 10000 per decision); keep non-export `MAX_PAGE = 500`;
  introduce an export-only page ceiling where `limit = min(requested limit, export_page_size default, ...)` and
  `export_max_rows` bounds one response page (422 or clamp on larger `limit` — owner choice); apply the same rule
  to generic and summary exports; if a cumulative cap across pages is wanted, encode/validate the count in the
  continuation token/state (larger design). Until decided, the only enforced cap is 500 rows per page.

## 4. Dead `location_id` filter/param on turnover + manufacturing-workbench — investigated; no signature change

Exact current locations (before any fix):

* `app/modules/reporting/catalogue.py:121-122` — `/reports/turnover` (`v_inventory_turnover_inputs`) advertises
  `filters = ("item_id", "location_id", "period_from", "period_to")`; V-11 exposes **no** `location_id` column
  (`app/modules/reporting/views.py:205-217`).
* `app/modules/reporting/catalogue.py:136-137` — `/reports/manufacturing-workbench` (`v_manufacturing_workbench`)
  advertises `filters = ("location_id", "assembly_item_id", "status", "shortage_only")`; V-16 exposes **no**
  `location_id` column (`app/modules/reporting/views.py:305-333`). (The task noted only the router for this path;
  the catalogue entry is dead too.)
* `app/api/routers/reporting/router.py:352` — `location_id: str | None = None` on the `turnover()` route.
* `app/api/routers/reporting/router.py:467` — `location_id: str | None = None` on the `manufacturing_workbench()`
  route.
* Cause: `ReportService._filters` computes `allowed = {name for name in FILTER_COLUMNS if FILTER_COLUMNS[name] in
  columns}`; with no `location_id` column the filter is not in `allowed`, so passing it raises 422
  `REPORT_FILTER_NOT_ALLOWED` (`details.filter = "location_id"`). A caller scoped by LOCATION hits the fail-closed
  403 `REPORT_SCOPE_UNENFORCEABLE` first (scope enforcement precedes filter validation).

Verified against the disposable DB (probe test, removed afterwards):

* unscoped `GET /api/v1/reports/turnover` → 200; with `?location_id=<l1>` → **422** `REPORT_FILTER_NOT_ALLOWED`
  `"filter 'location_id' is not allowed for v_inventory_turnover_inputs"`.
* unscoped `GET /api/v1/reports/manufacturing-workbench` → 200; with `?location_id=<l1>` → **422**
  `REPORT_FILTER_NOT_ALLOWED` `"filter 'location_id' is not allowed for v_manufacturing_workbench"`.
* LOCATION-scoped caller `GET /api/v1/reports/turnover?location_id=<l1>` → **403** `REPORT_SCOPE_UNENFORCEABLE`
  (`view_lacks_scope_dimension`), not 422.

**Proposed fix (owner sign-off + contract-regen window; NOT applied in this tranche):** remove the dead parameter
from the catalogue and router (FastAPI ignores unknown query params afterwards, so a stale caller would get 200
instead of 422 — acceptable once documented, or add an explicit reject in a later contract):

```diff
--- a/app/modules/reporting/catalogue.py
+++ b/app/modules/reporting/catalogue.py
@@ -119,7 +119,7 @@
        ("item_id", "location_id", "transaction_id", "bin_id", "lot_id", "serial_id", "date_from", "date_to"),
        cost=True, title="Inventory activity detail"),
     _e("/reports/turnover", "v_inventory_turnover_inputs", REPORT_COST,
-       ("item_id", "location_id", "period_from", "period_to"), cost=True, title="Turnover inputs"),
+       ("item_id", "period_from", "period_to"), cost=True, title="Turnover inputs"),
      _e("/reports/profitability", "v_inventory_profitability_inputs", REPORT_COST,
        ("item_id", "category_id", "period_from", "period_to"), cost=True, title="Profitability inputs"),
      _e("/reports/lot-expiry", "v_lot_expiry", REPORT_READ,
@@ -134,7 +134,7 @@
     _e("/reports/purchase-history", "v_purchase_history", REPORT_READ,
        ("vendor_id", "item_id", "date_from", "date_to", "purchase_order_id"), title="Purchase history"),
     _e("/reports/manufacturing-workbench", "v_manufacturing_workbench", REPORT_READ,
-       ("location_id", "assembly_item_id", "status", "shortage_only"), title="Manufacturing workbench"),
+       ("assembly_item_id", "status", "shortage_only"), title="Manufacturing workbench"),
     _e("/reports/planning-workbench", "v_planning_workbench", REPORT_READ,
        ("plan_id", "item_id", "location_id", "action_type", "status"), title="Planning workbench"),
     _e("/reports/atp-workbench", "v_atp_current", REPORT_READ,

--- a/app/api/routers/reporting/router.py
+++ b/app/api/routers/reporting/router.py
@@ -349,7 +349,6 @@
     service: ServiceDep,
     _: Cost,
     item_id: str | None = None,
-    location_id: str | None = None,
     period_from: str | None = None,
     period_to: str | None = None,
     cursor: str | None = None,
@@ -464,7 +463,6 @@
 async def manufacturing_workbench(
     service: ServiceDep,
     _: Read,
-    location_id: str | None = None,
     assembly_item_id: str | None = None,
     status: str | None = None,
     shortage_only: bool | None = None,
```

Also requires regenerating `app/contracts/reporting/openapi.fragment.json` + `deployment/runtime.openapi.json` /
aggregate OpenAPI (only `location_id` parameter removal on these two operations) and updating any contract/MCP
parameter expectations. Alternative (owner/product + additive migration): add a semantically valid location
dimension to V-11/V-16 (V-11 grain would change to include location; V-16 needs a WO/component location
semantics decision) and wire the filter/scope through — out of scope for a bounded tranche.

## 5. D-13 decision table (concise)

| D-13 topic | Current behaviour / evidence | Implementable without product decision | Needs owner sign-off |
|---|---|---|---|
| **Revenue / Revenue Detail** | No sales-order/invoice/revenue/GL source; `/reports/revenue`, `/reports/revenue-detail`, `/reports/inventory-revenue*` (and exports) → 404; no catalogue/slug/alias; profitability `revenue_base` is `0::numeric(38,12)` placeholder. Pinned by `test_revenue_reports_stay_deferred_and_export_paths_404` + typed-pages test. | Nothing real: no fake report, do not derive revenue from price lists × fulfilled qty. | Product/finance: add a real sales-transaction/revenue source first, then read models + routes + replacing the placeholder. |
| **Non-location V-11/V-12/V-15/V-16/V-18 and flat-dim views** | Fail-closed: scoped principal gets 403 `REPORT_SCOPE_UNENFORCEABLE` when the view lacks the dimension (LOCATION on V-11/12/15/16/18; CLASS/DEPARTMENT/SUBSIDIARY on all but V-01/summary; unknown scope types; summary unknown scope). Already implemented/tested (`test_phase4_reporting_scope_residual.py` §1/§3). | No further change without a dimension decision; keep 403 (safe). | Additive view-dimension migration + semantics decision (V-11/V-12 grain; V-15/V-16/V-18 location meaning; flat dims on other views) + contract regen, or keep 403 for scoped principals. |
| **Dead `location_id` params** | `/reports/turnover` + `/reports/manufacturing-workbench` echo `location_id` in catalogue/router but views lack the column; unscoped callers get 422 `REPORT_FILTER_NOT_ALLOWED`; scoped callers get 403 first. Probe output in §4. | No: removing the param changes OpenAPI/route signature; documented diff ready (§4). | Sign off removing dead param from catalogue+router in a contract-regen window (proposed diff §4) vs adding location dimensions via migration. |
| **Role/user union vs `effective_data_scopes()`** | Live reporting/auth/item-master union user+role rows within a type (ANY), AND across types; `effective_data_scopes()` helper actually **user-overrides** role within a type (docstring accurate; unit test pinned), unused in live path. P4-2c §2 + P4-2d §2. | No code change in reporting; union semantics already tested. | Platform owner: align unused helper to union or change live paths to override (and auth/item-master effective-date predicates). |
| **Generic export continuation** | **Implemented (P4-2d §1):** `X-Next-Page-Token` on JSON+CSV when truncated, absent final/empty; JSON `next_cursor` == header; CSV `fields=` cursor now complete; `export_view` facade unchanged; no OpenAPI change. | Done; no remaining decision. | None. |
| **Export caps (`reporting.export_max_rows` / `export_page_size`)** | Unimplemented/unread; `reporting` absent from settings allow-list/seed; both export routes and service hard-cap 500 rows/page; FS-15 §8 says 100000/10000, conflicting with route `limit` le=500. P4-2d §3. | No: requires settings catalogue + route/OpenAPI limit change + semantics decision. | Decide setting ownership/defaults, page-vs-cumulative cap, clamp-vs-422, summary applicability, and accept contract regen; proposed semantics §3. |
| **Request-time aggregation benchmark** | Summary aggregates `reporting.v_stock_ledger` live at request time; only tiny-fixture `EXPLAIN (COSTS OFF)` plan-shape evidence (12 rows, no timing/p95); `DM-RPT-04` documented deviation; no benchmark at representative volume. P4-2c §5. | No code change; pilot-volume acceptance stands. | Decide whether a representative-volume benchmark is required before release/SLA claim and whether to add a materialised period read model/refresh job. |
| **NetSuite GL / FX / Multi-Book parity** | Repo has no GL, no Multi-Book, no per-subsidiary primary currency, no cash-sale/standalone-invoice docs; summary values are tenant base currency over `ON_HAND` ledger facts, mapping labelled a repo definition. P4-2 §4.2/§8.8. | No parity claim; keep labelled repo semantics. | Finance/product decision if GL account balances, FX transaction-currency reporting or Multi-Book semantics are in scope (new data sources + read models). |

## 6. Tests and evidence (disposable local PostgreSQL 17.10, head 0043)

* Disposable cluster: `initdb` + `pg_ctl` on `127.0.0.1:55531` (Homebrew PG 17.10), DB `inventory`, auth trust,
  `LC_ALL=C`; `alembic -c alembic.ini upgrade head` → `0043_partition_defaults`; cluster stopped and directory
  removed after the run. No Docker containers created; `inv-s0-gate` untouched.
* New test `test_generic_export_continuation_header_and_fields_projection` in
  `app/tests/integration/reporting/test_phase4_reporting_scope_residual.py` (real PG): 4 seeded stock-ledger rows;
  full JSON/CSV page has all 4 rows and no `X-Next-Page-Token`; CSV/JSON `limit=2` → 2 rows + token, JSON
  `next_cursor == header == CSV token`; following token → remaining 2 rows, no header, full ordered reconstruction;
  final JSON `next_cursor: null` + no header; `fields=item_id,location_id` CSV/JSON paging reconstructs all 4 rows
  with only projected columns and header/body cursor parity; bad cursor → 400 `REPORT_CURSOR_INVALID`; empty
  tenant JSON/CSV → empty result, no header.
* **Commands / results:**

```
TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory@127.0.0.1:55531/inventory \
  python3 -m pytest app/modules/reporting/tests app/tests/integration/reporting app/tests/unit/reporting \
  app/tests/invariants/test_reporting_readonly.py \
  app/tests/contracts/test_fs15_readmodel_contracts.py app/tests/contracts/test_fs15_provider_contract.py \
  -o addopts='' -q
→ 88 passed in 9.26s   (80 reporting suites incl. the new test + 8 FS-15 contract tests; baseline before edit was 87 passed)

python3 -m ruff check app/modules/reporting app/api/routers/reporting \
  app/tests/integration/reporting/test_phase4_reporting_scope_residual.py
→ All checks passed!

python3 -m mypy app/modules/reporting/service.py app/modules/reporting/summary.py app/api/routers/reporting/router.py
→ Success: no issues found in 3 source files

python3 app/contracts/reporting/build_from_app.py --check
→ {"check": true, "path": "app/contracts/reporting/openapi.fragment.json", "stale": false}
```

* **OpenAPI/contract impact: none for reporting.** Runtime-vs-committed `deployment/runtime.openapi.json` diff scoped
  to the 26 reporting paths (all `/api/v1/reports*` plus balances/details search) = **0 diffs**; the generic export
  operation still declares no headers and `description: null`. `tools/export_runtime_openapi.py --check` reports
  the artifact stale only for unrelated paths concurrently edited elsewhere (12 non-reporting paths), with no
  reporting diff. No contract regen, no migration, no commit/push, no central lead docs edited.

## 7. Files changed (this slice)

| File | Change |
|---|---|
| `app/modules/reporting/service.py` | new `ExportPage` + `export_view_page()` (keeps `export_view()` facade signature); `query()` selects ordering columns alongside `fields=` projection and strips them from `items` so projected cursors continue correctly |
| `app/api/routers/reporting/router.py` | generic `GET /reports/{report}/export` emits `X-Next-Page-Token` when truncated (JSON+CSV; absent final/empty) via `export_view_page()`; comment only, no route/docstring/signature change |
| `app/tests/integration/reporting/test_phase4_reporting_scope_residual.py` | new generic export continuation/projection integration test; comments/docstring updated |
| `inventory-data-model/phase4/reporting.md` | this P4-2d record + updated P4-2c residual status; D-13 decision table |

Not edited: `app/core/security/tenant_context.py`, `app/modules/reporting/catalogue.py`,
`app/modules/reporting/views.py`, `app/api/schemas/reporting.py`, `app/contracts/**`, `contracts/**`,
`app/seed/data/tenant_settings.json`, `app/core/settings.py`, migrations, tools, central lead docs.

---

# D-13 completeness implemented — external revenue feed, Revenue/Revenue Detail, scoped dimensions, export settings (0044)

**Owner:** `reporting-completeness` · **Date:** 2026-12-28 (America/New_York)
**Baseline:** `main` @ `8058075` + uncommitted Phase 0–4 tree; head `0043_partition_defaults` → **new head
`0044_reporting_completeness` (44 revisions)**.
**Guardrails:** no commit/push, no production DB, `inv-s0-gate` untouched; disposable local PostgreSQL 17.10
cluster (Homebrew, `127.0.0.1:55617`, DB `inventory` / fresh temp DBs, removed afterwards); no edits to
`app/api/idempotency.py`, `app/api/routing.py`, `app/api/errors.py`, `app/tests/conftest.py`,
`app/core/tenant_provisioning.py`. This section is the D-13 closure record; the historical P4-2/P4-2b/P4-2c/
P4-2d sections above stand as delivered (their Revenue-deferred and export-settings-unimplemented statements
are superseded by this section).

## 1. Decisions implemented

| D-13 topic | Implemented at 0044 |
|---|---|
| **Revenue source** | New reporting-owned base table `reporting.revenue_transaction` (migration 0044; first FS-15 table) with `id`, `tenant_id`, `transaction_number`, `line_number DEFAULT 1`, `transaction_date`, `item_id`, **`location_id NOT NULL`**, `quantity_sold > 0`, `sales_price >= 0`, `total_revenue >= 0`, `currency_code DEFAULT 'USD'` (`^[A-Z]{3}$`), `external_ref`, `created_at`/`updated_at`/`version`; unique `(tenant_id, transaction_number, line_number)`; FKs to `platform.tenant`, `item_master.item (tenant_id,id)`, `traceability.location (tenant_id,id)`; indexes on `(tenant_id,item_id,transaction_date)`, `(tenant_id,location_id,transaction_date)`, `(tenant_id,transaction_date)`; RLS enabled with `tenant_isolation` (`current_setting('app.tenant_id')`) and `system_tenant_read` policies; `USAGE` on `reporting` + `SELECT/INSERT/UPDATE/DELETE` on the table granted to `platform_app` when the role exists. |
| **Revenue feed** | `PUT /api/v1/internal/order-boundary/revenue-transactions` + canonical un-prefixed alias `PUT /internal/order-boundary/revenue-transactions`; scope `platform.internal`; R-11 `Idempotency-Key` required (header dependency + handler-owned durable guard; missing → 400 `IDEMPOTENCY_KEY_REQUIRED`, replay returns the stored response, same key with a different body → 409 `IDEMPOTENCY_KEY_REUSED`). Body `{rows:[{transaction_number, line_number?=1, transaction_date, item_id, location_id, quantity_sold, sales_price, total_revenue, currency_code?='USD', external_ref?}], replace?=true}`; max 5000 rows. **Every row validated before any write**: non-empty transaction number, positive integer line number, ISO date, UUIDs, `quantity_sold > 0`, `sales_price >= 0`, `total_revenue >= 0`, 3-letter uppercase currency, `external_ref` ≤200 chars, duplicate `(transaction_number, line_number)` within the request rejected (422 `REVENUE_VALIDATION_FAILED` with `{row, field, reason}`), tenant-scoped item/location existence checked (422, references from another tenant rejected). `replace=true` (default) atomically deletes the tenant's revenue rows and inserts the request rows; `replace=false` upserts by `(transaction_number, line_number)` and keeps unmentioned rows; both run in one savepoint (no partial writes). After a successful write the feed executes `REFRESH MATERIALIZED VIEW reporting.v_inventory_profitability_inputs` **non-concurrently inside the same transaction** (plain V-22/V-23 are immediate), reusing the existing V-12 definition/unique index. Response `{row_count, total_revenue, currencies[], submitted_row_count, replace}` describing the tenant's resulting rows (currencies sorted, money as fixed decimal string). |
| **V-22 Revenue** | Plain `security_invoker=true` view `reporting.v_revenue`: one row per tenant/item/location/month/currency (`period_start`, `period_end`, `currency_code`, `SUM(quantity_sold)`, `SUM(total_revenue)`, item/location names). Route `GET /api/v1/reports/revenue` (`reporting.cost.view`), filters `item_id`, `location_id`, `period_from`/`period_to` (on `period_start`), `currency_code`; cursor `limit` 1..500; `fields=`; generic export alias `revenue`; typed `RevenueRow`/`RevenuePage`; order key `item_id, location_id, period_start, currency_code` (all non-null). |
| **V-23 Revenue Detail** | Plain `security_invoker=true` view `reporting.v_revenue_detail`: one row per transaction line (`transaction_number`, `line_number`, `transaction_date`, item, location, `quantity_sold`, `sales_price`, `total_revenue`, `currency_code`, `external_ref`). Route `GET /api/v1/reports/revenue-detail` (`reporting.cost.view`), filters `item_id`, `location_id`, `period_from`/`period_to` (**on `transaction_date`**, via per-view filter override — not the month bucket), `transaction_number`, `currency_code`; `fields=`; generic export alias `revenue-detail`; typed `RevenueDetailRow`/`RevenueDetailPage`; order key `transaction_number, line_number`. NetSuite Inventory Revenue / Revenue Detail (`iri-347`/`iri-348`) are now the V-22/V-23 read models; no NetSuite parity is claimed for GL/FX/Multi-Book. |
| **V-12 profitability** | `revenue_base` is real revenue from `reporting.revenue_transaction`: `cogs` CTE per tenant/item/location/month (+ item dims, category, line flat dims) `FULL OUTER JOIN` `rev` CTE per tenant/item/location/month, joined on tenant/item/month and `location_id IS NOT DISTINCT FROM` (NULL-safe). Grain: one row per tenant/item/location/month; revenue-only rows carry `cogs_base = 0`, `qty_delta = 0`, COGS-only rows carry `revenue_base = 0`. Additive columns `period_end`, **`gross_margin = revenue_base - cogs_base`**, `location_id`, `location_code`, `class_ref`/`department_ref`/`subsidiary_ref`, `category_id`; existing `revenue_base` remains `numeric(38,12)` fixed-point (`DecimalString`). **Currency handling:** profitability is tenant-base-currency — the revenue feed is expected in the tenant base currency and reporting applies **no FX conversion**; `revenue_base` is the sum of feed `total_revenue` for the group. V-22/V-23 expose the feed's `currency_code` per row, so multi-currency feeds remain visible there and finance must convert before feeding profitability. **Flat dims:** COGS line class/department/subsidiary are exposed only when all COGS lines in the item/location/month group share the same value (`COUNT(DISTINCT ...) = 1`, else NULL) and are NULL on revenue-only rows; a flat-dimension data scope therefore filters conservatively (no cross-scope leak). V-12 materialised unique index moves to `(tenant_id,item_id,period_start,location_id,class_ref,department_ref,subsidiary_ref) NULLS NOT DISTINCT` (concurrent refresh verified). |
| **Scoped dimensions** | `location_id` (+ `location_code`) added to V-11 (COGS `inventory_transaction_line.location_id`, falling back to `item_cost.location_id` for entries without a line), V-12 (same COGS fallback; revenue location for revenue side), V-15 (`purchase_order.ship_to_location_id`), V-16 (`work_order.wip_location_id`), V-18 (`COALESCE(to_location_id, from_location_id)`; from/to columns kept; destination wins, receipts have no source). V-11/V-12/V-18 also expose line `class_ref`/`department_ref`/`subsidiary_ref` from `inventory_transaction_line` so CLASS/DEPARTMENT/SUBSIDIARY scopes are enforced there. V-15/V-16 have no line dimensions → **CLASS/DEPARTMENT/SUBSIDIARY remain fail-closed (403 `REPORT_SCOPE_UNENFORCEABLE`)**; V-05/other views without line dims are unchanged fail-closed. V-22/V-23 expose only `location_id`, so LOCATION is enforced and CLASS/DEPT/SUBI fail closed. LOCATION is now enforceable on every reporting view. Unknown scope types still fail closed. V-11 grain becomes item/location/class/dept/sub/month; V-11/V-12 order keys include the new nullable scope columns. |
| **NULL-safe cursor** | `ReportService.query()` now orders/cursors nullable order columns as `(col IS NULL), col` (NULLS LAST) with a row comparison `((col IS NULL), col, ...) > ((CAST(:cursor IS NULL)), CAST(:cursor AS ...), ...)`; `_coerce_cursor_value(None)` returns NULL. Non-null order keys keep their prior ordering; nullable location/class rows no longer get skipped during cursor continuation. |
| **Dead filters** | `location_id` on `/reports/turnover`, `/reports/profitability`, `/reports/serial-history` now works (view columns + catalogue + router params); `/reports/manufacturing-workbench?location_id=` and `/reports/purchase-history?location_id=` work too. Flat filters `class_ref`/`department_ref`/`subsidiary_ref` added on turnover/profitability/serial-history (V-11/V-12/V-18 columns); profitability `category_id` now works because V-12 exposes `category_id` from `item.item_category_id`. (`category_id` advertised on `/reports/inventory-snapshot` remains pre-existing dead — V-05 has no category column; out of this tranche's scope, unchanged.) Explicit filters remain allow-listed (non-allow-listed columns are ignored by FastAPI; invalid values 422). |
| **Export settings** | `reporting` added to `app/core/settings.py` `ALLOWED_NAMESPACES`; built-in declarations `reporting.export_max_rows` = 100000 and `reporting.export_page_size` = 10000 (`min_value=1`, NUMBER) merged into `declared_settings()` (no seed row required; DB `tenant_setting` rows for `reporting` override per tenant/global through `SettingsService` resolution). Export semantics: **non-export** report queries keep `MAX_PAGE = 500` and route `limit` 1..500 (default 100); **export** routes (`/reports/{report}/export` and `/reports/stock-ledger-summary/export`) drop the static `le=500` (`limit: int | None = Query(default=None, ge=1)`), default page size = `min(export_page_size, export_max_rows)`, allow explicit `limit` up to `export_max_rows`, reject `limit > export_max_rows` with 422 `REPORT_LIMIT_EXCEEDED` (`details: {limit, export_max_rows}`; never silently clamped), and cursor continuation works beyond 500 rows (`query(..., max_limit=export_max_rows)`; summary `build_summary_sql`/`run_stock_ledger_summary` gained `max_limit`). Generic and summary exports share the same settings, limits and continuation (`next_cursor` + `X-Next-Page-Token`); summary single-page continuation semantics preserved. OpenAPI export `limit` no longer declares `maximum: 500` (runtime max absent; contract regen needed). |
| **Migration 0044** | `0044_reporting_completeness` (revision id 26 chars) down_revision `0043_partition_defaults`. Upgrade: creates the revenue table/policies/grants; drops and recreates V-11/V-12/V-15/V-16/V-18 from current `app.modules.reporting.views` SQL, creates V-22/V-23, rebuilds the materialised unique indexes (NULLS NOT DISTINCT for V-11/V-12), re-grants SELECT to `platform_app`, refreshes V-11/V-12/V-16, verifies 23 views (18 plain + 5 mat), security_invoker on plain views, RLS on the revenue table. Downgrade: **preflights `reporting.revenue_transaction` and refuses before any DDL when it holds rows** (no silent revenue data loss); otherwise drops V-22/V-23, restores the frozen 0043 definitions/indexes of V-11/V-12/V-15/V-16/V-18 (embedded snapshot; no `customer_ref`), refreshes the recreated matviews and drops the revenue table. Materialised set stays the same 5 views; `reporting.refresh_materialized_views` function unchanged. |
| **Historical 0029 fix** | Migration `0029_reporting_views` now imports a frozen 21-view snapshot from `app/modules/reporting/historical_views.py` (the original V-01..V-21 definitions at 0043, including V-18 without the retired `customer_ref` and V-12 with the old zero revenue placeholder) instead of live `app/modules/reporting/views.py`. This keeps the migration chain stable: 0029 creates exactly 21 views (no reference to the not-yet-created revenue table), 0030's 21-view/5-materialised gate passes, 0040's V-17/V-18 recreation uses the current module, and 0044 performs the 21→23 transition. |
| **Reporting metadata** | `app/modules/reporting/tables.py` declares `reporting.revenue_transaction` in the SQLAlchemy metadata union (matching DDL constraint/index names) so the installed catalog/metadata reconciliation includes the first FS-15 base table. |
| **OpenAPI / contracts** | Reporting runtime surface changes: +2 paths (`/api/v1/reports/revenue`, `/api/v1/reports/revenue-detail`), +1 service route (`PUT /api/v1/internal/order-boundary/revenue-transactions` + canonical `/internal/order-boundary/revenue-transactions`), new filter params on turnover/profitability/purchase-history/serial-history, export `limit` max removed + docstring updates, revenue profitability columns. **Lead regen required** for `app/contracts/reporting/openapi.fragment.json` (+ `contract.json`/aggregate contract, runtime OpenAPI, FS-15 contract test counts: views 21→23, fragment paths 26→28). |

## 2. Semantics and labelled limits

1. **Revenue is external order-boundary data, not an invented sales ledger.** The feed is the source of
   truth for sales quantities/prices/revenue; reporting validates shape/amounts/tenant references but does
   not enforce `total_revenue = quantity_sold * sales_price` (allows discounts/taxes as supplied), does not
   post to inventory/cost ledgers, and emits no stock/cost events. No outbox/audit event is emitted by the
   feed in this tranche (records are tenant-scoped rows + the idempotency record).
2. **Replace vs upsert.** `replace=true` is the default (whole-tenant snapshot replacement: atomic delete +
   insert). `replace=false` is an incremental upsert keyed by `(transaction_number, line_number)` that keeps
   unmentioned rows; a later `replace=true` still replaces the whole tenant set. Rows may be empty with
   `replace=true` (clears the tenant's revenue).
3. **Immediate vs materialised.** V-22/V-23 are plain views (immediate). V-12 is materialised; the feed
   refreshes it non-concurrently inside the request transaction (ACCESS EXCLUSIVE on the matview; serialised
   with the 5-minute refresh job). Concurrent readers see the old snapshot until commit. `reporting.refresh_views`
   and the materialised set are unchanged (V-04, V-11, V-12, V-16, V-21).
4. **Profitability grain and flat dimensions.** V-12 is one row per tenant/item/location/month (not per
   class): COGS class/department/subsidiary are reported only when unambiguous across the group; mixed or
   revenue-only rows expose NULL, so flat-dimension scopes omit them (conservative, fail-closed, no leak).
   A CLASS-scoped user may therefore see fewer V-12 rows than V-11 rows for the same item/location/month.
5. **Location semantics.** V-11/V-12 use the posted line location (COALESCE with `item_cost.location_id` for
   entries without a line). V-15 uses the PO ship-to location; V-16 uses the WO WIP location; V-18 uses the
   destination location, falling back to the source (`COALESCE(to_location_id, from_location_id)`), keeping
   both from/to columns. NULL locations (e.g. a PO without ship-to, an entry with no line and a group-level
   cost object) are excluded for LOCATION-scoped principals and sort last in cursor paging.
6. **Export limits.** `export_max_rows` bounds one response page / explicit `limit` (not cumulative rows
   across a cursor chain — stateless keyset tokens); `export_page_size` is the default page size capped by
   `export_max_rows`. Applied to generic and summary exports; non-export GET routes remain 1..500. A tenant
   setting above the other is safe: default = `min(page_size, max_rows)`; explicit `limit` is checked against
   `max_rows` only.
7. **Revenue Detail period filters** apply to `transaction_date` (not month bucket); Revenue aggregate
   period filters apply to `period_start` (month bucket), consistent with V-11/V-12.

## 3. Tests and evidence (disposable PostgreSQL 17.10, head 0044)

* **New real-DB suite** `app/tests/integration/reporting/test_reporting_revenue_d13.py` (**9 passed**):
  feed replace/upsert/defaults, aggregate/detail/filters/paging/`fields=`/JSON+CSV export, atomic validation
  rejections (duplicate line, non-positive qty, negative amounts, lowercase/short currency, unknown item or
  location, other-tenant references, mixed valid+invalid payload), R-11 replay/conflict/missing key/scope,
  canonical un-prefixed alias, tenant isolation + **RLS** (`SET LOCAL ROLE platform_app` with `app.tenant_id`:
  tenant-isolated reads, security-invoker view reads, WITH CHECK rejecting cross-tenant insert),
  LOCATION scope filtering and CLASS fail-closed on Revenue routes, cost/export scopes, profitability real
  `revenue_base`/`gross_margin` after in-transaction V-12 refresh (COGS+revenue row, revenue-only row,
  empty replace back to 0), export settings defaults (10000/100000), explicit limit `>500` (600), 422
  `REPORT_LIMIT_EXCEEDED` above max, 505-row pagination with default page and page-size 300 continuation,
  tenant overrides (max 3/page 2), summary export settings/continuation/422, and SettingsService
  defaults/override/validation.
* **Final combined verification** on the brand-new cluster/DB at head 0044:
  `reporting module+integration+unit+invariants + settings + route-scope coverage + 0044 migration tests`
  → **104 passed** (includes `test_reporting_revenue_d13.py` 9, scope residual 6, typed pages 4,
  phase4 reporting suites, settings, route coverage, `test_0044_reporting_completeness.py` 3);
  migration tests `0034`+`0035` → **45 passed**; `test_0042` → 4 passed.
* **Updated** `test_phase4_reporting_scope_residual.py` (**6 passed**): all five previously location-less
  views now LOCATION-scoped (user subtree / exact role / descendants / expired+future roles) with real
  located rows; dead `location_id` filters and new flat filters work; precedence AND/OR; V-15/V-16 remain
  fail-closed for flat scopes while V-11/V-12/V-18 enforce them; summary/generic export continuation
  unchanged; Revenue registered read models.
* **Updated** `test_reporting_typed_pages.py` (4 passed; V-11/V-12/V-15/V-16/V-18 new columns + real
  revenue/profitability), `test_reporting_data_scopes.py` (4 passed), `test_reporting_api.py` (5 passed),
  module tests (`catalogue`, `typed_rows`, `period_summary`, `views_db`) and unit
  `test_reporting_scope_policy.py`, `test_reporting_readonly.py` (23 views), `test_reconcile_exact.py`.
* **New migration suite** `app/tests/migrations/test_0044_reporting_completeness.py` (**3 passed**):
  static chain/manifest/frozen-0029; fresh rebuild 0029 (21 views) → 0030 gate → head (23 views; table
  columns/constraints/indexes/RLS/policies; concurrent+non-concurrent refresh; table guards; immediate
  V-22/V-23); populated 0043→0044 upgrade (new dims + refreshed matviews + real V-12 revenue); downgrade
  preflight refusal with revenue rows (no DDL, data retained); downgrade to 0043 (21 views, old indexes,
  old defs, revenue table absent) and re-upgrade to 0044.
* **Updated head pins** in `app/tests/migrations/` (0043→44 revisions, FINAL_HEAD/HEAD_REVISION 0044,
  suffix lists; `test_0043_*` keeps `HEAD_REVISION = 0043_partition_defaults` for its own revision
  registration while its DB tests upgrade `head` (0044); phase2 exit gate HEAD_REVISION 0044).
* **Fresh chain (brand-new DB, PG 17.10)**: `alembic upgrade head` from empty → `0044_reporting_completeness`
  (exit 0; 18 plain + 5 materialised = 23 views); `alembic downgrade 0043_partition_defaults` (exit 0;
  16 plain + 5 mat = 21 views, revenue table + V-22/V-23 absent); `alembic upgrade head` again → 0044.

**Commands / results (disposable local PG 17.10, `127.0.0.1:55617`, DB `inventory_fresh`):**

```
TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory@127.0.0.1:55617/inventory_fresh \
  TZ=UTC python -m pytest app/modules/reporting/tests app/tests/integration/reporting \
  app/tests/unit/reporting app/tests/invariants/test_reporting_readonly.py \
  app/tests/invariants/test_reconcile_exact.py -o addopts='' -q
→ 92 passed in 16.71s
```

* **Out-of-scope pins for the Lead (not edited by the reporting agent per handoff; all completed by the Lead in the tranche-2 integration pass — current counts: contracts 995/1,282/1,263, oracle 289/868/830/567/1,265, model 289 tables + 23 views, baseline head 0044, FS-15 23 views / 28 paths):**
  - **Contracts:** `app/contracts/reporting/openapi.fragment.json` is stale (`build_from_app.py --check` →
    `stale: true`); regenerate with `python app/contracts/reporting/build_from_app.py`, then
    `python -m app.contracts.cli generate` and the runtime/aggregate OpenAPI export. Then:
    `app/tests/contracts/test_fs15_readmodel_contracts.py` (`len(VIEWS)`/`contract.VIEWS` 21→23;
    `len(paths)` in fragment 26→28), `test_fs15_provider_contract.py` (passes once fragment matches),
    `app/tests/contracts/test_phase1_contract_hardening.py` (`target` ops 98→100; note
    `test_contract_builders_are_current[item_master]` is already stale from a concurrent non-reporting
    change). `app/contracts/reporting/contract.py` `export_view(limit=500)` default could be changed to
    `None` so facade callers inherit the new 10000 default (currently facade default stays 500).
  - **Boundary route inventory:** `app/tests/integration/platform_boundary/test_router_contract.py`
    `test_expected_endpoint_inventory` add `("PUT", "/api/v1/internal/order-boundary/revenue-transactions")`.
  - **Phase 2 oracle / metadata counts:** `tools/phase2_oracle.py` `EXPECTED_HEAD` 0043→0044; regenerate
    `inventory-data-model/phase2/expected-head-catalog.json` (adds table `reporting.revenue_transaction`,
    3 FKs, PK + unique `(tenant_id, transaction_number, line_number)`, 6 checks, 4 indexes; updates the
    V-11/V-12 unique index definitions to `(tenant_id, item_id, period_start, location_id, class_ref,
    department_ref, subsidiary_ref) NULLS NOT DISTINCT`). `app/tests/migrations/test_phase2_exit_gates.py`
    counts: tables 288→289, installed FKs 865→868, metadata tables 288→289, `md_fk_semantics` 821→824,
    `installed_fk_semantics` 865→868, `md_uqpk` 828→830 (`extra_indexes` 28 unchanged; migration-only FK
    appendix unchanged — the 3 reporting FKs are metadata-declared; `tools/refresh_fk_appendix.py` only
    covers the 86 core tables and its test still passes). `test_0043_partition_defaults.py`'s oracle +
    strict baseline checks run at `head` (0044) and pass once the 0044 snapshot/baseline are regenerated;
    its dirty 0042↔head preflight test now expects version 0043 after the failed 0043 preflight (0044's
    reversible downgrade commits first, since Alembic runs each revision in its own transaction) and
    passes as updated.
  - **Baseline / head pins:** `tools/inventory_baseline.py` doc head 0043→0044 +
    `app/tests/unit/tools/test_inventory_baseline.py` (`real_head.startswith("0043_")` → `"0044_"`);
    the baseline tool's 86-core-table inventory is unchanged by reporting, so `test_0043`'s strict
    baseline check passes once it upgrades `head` (0044) — only the 0044 oracle snapshot is needed for
    its oracle check. `app/tests/integration/platform_data/test_platform_schema_live.py` head set add
    `0044_reporting_completeness` (platform table count stays 35). `phase4_partition_audit.py` passes
    unchanged.
  - **Model/docs counts:** DESIGN/DATA-MODEL "reporting owns 0 tables / 21 views" and base-table total
    288→289 (FS-15 now owns `reporting.revenue_transaction`; `test_0042` asserts
    `Base tables total == 288` and would need 289 when DATA-MODEL is updated); the M28 row is already
    added to DATA-MODEL. `inventory-data-model/inventory-data-model.json` `current_head` 0043→0044,
    counts and the "reporting has 21 typed view-backed pages / Revenue deferred" API-surface note need
    model regen (`test_refresh_fk_appendix`/`fk_edges.json` are 86-core-table scoped and pass unchanged;
    `app/migrations/__init__.py` docstring range still ends at 0043).

## 4. Files changed (this slice)

| File | Change |
|---|---|
| `app/migrations/versions/0044_reporting_completeness.py` | **new**: revenue table/RLS/grants, V-11/V-12/V-15/V-16/V-18 drop+recreate, V-22/V-23, indexes, refresh, verify; downgrade preflight + 0043 restore |
| `app/migrations/versions/0029_reporting_views.py` | import frozen historical 21-view snapshot (fresh-chain stability; 0030's 21-view gate preserved) |
| `app/modules/reporting/historical_views.py` | **new**: frozen 0043 V-01..V-21 definitions for migration 0029 (do not edit with current views) |
| `app/modules/reporting/views.py` | V-11/V-12/V-15/V-16/V-18 scoped dimensions + real V-12 revenue/gross_margin/category_id; new V-22/V-23; order keys; docstring |
| `app/modules/reporting/catalogue.py` | revenue endpoints/aliases/filters, `currency_code`/`transaction_number` filters, per-view filter override for V-23 period, flat filters on V-11/V-12/V-18, purchase-history location filter |
| `app/modules/reporting/service.py` | NULL-safe cursor comparison, `max_limit`/page-clamp fix, per-tenant export settings resolution + `REPORT_LIMIT_EXCEEDED`, `limit=None` export defaults, V-23 filter override, summary `max_limit` |
| `app/modules/reporting/revenue.py` | **new**: revenue feed validation, tenant-scoped reference checks, atomic replace/upsert savepoint, V-12 refresh, tenant totals |
| `app/modules/reporting/summary.py` | `max_limit` parameter on `build_summary_sql`/`run_stock_ledger_summary` (export >500) |
| `app/modules/reporting/tables.py` | **new**: SQLAlchemy metadata for `reporting.revenue_transaction` |
| `app/api/schemas/reporting.py` | V-11/V-12/V-15/V-16/V-18 row models updated; `RevenueRow`/`RevenuePage`, `RevenueDetailRow`/`RevenueDetailPage` + `TYPED_VIEW_MODELS` |
| `app/api/routers/reporting/router.py` | Revenue routes; new filter params; export `limit` settings/422; summary export settings |
| `app/api/routers/platform/boundary.py` | revenue feed route (R-11 idempotent guard, validation errors, PlatformObject response) + `RevenueTransactionIn`/`RevenueTransactionsIn` + `ROUTE_SCOPES` |
| `app/api/routers/platform/internal.py` | canonical un-prefixed revenue feed alias (same idempotent guard) + `ROUTE_SCOPES` |
| `app/core/settings.py` | `reporting` namespace + built-in `export_max_rows`/`export_page_size` declarations |
| `design/feature-sets.json`, `design/parallel-plan.json`, `design/DATA-MODEL.md` | minimal 0044 registration (FS-15 manifest, PAR-15 revisions, M28 row) |
| `app/tests/integration/reporting/test_reporting_revenue_d13.py` | **new** 9 DB tests (feed/routes/scopes/export settings/RLS/profitability) |
| `app/tests/integration/reporting/test_phase4_reporting_scope_residual.py`, `test_reporting_data_scopes.py`, `test_reporting_typed_pages.py`, `test_reporting_api.py` | updated for scoped dims, real revenue, 23 views, dead filters |
| `app/modules/reporting/tests/test_reporting_catalogue.py`, `test_reporting_typed_rows.py`, `test_reporting_views_db.py` | updated counts/columns/aliases/revenue tests |
| `app/tests/unit/reporting/test_reporting_scope_policy.py` | updated view-dimension policy + revenue catalogue guards |
| `app/tests/invariants/test_reporting_readonly.py` | 23 views (18 plain + 5 materialised) |
| `app/tests/migrations/test_0044_reporting_completeness.py` | **new** 3 tests (static, fresh chain, populated upgrade/downgrade/roundtrip) |
| `app/tests/migrations/test_0001_0002_0003.py`, `test_0035`..`test_0043`, `test_phase2_exit_gates.py` | head/revision-count pins updated for 44 revisions / 0044 |
| `feature-sets/FS-15.md`, `inventory-data-model/phase4/reporting.md` | this D-13 completeness record (FS-15: 23 views, revenue feed, scoped dims, export settings, §14 decision rows 7/9/11/13) |

Not edited: `app/api/idempotency.py`, `app/api/routing.py`, `app/api/errors.py`, `app/tests/conftest.py`,
`app/core/tenant_provisioning.py`, `app/seed/data/tenant_settings.json`, `app/contracts/**`, `contracts/**`,
`deployment/runtime.openapi.json`, `tools/**`, `inventory-data-model/phase2/**`, `inventory-data-model/inventory-data-model.json`,
central lead docs.

## 5. Residual / remaining gaps (explicit, post-0044)

1. **No FX conversion / revenue recognition:** profitability is tenant-base-currency; feed currencies are
   exposed on V-22/V-23 only. Finance/FX policy and any GL/revenue-recognition integration remain out of
   scope; no `total_revenue = qty * price` enforcement.
2. **Revenue feed governance:** no outbox event / audit event / reconciliation job for the feed; the feed is
   authenticated by `platform.internal` + tenant RLS + idempotency. No separate feed row-version history
   (upsert bumps `version`; replace deletes and reinserts with version 1).
3. **Materialised V-12 flat dimensions:** COGS class/department/subsidiary are exposed only when
   unambiguous; mixed groups / revenue-only rows are NULL. V-15/V-16 still fail closed for
   CLASS/DEPARTMENT/SUBSIDIARY (no line dimensions); `v_inventory_snapshot.category_id` remains a
   pre-existing dead filter (not in this tranche).
4. **Export cap is per page:** `export_max_rows` bounds one response page, not cumulative rows across a
   cursor chain (stateless keyset tokens); no server-side multi-page streaming loop.
5. **Contract/model/baseline regen:** **completed by the Lead in the tranche-2 integration pass** — reporting
   OpenAPI fragment/contracts, runtime OpenAPI, phase2 oracle snapshot/counts, inventory baseline and the
   model counts (now 289 tables / 23 views, reporting owns 1 revenue feed table + 23 views) are current;
   the reporting-facing tests and migration chain (fresh 0029→0030→head, populated 0043→0044,
   downgrade/roundtrip) are green at 0044. FK appendix counts
   are unchanged (86-core-table scope); `test_phase4_partition_audit.py` passes unchanged.
6. **No NetSuite GL/FX/Multi-Book parity** for Revenue Revenue Detail / profitability; no report rendering
   (still `DEFERRED-ANALYTICS`).

## 6. Review 23 BLOCKER-1 fix — SECURITY DEFINER refresh functions (0044 amended, head unchanged)

**Finding:** `apply_revenue_feed` ran `REFRESH MATERIALIZED VIEW reporting.v_inventory_profitability_inputs`
directly in the request transaction as the API DB role. Production connects as the non-owner
`inventory_app` role (member of `platform_app`); the reporting objects are owned by the migration role
and `platform_app` has only `SELECT` on views + DML on `reporting.revenue_transaction` (no ownership /
`MAINTAIN`; PG16 target). On a production-like role DB the feed raised `InsufficientPrivilegeError`
(permission denied for materialized view), the savepoint rolled back (0 rows), the endpoint 500'd and
V-12 never refreshed. The 0030 `SECURITY INVOKER` `reporting.refresh_materialized_views(false)` also
silently returned `refreshed=false` for all five matviews under that role because its per-view
`EXCEPTION WHEN OTHERS` swallowed the permission errors.

**Fix (migration 0044 amended; head stays `0044_reporting_completeness`, 44 revisions, no central
docs/contracts changed):**

* **`reporting.refresh_materialized_views(p_concurrent boolean DEFAULT true) RETURNS TABLE(view_name
  text, refreshed boolean)`** is re-created in 0044 as `SECURITY DEFINER` with
  `SET search_path = reporting, pg_catalog`, owned by the migration role (created by the migration
  connection). Signature/return shape/body are unchanged from 0030 (V-04/V-11/V-12/V-16/V-21; concurrent
  when requested; per-view `refreshed=false` + WARNING fallback retained), so the job wrapper, contract
  and existing tests keep their `view_name, refreshed` contract. `REVOKE ALL ... FROM PUBLIC`;
  `GRANT EXECUTE ... TO platform_app` when the role exists (`platform_app` members inherit EXECUTE; the
  application login is not the owner). The suggested `RETURNS integer` variant was not used because
  `refresh_materialized_views(boolean)` already exists from 0030 and PostgreSQL cannot change a
  function's return type in place without dropping it (which would break the existing job/test
  contract); the all-views function keeps its TABLE return, and the feed uses the dedicated V-12
  function below.
* **`reporting.refresh_profitability_inputs() RETURNS boolean`** (new, same migration/owner/grants/
  locked `search_path`) performs the non-concurrent `REFRESH MATERIALIZED VIEW
  reporting.v_inventory_profitability_inputs` inside the caller's transaction and **raises on any
  error** (returns true on success). `REVOKE ALL ... FROM PUBLIC`, `GRANT EXECUTE ... TO platform_app`.
* **Feed (`app/modules/reporting/revenue.py`)** now calls `refresh_profitability_inputs()` through
  `app/modules/reporting/refresh.py` instead of raw `REFRESH`; the helper raises
  `REPORT_REFRESH_FAILED` (HTTP 500) if the function errors or does not return true, and the feed
  savepoint rolls back the delete/insert and refresh together (no partial revenue write, no success
  response with stale V-12).
* **Job wrapper (`app/modules/reporting/refresh.py`)** keeps calling the all-views function; an error
  raised by the function call itself propagates (never converted into a false/empty success) and an
  empty result raises `REPORT_REFRESH_FAILED`; genuine per-view refresh failures still surface as
  `refreshed=false` rows (existing fallback semantics).
* **Downgrade** drops `reporting.refresh_profitability_inputs()` and restores the original 0030
  `SECURITY INVOKER` `refresh_materialized_views(boolean)` (no `SECURITY DEFINER`, no `SET
  search_path`) with its PUBLIC revoke / `platform_app` EXECUTE grant, so a 0044→0043 downgrade
  returns to the previous 0043 state; re-upgrade reinstalls the definer functions.
* **0044 verify gate** asserts both functions exist, are `SECURITY DEFINER`, lock
  `search_path = reporting, pg_catalog`, and (when `platform_app` exists) that it has EXECUTE on both.
  Migration 0044's own end-of-upgrade refresh still runs as the migration role.
* Roles are **not** created by migrations: if `platform_app` exists before 0044 the grants apply;
  otherwise the functions are still created/owned by the migration role and the grants are applied
  when the role is provisioned/added (same guarded pattern as 0029/0030).

**App-role proof (new `app/tests/integration/reporting/test_reporting_app_role_refresh.py`):** creates
`platform_app` + a unique `reporting_app_<hex>` LOGIN role `IN ROLE platform_app` **before** running
`alembic upgrade head` on a fresh disposable DB (so the real migration grants apply), then connects as
that app login and asserts: `current_user` is the app role and a member of `platform_app`; the V-12
matview owner is the migration role (not the app role/platform_app); a **direct `REFRESH MATERIALIZED
VIEW` is denied (permission denied)** — the BLOCKER-1 precondition; `refresh_materialized_views`
concurrent **and** non-concurrent return all five views `refreshed=true` under the app role; the real
HTTP `PUT /api/v1/internal/order-boundary/revenue-transactions` (tenant RLS context set) returns 200
with the feed totals; `GET /api/v1/reports/profitability` under the app role immediately shows the
refreshed V-12 (`revenue_base=45`, `cogs_base=10`, `gross_margin=35`); after commit the admin role
sees the persisted row and refreshed V-12. (Uses a unique login role to stay parallel-safe; it is a
member of `platform_app`, not the role owner.)

**Tests/evidence after the fix:** fresh disposable PG17 cluster, roles absent then pre-created:
`alembic upgrade head` exit 0 at `0044_reporting_completeness`; `alembic downgrade 0043_partition_defaults`
exit 0 (0030 invoker function restored, `refresh_profitability_inputs` gone); re-upgrade exit 0 (both
definer functions present); `test_0044_reporting_completeness.py` updated (function owner/definer/
search_path/grants; downgrade/restore assertions) → 3 passed; `test_reporting_app_role_refresh.py` →
1 passed; `test_0029/0030/0040/0044` fresh chain and `test_0043_dirty` downgrade/roundtrip still pass;
combined reporting+settings+route-coverage+0044+app-role run → **106 passed** (was 104; new app-role
test + refresh-failure rollback test); `test_worker.py::test_reporting_refresh_views_sweep` → passed;
ruff/mypy clean.

**Files changed for BLOCKER-1:** `app/migrations/versions/0044_reporting_completeness.py`,
`app/modules/reporting/revenue.py`, `app/modules/reporting/refresh.py`,
`app/tests/integration/reporting/test_reporting_app_role_refresh.py` (new),
`app/tests/integration/reporting/test_reporting_revenue_d13.py` (refresh-failure rollback test +
role-creation advisory lock), `app/tests/migrations/test_0044_reporting_completeness.py`,
`feature-sets/FS-15.md`, `inventory-data-model/phase4/reporting.md`.

**Residual / notes:** direct REFRESH as the app role remains denied by design (use the functions);
`refresh_materialized_views` per-view exception fallback is preserved (`refreshed=false` + WARNING) so
a single matview failure still lets the other four refresh; a function-level failure (missing
function/EXECUTE) propagates and is not reported as success. MySQL/Postgres 16 `MAINTAIN` is not
relied on (SECURITY DEFINER + owner privileges work on PG15/16/17); `REVOKE ALL ... FROM PUBLIC` keeps
the functions callable only by the owner and `platform_app` (and its members).

---

# Freshness projection semantics (`ReportService.get_freshness`) — E2E-261229-FF2C45 BUG-046

The `reporting.refresh_views` job history in `platform.job_run` is the only source for
`FreshnessOut` (`{view_name, materialized, last_refreshed_at, refresh_status, max_staleness_seconds,
degraded}`; response shape unchanged). The projection is best-effort: a missing/unavailable job
history must not break reports and yields `refresh_status=UNKNOWN`, `last_refreshed_at=null`,
`degraded=materialized`.

**Derivation (BUG-046 fix):**

* **`last_refreshed_at`** = `max(finished_at)` over the tenant's `reporting.refresh_views` runs whose
  `status = 'SUCCEEDED'`. A `QUEUED`/`RUNNING`/`FAILED`/`CANCELLED` run never supplies a refresh
  time (`cancel_job_run`/failure handling may set `finished_at` without executing a refresh). Wire
  format is unchanged (`isoformat()` with `+00:00` or `null`).
* **`refresh_status`** = status of the **latest attempt**: the latest run ordered by
  `created_at DESC, id DESC`. A newer queued/running retry is therefore reported as
  `QUEUED`/`RUNNING` even when a previous run succeeded or failed. With no runs (or query failure)
  the status is `UNKNOWN`.
* **`max_staleness_seconds`** = 900 for the five materialised views
  (`v_inventory_valuation_detail` V-04, `v_inventory_turnover_inputs` V-11,
  `v_inventory_profitability_inputs` V-12, `v_manufacturing_workbench` V-16,
  `v_available_to_build` V-21; §8 default), 0 for the plain security-invoker views (live at request
  time).
* **`degraded`**: always `false` for non-materialised views. For a materialised view it is `true`
  when **any** of:
  1. there is no successful refresh (`last_refreshed_at is null`, e.g. no runs, QUEUED-only,
     RUNNING-only, first run FAILED/CANCELLED);
  2. the latest **finished** run outcome (ordered `finished_at DESC, created_at DESC, id DESC`) is
     `FAILED` or `CANCELLED` (including when a prior `SUCCEEDED` run exists — the prior success
     timestamp is retained as `last_refreshed_at` and the previous snapshot stays served per
     FS-15 §5/§7);
  3. the last successful `finished_at` is older than 900 s (`age > 900`; exactly 900 s is within the
     budget).
  A fresh `SUCCEEDED` run followed by a newer `QUEUED`/`RUNNING` retry reports the retry as
  `refresh_status`, keeps `last_refreshed_at` from the success and stays `degraded=false` while
  within 900 s. A `FAILED`/`CANCELLED` latest finished outcome followed by a newer
  `QUEUED`/`RUNNING` retry reports the retry as `refresh_status` but remains `degraded=true`.

Out of scope / unchanged: tenant-setting override of `max_staleness_seconds`; per-view
`result_summary.views[].refreshed=false` is not folded into `degraded`; the external-scheduler
dispatch residual (§5) is unchanged.

Tests: `app/tests/integration/reporting/test_reporting_freshness_bug046.py` (UNKNOWN, QUEUED-only,
RUNNING-only, CANCELLED, FAILED, SUCCEEDED, SUCCEEDED→CANCELLED, SUCCEEDED→FAILED, stale SUCCEEDED
> 900 s, fresh SUCCEEDED, non-materialised view, HTTP `/reports/turnover` + `/reports` catalogue).
