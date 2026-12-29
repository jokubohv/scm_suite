# 03 — Independent verification of the gap / reorganisation plan

**Verifier:** `gap-verifier` (independent, task-7) · **Date:** 2026-12-23
**Audited:** [`GAP-REMEDIATION-PLAN.md`](../GAP-REMEDIATION-PLAN.md) (366 lines, draft 2026-12-22)
**Baseline verified:** `main` @ `8058075`; Alembic head `0032_currency_global_writes`; 32 linear revisions.
**Method:** source-first static audit at the baseline commit — read the service/route/schema code, walked the SQLAlchemy
metadata (`86` tables), compiled migration DDL (`0008`, `0011`, `0012`, `0013`, `0014`, `0027`), read migration and trigger
SQL, and ran the read-only `inventory-data-model/validate_model.py` (all checks PASS). **No database was queried and no
row was written.** Row-level prevalence is therefore **UNVERIFIED**; statements about "always/never" are from code paths
and DDL, not observed production data. This matters because several constraints are only present in *fresh* databases
(see G-05/G-01).

> **Scope note.** I did not audit the model documents themselves (other verifiers own those). I used
> `research/model-audit.md`, `research/api-review.md`, `research/netsuite-reference.md` only as claims to re-test.

---

## 0. Verdict in one page

**Direction: sound. Document: NOT complete and NOT safe to execute as written.** The measurement-first sequence
(measure → freeze → enforce → backfill → reorganise) and most of the descriptive inventory are correct: imports really
are marked POSTED without posting, costing's revaluation/COGS "post" really only flips state, the count snapshot check
really is `snapshot_qty = snapshot_qty`, transfer-order `posted_transaction_id` really is never written, the scheduler
really is a no-op, and the NetSuite delta arithmetic holds.

But seven **BLOCKER** defects must be corrected before Phase 0/1 is safe:

| ID | Blocker (one line) |
|---|---|
| **G-01** | The plan says the three costing `posted_transaction_id` columns are "not unique". They are in fact `UNIQUE NULLS NOT DISTINCT`, which allows **one unposted document per tenant** — the same bug already fixed for counts in `0031`. A fourth table (`consignment_ownership_transfer`) has it too. I-02's premise is inverted and any "add partial unique" migration must first drop these constraints. |
| **G-02** | **C-03 and its SQL sketch use the line grain, but balances are written at the detail grain.** Receipts/TOs put lot/serial/status on `inventory_transaction_detail` while the line carries defaults. C-03 will produce systematic false positives, and it also flags zero-quantity value-only lines as "missing balance rows". The sketch cannot be used as written. |
| **G-03** | **C-02's value comparison is false for any costed receipt**: costing overwrites the line's `value_base` but never writes `details[].value_base` (details stay 0). It also false-positives value-only lines whose placeholder detail is skipped. |
| **G-04** | The proposed "line `qty_base <> 0`" CHECK would **reject every value-only posting** (T-04/05/06/19/24/25/26/27/28 all have `qty_base = 0` by design). The check must be `qty_base <> 0 OR movement_type IN (value-only list)` (or equivalent). |
| **G-05** | `0008/0011/0012/0013/0014/0027` compile the **live** `tables.py` metadata, not frozen snapshots (the repo already hit this in `0031`). Adding columns/constraints to old metadata tables will break a fresh `alembic upgrade` / double-apply unless migrations are idempotent. The plan's "one DDL source" only covers the balance table and never says this. |
| **G-06** | The R-01 repair cannot identify "the real draft adjustment" for an import row: no import/batch/row link exists on `inventory_adjustment`, `adjustment_source` is `MANUAL`, `create_adjustment` ignores its `idempotency_key`, and the memo pattern exists only for non-opening imports. Evidence-based repair is not executable as written; R-08's "retry may reuse created draft" is also wrong. |
| **G-07** | The backfill design conflicts with append-only enforcement: adding `uom_id` to `inventory_count_snapshot` and then backfilling is blocked by `trg_inventory_count_snapshot_append_only`; "deduplicate existing details" is blocked by the immutable `inventory_transaction_detail` trigger and revoked UPDATE/DELETE. Both need an explicit exception strategy, not a one-line "backfill/dedupe". |

Additionally, **the plan misses several important broken writers** (group-average costing cannot post at all;
`inventory_commitment_allocation` has no writer; counts have no `qty_class` and snapshot IN_TRANSIT positions; in-transit
`value_base` is always 0; serial bin fields are never written; detail value is not allocated), and its Phase 2 exit gate
("all checks C-01..C-17 zero") is **unachievable before the Phase 3 repairs it is supposed to gate**.

Final recommendation: **conditional approval of the direction; do not start Phase 0 freeze/Phase 2 migrations from this
revision.** Fix G-01..G-07 and the check definitions in §3, add the missing items in §4, then re-issue. The detailed
verdicts, evidence and corrections follow.

---

## 1. Claim-by-claim verdicts

Verdicts: **PASS** = claim holds against source; **WRONG** = a material part is contradicted by source (correction given);
**UNVERIFIED** = plausible but not demonstrated (typically needs a live DB or is only a research-doc assertion).

### 1.1 Baseline, scope and counts

| Ref | Claim | Verdict | Evidence / correction |
|---|---|---|---|
| B-01 | baseline `8058075`; head `0032_currency_global_writes`; runtime 983 paths / 1,261 ops | **PASS** | `git log -1` = `8058075`; 32 numeric migration files, one head (`0032`); `validate_model.py` PASS for "runtime has exactly 983 paths". |
| B-02 | 6 schemas, 86 core tables; 86/86 mapped | **PASS** | Importlib metadata walk: 86 tables, 1,387 columns, 6 PG schemas; `validate_model.py` all coverage/count checks PASS. |
| B-03 | "26 distinct `source_doc_type` literals" (M-04) | **UNVERIFIED (exact)** | Research (`research/model-audit.md:328`) says 26. A broad static scan of `source_doc_type`-adjacent uppercase literals returns 27 candidate tokens (incl. `STANDALONE`), so 26 is defensible only after excluding one; the total is not material to the plan. |
| B-04 | 39 migration-only FKs | **PASS** | 6 (0007) + 8 (0008:133-169) + 21 (0013) + 1 (0015:214) + 3 (0017:58-67) = 39; consistent with the metadata walk. |
| B-05 | 57 seeded jobs | **PASS** | `app/core/jobs/seeded.py` set has 57 names; `coverage_summary()` = seeded 57 / registered 57 / 46 handlers / 11 no-op. |
| B-06 | "only 4 unique constraints + count partial index" on `posted_transaction_id` | **PASS as a count, but material caveat** | Metadata: 4 `UniqueConstraint`s — `uq_consignment_transfer_posted`, `uq_cogs_adjustment_posted`, `uq_landed_posted`, `uq_revaluation_posted` — plus the `uq_inventory_count_posted_txn` partial index. **All four unique constraints are `NULLS NOT DISTINCT`** (see G-01). |
| B-07 | M-05: `document_number` "nullable on 8/9 ledger/costing docs; unique only on 6/9" | **WRONG** | Introspection: `document_number` exists on exactly **8** tables (5 ledger + 3 costing), **all 8 nullable**; unique on **5** (the five ledger docs); the 3 costing docs have no document-number unique. `inventory_count.count_number` is a different column on a counts table (non-null, unique) and does not make a 9th ledger/costing doc. Correct sentence: "nullable on 8/8; unique on 5/8; 3 costing docs lack it". |
| B-08 | 8 ledger document status columns lack CHECK | **PASS** | 6 tables / 8 columns: `inventory_transfer.status`, `transfer_order.status/fulfilment_status/receipt_status`, `inventory_in_transit.status`, `inventory_adjustment.status`, `inventory_worksheet.status`, `inventory_distribution.status`. `DOC_STATUSES` is declared (`inventory_ledger/tables.py:43`) and unused. |
| B-09 | 26 invariants / 70 relationships / model validation | **PASS** | `validate_model.py` executed 2026-12-23: all checks PASS including invariants complete, 86 tables, ERD relations 70, runtime 983. |
| B-10 | 26 literal count / 5 ledger docs not unique | split above | 5 ledger docs indeed only have nullable non-unique `posted_transaction_id` (no unique constraint, no FK). |
| B-11 | NetSuite delta: 1,829 live = 274+615+418+376+146; 1,348 catalogue = 194+218+415+376+145; 1,335 overlap; 494 live-only; 13 catalogue-only; Inventory Status 200 but absent | **PASS** | `research/netsuite-reference.md:216,231-233` (prepared and live-fetched 2026-12-22, lines 3-5, 13). Arithmetic checks: 1335+494=1829; 1335+13=1348. "most moved, two absent" = :233. |
| B-12 | "T-31 absent" (model/design), imports have no posting type | **PASS** | `TRANSACTION_TYPES`/`POSTING_TYPES` = T-01..T-30 only (`inventory_ledger/tables.py:35`, `service.py:32-33`); no `T-31` in code. *Note:* the plan itself never explicitly states T-31 is absent; R-01 only describes the symptom. If the recommendation is "batches of commands, not a new T-31", say that as a decision. |

### 1.2 Missing data (M-01..M-16)

| Ref | Claim | Verdict | Evidence / correction |
|---|---|---|---|
| M-01 | `CountLineOut` omits DB `uom_id`; `CountSnapshot` has no `uom_id`; `BalanceOut`/`AvailabilityOut` have no UoM/currency | **PASS** | `app/api/schemas/counts.py:22-43` (no uom field) vs `counts/tables.py:215` (`uom_id NOT NULL`); snapshot columns `counts/tables.py:258-295`; `app/api/schemas/inventory.py:708-729,776-785`. |
| M-02 | `CommitmentCreate.expires_at` / `source_ref` accepted but absent from DB/DTO | **PASS** | `app/api/schemas/inventory.py:624-635`; `inventory_commitment` columns `inventory_ledger/tables.py:270-300`; `commit()` `documents.py:95-170` never reads either. |
| M-03 | `cost_ledger_entry` has no `created_at` | **PASS** | `costing/tables.py:235-258` (PK `id,effective_date`; only effective/business/created-less columns). `cost_layer_consumption` does have `created_at`. |
| M-04a | Cost-journal / transaction / document links are not enforced; `inventory_transaction_id` in detail and import row has no FK; no `source_doc_type` registry | **PASS** | Metadata walk: only FK into `inventory_transaction` is `inventory_transaction_line.fk_line_txn`; detail has `inventory_transaction_id` without FK; `import_batch_row.inventory_transaction_id` (`tables.py:608`) without FK; `posted_transaction_id` has no FK anywhere. |
| M-04b | "`inventory_transaction_line` has no FK to `cost_ledger_entry`" | **WRONG (direction)** | The column is `cost_ledger_entry.inventory_transaction_line_id` (and `cost_layer.source_inventory_transaction_line_id`, `cost_layer_consumption.consuming_transaction_line_id` / `cost_ledger_entry_id`, `cost_revaluation_line.inventory_transaction_id`, `cost_variance.*transaction*`, `landed_cost_allocation.cost_ledger_entry_id`); it is the cost side that lacks the FK. Restate the inventory of logical edges accordingly. |
| M-04c | "Introduce source-doc registry + `DocumentLink`" | **WRONG (as new)** | `platform.document_link` already exists (`app/core/models/platform.py:283-291`, created in `0001_platform_core.py:566`, append-only) and is already written by counts (`counts/repository.py:422-434`), procurement (`procurement/service.py:4428`), quality, pricing. Adopt/extend it (it has no FK and no role/stage column); do not "introduce" a second link table. |
| M-05 | Document numbers nullable / non-unique (see B-07) | **WRONG on counts; PASS on substantive gap** | 8/8 nullable, 5/8 unique, 3 costing lack unique; policy decision still needed. |
| M-06a | `inventory_transaction_detail` has no natural unique key; no line `qty_base<>0` check; no detail/header sum DB constraint | **PASS** | `inventory_ledger/tables.py:167-190` (PK only), `:130-156` (line has no qty check); service-only validation `service.py:147-244`. |
| M-06b | "add line non-zero check" / `qty_base<>0` | **WRONG for value-only** | T-04/05/06/19/24/25/26/27/28 are value-only with `qty_base = 0` (`service.py:36-44,163-168`). The design rule is `qty_base <> 0 OR movement_type IN (value-only set)` (model-audit §2.3 cites `design/DATA-MODEL.md:330`). A plain `<> 0` CHECK breaks all value-only flows. |
| M-06c | "Deduplicate existing details; add unique detail key" | **WRONG (conflicts with append-only)** | `inventory_transaction_detail` is append-only by trigger and loses UPDATE/DELETE grants (`0008_ledger_core.py:68-83,126`). Existing duplicates cannot be deleted through the normal path, and a unique index cannot be created while they exist. Needs policy (historical exception + trigger/unique for new rows, or a rebuild decision) — not "dedupe". See G-07. |
| M-07 | Count snapshot: no `uom_id`; lot/serial columns lack FKs; `ck_inventory_count_line_snapshot` is `snapshot_qty = snapshot_qty` | **PASS** | `counts/tables.py:232`; no lot/serial FKs on line/snapshot (module docstring says deliberate, `counts/tables.py:1-8`); `0014_counts.py` compiles this metadata so the tautology is installed on a fresh DB. |
| M-08a | `inventory_balance.value_base`, `qty_backordered` unowned; `inventory_balance_lot.qty_committed` never updated | **PASS** | `_apply_balance_deltas` inserts constants `qty_committed=0, qty_on_order=0, qty_backordered=0, value_base=0` and only updates `qty_on_hand` (`service.py:535-553`); lot upsert updates only `qty_on_hand` (`service.py:570-584`). |
| M-08b | "`GroupAverageBalance` duplicates ItemCost state for group items" | **WRONG** | `group_average_balance` has **no writer at all** — only `list_group_average_balances` (`costing/repository.py:660-666`) and a read service (`costing/service.py:913-915`); no INSERT/UPDATE anywhere in `app`. It is an empty dead table, not a competing copy. |
| M-09a | Item master allows 6 methods (no LOT) while costing allows 7 | **PASS** | `item_master/tables.py:226` (6, no LOT) vs `costing/tables.py:49` / engine `COSTING_METHODS` (7). |
| M-09b | "`item_cost` for group items exists alongside `group_average_balance`" / "choose canonical group store" | **WRONG / incomplete** | The costing adapter always calls `get_or_create_item_cost(...)` **without** `location_costing_group_id` (`inventory_ledger/costing.py:63-74`); `CostObject.__post_init__` raises `CostingValidationError("GROUP_AVERAGE requires a location_costing_group_id")` (`costing/engine.py:165-167`). Net effect: any posting for a `GROUP_AVERAGE` item fails with `COSTING_ERROR` 409; `item_cost` group rows cannot be created properly and `group_average_balance` has no writer. M-09 understates this as a storage-choice issue. Also "guard GROUP_AVERAGE requiring group" already exists — the missing work is to resolve the group from `location_costing_group_member` and pass it through; adding another guard is not the fix. |
| M-09c | Cost method immutability / `group_worksheet_guard` unused | **PASS** | `group_worksheet_guard` (`costing/service.py:917-918`) has no callers; `assert_group_worksheet_allowed` only in tests and an odd `CREATE_GROUP` call (`service.py:877`). |
| M-10a | Commitment is one mutable row without history; allocation not exposed; no PK (only unique `pk_alloc`) | **PASS** | `inventory_ledger/tables.py:300-323`; no history table/columns; no allocation route in `app/api/routers/inventory_ledger/router.py`. |
| M-10b | "expose allocation reads or explicitly internal" | **INCOMPLETE** | `inventory_commitment_allocation` has **zero application writers**: only `tables.py`, SQL triggers (`0013`) and tests reference it. `commit()` never allocates; `reallocate()` only emits an event and returns ACTIVE ids (`documents.py:257-277`); `released_at` is never set. Exposing reads would return empty; the real item is a missing write path. |
| M-11 | No Inventory Revenue/Revenue Detail; `v_stock_ledger` is posting-line not period summary; valuation detail layer-based; catalogue has no slug | **PASS** | `reporting/views.py:38-49` (V-01 posting-line), `:99-112` (V-04 from `cost_layer`); `reporting/catalogue.py` has no slug/Revenue entries; `grep -r 'slug' reporting` empty. |
| M-12 | Ledger not partitioned; costing partitions to 2027-12; serial history 6 months from migration; `ledger.partition.maintenance` no-op | **PASS** | `0011_costing.py:64-69,93-106` (24 months 2026-01..2027-12, no default partition); `0013_numbered_inventory.py:105-121` (6 months from run month); `handlers.py:965-969` no-op reason; no default partition anywhere. |
| M-13 | NetSuite live/catalogue deltas | **PASS** | See B-11. |
| M-14a | `transfer_order.posted_transaction_id` exists but no writer; T-10/T-11 only discoverable from `source_doc_type='TRANSFER_ORDER'` + `source_doc_id`; no stage column/link | **PASS** | `_common_doc` adds the column (`tables.py:327-334`); `fulfil_transfer_order`/`receive_transfer_order` only post T-10/T-11 and never update `transfer_order.posted_transaction_id` (`documents.py:810-1013`); no stage columns. |
| M-14b | Proposed single `fulfilment_transaction_id` / `receipt_transaction_id` is sufficient | **WRONG (insufficient)** | `fulfil_transfer_order` may be called from APPROVED/PARTIALLY_FULFILLED (`documents.py:827`) and sets header status `FULFILLED` after one call, but `receive_transfer_order` can be called **many times** (one T-11 per call, `documents.py:916-1013`); a single `receipt_transaction_id` loses earlier receipts. Need a receipt-link row (or a receipt document with its own txn link). `close_transfer_order` has no state guard and sets CLOSED from any state (`documents.py:1016-1025`) — so "CLOSED ⇒ T-10" is invalid. |
| M-15 | `inventory_worksheet_line` has no `ownership`/`uom_id` | **PASS** | `inventory_ledger/tables.py:490-523`; also no item/location/status FKs on worksheet line (I-01 covers). |
| M-16 | `inventory_in_transit.status` goes IN_TRANSIT → always PARTIALLY_RECEIVED; RECEIVED never written | **PASS** | `documents.py:884-886,990`; no `RECEIVED` string in `documents.py`. Also `transfer_order.receipt_status` never becomes RECEIVED (`documents.py:1006`), and a fully received row stays qty 0 / PARTIALLY_RECEIVED. |

### 1.3 Missing / falsely reported rows (R-01..R-08)

| Ref | Claim | Verdict | Evidence / correction |
|---|---|---|---|
| R-01a | `post_import` creates DRAFT adjustments then marks rows/batch POSTED without posting; `inventory_transaction_id` stays NULL | **PASS** | `documents.py:1560-1626` calls `create_adjustment` (`:314-363`, inserts DRAFT only, never posts) and then sets row `POSTED` (`:1602-1605`); `post_adjustment` is never called for the draft. `import_batch_row.inventory_transaction_id` (`tables.py:608`) is never written anywhere in the code. |
| R-01b | Repair path: "for each row classify: (a) real draft adjustment exists → post it once, set txn; (b) no adjustment → reset" | **WRONG / not executable as written** | No link exists between an import row and its adjustment: `create_adjustment` writes no `import_batch_id`, no row id, no idempotency key; `adjustment_source` defaults `MANUAL`; the only trace is `memo = f"import {row_number}"` for non-OPENING_BALANCE (none for opening), which is ambiguous across batches; `create_adjustment` accepts but ignores `idempotency_key` (`documents.py:314-363`). Also `inventory_transaction.import_batch_id` exists but `post_adjustment` never sets it. A reliable row→draft mapping must be in the repair design (e.g., created_at + batch window + memo/qty/item matching with human review, or a new link column first). |
| R-02 | Revaluation / COGS post only flips status + emits event; landed actual posting only from procurement bridge | **PASS** | `costing/service.py:510-538` (no txn; event payload even carries `"posted_transaction_id": document["id"]`, a revaluation id — misleading), `:791-820` (event with `posted_transaction_id: None`); `transition_landed_cost` `:583-645` inserts allocations/events only; real T-26/T-27 posting is `procurement/service.py:4442-4552` and it sets `landed_cost.posted_transaction_id` (`:4521`). So "POSTED cost doc with NULL posted_transaction_id" is true for direct transitions but **not** for bridge-posted landed costs; the check must exclude/understand the bridge. |
| R-03 | POSTED stock doc with non-existent / duplicate / wrong-state `posted_transaction_id`; no FK/unique; only 4 unique constraints + count partial index | **PASS (with G-01 caveat)** | No FK; 5 ledger docs unprotected. The "$4 unique" are consignment + 3 costing, all NULLS NOT DISTINCT. Repair "only if unambiguous" is right. |
| R-04 | Projections partially updated / hard-coded zeros / lot committed not updated | **PASS (incomplete map)** | `service.py:517-584`; see M-08 and G-20 for the omitted unowned columns. |
| R-05 | Orphans for proposed FKs; no global orphan check | **PASS** | No orphan job exists; `ledger.reconcile_balances` only checks existing balance rows against detail truth and omits missing balances/most FKs. 39 migration-only FKs confirmed. |
| R-06 | Count `CANCELLED` has no API path; generated plan counts use `CYCLE` though create enum is only MANUAL/CALCULATED; approval does not block zero/negative | **PASS, qualified** | No cancel route in `app/api/routers/counts/router.py`; `generate_from_plan` writes `count_type="CYCLE"` (`counts/service.py:282`) while `CountCreate.count_type` is `Literal["MANUAL","CALCULATED"]` (`contracts/counts/schemas.py:69`). **Qualification:** negative *counted_qty* is already blocked at capture (`counts/service.py:445-447,492-494`), DB check (`tables.py:230`) and trigger (`0014_counts.py:84-98`); zero counted is legitimate. What is missing is an approval-time guard on resulting on-hand under BLOCK; T-20 posting itself goes through the ledger's negative policy (`service.py:366-379`) and will raise `NegativeInventoryBlocked` at post time. Say "no approval-time resulting-on-hand guard" rather than "approval accepts negative counts". |
| R-07 | Rows outside partition windows / missing partitions | **PASS** | See M-12; plus no default partitions. Add a min-bound check too (C-16). |
| R-08a | Import status machine exists but posting is not actual | **PASS** | `import_batch` statuses `tables.py:584-590`; `post_import` as R-01. |
| R-08b | "retry path may reuse created draft"; "on retry use the same row key; never re-create a second adjustment" | **WRONG about current behaviour** | `retry` calls the same `post_import` (`router.py:685-687`); `post_import` selects only `status IN ('VALID','PENDING')` (`documents.py:1563-1566`), so `FAILED` rows are never retried, while an earlier failed attempt may already have created a DRAFT adjustment; a re-queued VALID row would call `create_adjustment` again (ignored idempotency key) → **new** draft, not reuse. Also `success_count = :posted` is overwritten on retry (`:1615`), so retrying a POSTED batch resets `success_count` to 0. |

### 1.4 Missing constraints / integrity rules (I-01..I-10)

| Ref | Claim | Verdict | Evidence / correction |
|---|---|---|---|
| I-01a | Missing current-state FKs: balance(item/location/status), commitment(item/location/status), in-transit→TO line; worksheet lines; count lot/serial | **PASS** | Metadata walk: `inventory_balance` has only tenant+lot+serial FKs; `inventory_commitment` only tenant; `inventory_in_transit` only tenant; worksheet line only header; count line/snapshot lot/serial no FKs. |
| I-01b | "line status/uom" missing FKs | **WRONG** | `0008_ledger_core.py:136-139` closes `fk_line_item`, `fk_line_location`, `fk_line_status`, `fk_line_uom`. They are migration-only (not in metadata), which is the real thing to record. If you meant a different table, name it. |
| I-01c | Scope of FK candidates | **INCOMPLETE** | Omits `inventory_balance_bin.item/location/bin/status` and `inventory_balance_lot.item/location/status` (only lot/serial FKs exist), `inventory_transaction_detail.inventory_transaction_id → header`, and `inventory_in_transit.item/from_location/to_location`; add them or explain why not. |
| I-02a | 5 ledger docs lack unique `posted_transaction_id`; no FK anywhere | **PASS** | 5 docs no unique; no FK on any `posted_transaction_id`; counts fixed by `0031` partial index. |
| I-02b | "3 costing docs not unique" | **WRONG** | `costing/tables.py:389,450,795` declare `UniqueConstraint(..., postgresql_nulls_not_distinct=True)`, compiled into DDL by `0011_costing.py:76-77` / `0012_costing_standard.py:33-34`; `consigned/tables.py:160-165` has the same. They are **over**-unique (one NULL per tenant), not under-unique. See G-01. |
| I-03 | No immutable-after-posting trigger on ledger documents; only 3 ledger fact tables lose UPDATE/DELETE by grant | **PASS** | `0008:68-83` append-only only on transaction/line/detail; `:126` REVOKE only those 3; no posting-immutability trigger on adjustment/worksheet/transfer/TO/distribution. Counts have one (`0014:119`). Add design requirement: reversal updates status (`documents.py:484-500`) must remain allowed, or move to a compensation-only flow. |
| I-04 | Status CHECKs on 8 ledger status columns; movement-direction check; detail/sum checks | **PASS** | B-08; no `movement_direction` check; no qty/detail sum DB checks. `DOC_STATUSES` unused. |
| I-05 | Balance metadata ↔ DDL drift: `qty_available` generated only in 0010; `ck_balance_on_hand` missing in DDL; `ck_balance_lot_committed` missing in metadata; names differ | **PASS** | `0010_ledger_balances.py:39-44` (generated; `ck_balance_committed`, `ck_balance_serial`; no `ck_balance_on_hand`, `uq_inventory_balance_key`, `uq_inventory_balance_tenant_id_id`); `0010:96` `ck_balance_lot_committed`; metadata `inventory_ledger/tables.py:180-225` has `qty_available` as a plain default-0 column and `ck_balance_on_hand`, `uq_balance_key`, `ck_balance_committed`, no lot committed check. `service.py:545`'s `ON CONFLICT ON CONSTRAINT uq_inventory_balance_key` only works against the DDL naming. |
| I-06 | Allocation no PK; duplicate `uq_alloc_serial`/`uq_alloc_active_serial`; unconditional `uq_commitment_source` + partial active-source index | **PASS** | `inventory_ledger/tables.py:300-323` (unique `pk_alloc`, no PK); `0009:18-28` and `0013:347-350`; `tables.py:295` unconditional + `0009:18-22` partial. |
| I-07a | INTEGER `ledger_sequence`/`last_ledger_sequence`; UUID4 ids; bigint/uuidv7 target | **PASS** | `inventory_ledger/tables.py:84,207` INTEGER; `service.py:388` `uuid.uuid4()`; `costing` uses BIGINT for its seq. |
| I-07b | "`max()+1` race" / "only per-key advisory lock" implies collision risk | **WRONG (overstated)** | `_next_sequence` takes `pg_advisory_xact_lock(hashtextextended('ledger_seq:<tenant>',0))` then `max()+1` (`service.py:269,298-301`). The lock is transaction-scoped and held through COMMIT, so concurrent same-tenant posts serialise; no collision under READ COMMITTED. Real issues are INTEGER capacity, long lock across an entire posting, full max scan, and no DB sequence. A type change to BIGINT is a table rewrite (not additive). Don't sell a non-existent race as the reason. |
| I-08 | No DB sum checks; only service validation; detail schema no key | **PASS** | See M-06a. |
| I-09 | Deferred item/site FKs never closed; worksheet group guard unused; triggers absent | **PASS** | `item_inventory.stock_uom_id` etc. not in any FK closure; `group_worksheet_guard` uncalled; no worksheet prohibition triggers; `documents.py:500-590` worksheet create does not check group/serial/consigned. |
| I-10 | Report/view semantics + typed rows + slug | **PASS** | M-11 evidence; `ReportPage` untyped (API review). |

### 1.5 Reconciliation checks C-01..C-18 and the SQL sketch

This is where the plan is least safe. Every check that says "0 mismatches" is a proposed acceptance gate; a check that
misunderstands the grain either blocks clean data or hides drift. The table gives the verdict and the required fix.

| Ref | Stated rule | Verdict | Test against actual columns/grain |
|---|---|---|---|
| C-01 | header totals vs sum of line qty/value; SQL sketch | **PASS (SQL valid)** | Header columns are NOT NULL (`inventory_ledger/tables.py:95-96`), and `post()` writes both from the same movement list (`service.py:416-424,446-468`), so `<>` is null-safe here and should be 0 for all app-posted data. It catches only out-of-band writes. The sketch groups correctly and joins on tenant+id. No correction needed (could add `WHERE t.tenant_id = :tenant` for per-tenant runs). |
| C-02 | sum detail qty/value per line vs line; allow no-detail lines only where the model says no bin/lot/serial split | **WRONG** | **Two false-positive classes.** (1) **Value:** receipts post details with `value_base` defaulted to 0 (`procurement/service.py:2431-2440`; `validate_command` sets `detail["value_base"] = detail.get("value_base", 0)` `service.py:210-241`), then costing overwrites only the *line* `value_base` (`service.py:398-416`). `post()` inserts details from `detail["value_base"]` (`service.py:476-490`). Therefore `SUM(detail.value_base) = 0 != line.value_base` for every costed receipt (and any default detail created before costing). (2) **No detail:** for value-only calls that pass the empty placeholder (`procurement/service.py:4498` etc.), `post()` **skips** the detail row (`service.py:467-478`); the line has qty 0 and value ≠ 0, so a naive sum is 0 vs nonzero. *Fix:* restrict C-02 to physical lines (`l.qty_base <> 0`); compare `SUM(detail.qty_base)` only; treat detail value as a separate, currently broken projection (see G-03) or allocate value to details during posting and backfill. Do not present value as a pass condition until that is decided. |
| C-03 | grouped signed **line** qty by full stock key incl. `qty_class` vs `inventory_balance.qty_on_hand`; missing balances = 0; SQL sketch | **WRONG** | **Balances are written at detail grain, not line grain.** `_balance_delta` builds keys from each `movement["details"]` (detail status/ownership/lot/serial + line `qty_class`) and `_apply_balance_deltas` upserts exactly those keys (`service.py:317-340,517-553`). Receipts put `bin/lot/serial/status/ownership` on details while the line has defaults (`procurement/service.py:2421-2444`; WMS `wms/service.py:1281-1292`; TO serials `documents.py:868-881`; manufacturer serials `manufacturing/service.py:2195-2204`). A line-grain `truth` therefore splits into "missing" lot/serial rows plus an extra NULL-lot row → massive false positives. **Second false positive:** value-only lines have `qty_base = 0`; if no balance row exists for that key (no physical stock there), the truth-only group has qty 0 and `NULL IS DISTINCT FROM 0` is true, so the SQL flags every cost-only/vendor-bill item as a "missing balance row". *Fix:* use detail truth joined to line for `qty_class`; exclude zero-qty/value-only lines; detect missing balances only when the truth total is non-zero (or filter `l.qty_base <> 0`). Corrected SQL below. Note the existing nightly job already uses detail grain but omits `qty_class` — see G-16. |
| C-04 | sum `inventory_balance_bin.qty_on_hand` by non-bin key vs ON_HAND balance; "only where bins used" | **WRONG (equality is not invariant)** | The writer creates bin rows only when `detail.bin_id IS NOT NULL AND qty_class='ON_HAND'` (`service.py:522-527`), and nothing in generic ledger posting requires a bin (`validate_command` allows `bin_id=None`; only `approve_distribution` calls `LocationResolver.validate_posting_position`, `documents.py:1385-1407`; `item_inventory.use_bins/bin_required_on_txn` are resolved in `traceability/resolver.py:182-184`, not in `post()`). A position with both binned and unbinned on-hand has `SUM(bin) < balance.qty_on_hand`; equality would false-positive. "Only where bins used" is not a predicate. *Fix:* compare `inventory_balance_bin` to detail truth for `bin_id IS NOT NULL` at `(tenant,item,location,bin,status,ownership,lot,serial)` grain; and separately assert `<=` on the non-bin position, or `= 0` unbinned only for items where `bin_required_on_txn` is enforced (it currently is not). |
| C-05 | sum `inventory_balance_lot.qty_on_hand/qty_committed` vs `inventory_balance`; lot table has no `qty_class`, writer folds IN_TRANSIT; "no lot row without lot" | **PARTIAL / WRONG for qty_committed** | For **qty_on_hand**, the stated direction is right if you aggregate balance **across `qty_class` *and* `serial_id`** — the lot writer keys on `(item,location,lot,status,ownership)` and ignores serial (`service.py:528-534,570-584`), while `inventory_balance` is keyed per serial. The plan mentions only `qty_class`; omitting serial aggregation creates false positives for serialized+lot stock. For **qty_committed**, the comparison is meaningless: the lot writer never sets it, and `_insert_balance_committed` only updates rows with `lot_id IS NULL AND serial_id IS NULL` (`documents.py:59-90`), so there is no lot-level balance committed to compare with — it will be 0=0 and give false assurance. "no lot row without lot" is trivial (`lot_id NOT NULL`, `tables.py:251`). *Fix:* qty_on_hand only, aggregate qty_class+serial; exclude or derive qty_committed from allocations once an allocation writer exists. Also `inventory_balance_lot.expiry_date` is never written (unowned; `traceability_numbered/repository.py:237` returns it). |
| C-06 | active commitment sums vs `inventory_balance.qty_committed`; fulfilled/released/backordered bounds; no negative/over-commit | **WRONG / underdefined** | Derive as-built from code: commit adds to balance (`documents.py:156-158`), release subtracts (`:200-206`), **fulfilment does not touch balance.qty_committed** — it only updates commitment `qty_fulfilled`/status (`:1108`). Therefore `balance.qty_committed = Σ (qty_committed − released_qty)` over commitments with `status <> 'RELEASED'` (for the key and `lot/serial IS NULL`, `qty_class='ON_HAND'`) — *not* "Σ active" if "active" means status ACTIVE (a PARTIALLY_FULFILLED/FULFILLED commitment's balance remains). State the formula explicitly. Bounds: DB only has `qty_committed > 0`, `qty_fulfilled <= qty_committed` (`tables.py:290-295`) and `released_qty >= 0` (0009:50); there is **no** `qty_fulfilled + released_qty + qty_backordered <= qty_committed`. `release_commitment` sets `current = qty_committed` (original, not remaining) and allows `release_qty <= current` on every call, so repeated releases can make `released_qty > qty_committed` and steal from other commitments at the same key (`documents.py:187-206`). `inventory_commitment.qty_backordered` and `inventory_balance.qty_backordered` have **no writer**; `qty_on_order`'s only writer is the uncalled `apply_on_order_delta` (`facade.py:170-186`; no callers in `app/modules`), so "backordered bounds" is vacuous and "over-commit" must include `qty_committed <= qty_on_hand` (an issue can reduce on-hand below committed; only on-hand≥0 is guarded). *Fix:* write the exact formula + bounds; add checks for `released_qty <= qty_committed`, `qty_fulfilled + released_qty + qty_backordered <= qty_committed`, and `qty_committed <= qty_on_hand` (policy-permitting); fix `release_commitment` to use remaining. |
| C-07 | active allocation sum per commitment ≤ committed; serials active at most once | **PASS as a rule, but VACUOUS today** | `inventory_commitment_allocation` is never inserted/updated by application code (grep: only tables, migration triggers, tests). `commit()` creates no allocation; `reallocate()` is a no-op emitting an event (`documents.py:257-277`); `released_at` never set. Serial uniqueness is already DB-enforced by `uq_alloc_serial` (0009) and duplicate `uq_alloc_active_serial` (0013). A "0 violations" result proves nothing. Add the missing writer (allocate on commit / release on release / reallocate) before claiming C-07; otherwise mark N/A. |
| C-08 | serial balance qty ≤ 1; projection = latest history/detail; every serial has one current position | **WRONG / underdefined** | (a) The row-level `ck_balance_serial` exists in DDL (`0010:44`), but the meaningful check is **per serial across all balance rows** (`SUM(qty_on_hand) <= 1`, qty matches presence) — per-row checks cannot catch a serial in two positions. (b) The trigger updates `state, current_location_id, current_status_id, ownership, last_transaction_id` but **never `current_bin_id`**, and history inserts **omit `from_bin_id`/`to_bin_id`** (`0013:203-232`); so bin equality would fail and bin tracking is simply absent. (c) `COMMITTED`/`RELEASED` history rows have no `to_location_id`/state-location move (`0013:270-320`); "latest history" must be limited to positioning events, not allocation events. (d) Registered serials start `state='UNKNOWN'` with no balance (see the test fixture `test_serial_projection_matches_history.py:65-80`); "every serial has one current position" would flag them unless scoped to serials referenced by ledger details or state<>UNKNOWN. (e) `SERIAL_STATES` includes `IN_TRANSIT`, but the trigger maps IN_TRANSIT legs to `AVAILABLE`; state is never IN_TRANSIT. *Fix:* define the check over state/location/status/ownership (+ not bin) for the latest positioning event; separate allocation state; aggregate qty per serial. |
| C-09 | TO line `qty_in_transit = qty_fulfilled − qty_received`; matches `inventory_in_transit`; `qty_class=IN_TRANSIT` balances | **WRONG (tautology + wrong grain)** | (a) The first equality is already enforced by trigger `trg_to_line_in_transit` on every INSERT/UPDATE (`0009:29-46`); a check adds nothing (it cannot see trigger-bypassed rows). The non-tautological checks are: TO line `qty_fulfilled`/`qty_received` vs the ledger's T-10/T-11 lines, `inventory_in_transit.qty_in_transit` vs line, and balances vs these. **Caution:** T-10 consists of an out leg and an in-transit leg; T-11 has a transit −qty leg and an on-hand +qty leg; unfiltered `SUM(qty_base)` per source line is **zero**. You must filter `qty_class='IN_TRANSIT'` (or the on-hand leg) and `source_doc_type='TRANSFER_ORDER'`/`source_doc_id`/`source_line_ref`. (b) `inventory_in_transit` is per TO line, with no `inventory_status_id`/`ownership`/`lot` (`tables.py:424-445`), while the balance is keyed by `item, location=to_location, status, ownership, qty_class, lot, serial`. Compare only after grouping balances by `(item, to_location)` with the default `AVAILABLE` status + `OWNED` and `qty_class='IN_TRANSIT'`, splitting serials; do not compare row-to-row. (c) `inventory_in_transit` rows remain qty 0 / PARTIALLY_RECEIVED after full receipt and can remain >0 after `close_transfer_order` (no state guard, `documents.py:1016-1025`); C-09 should treat those as data defects, not hide them. (d) `inventory_in_transit.value_base` and `expected_receipt_date` are never written (value always 0); `transfer_order_line.qty_closed` is never written; `in_transit_ownership` is stored but never used by fulfilment (`documents.py:732-740, 861-881`). |
| C-10 | `item_cost.qty_on_hand/value_base/avg_cost` vs ledger/cost entries/layer sums; "decide GroupAverageBalance source" | **UNVERIFIED / underdefined** | No SQL and no grain. `item_cost` is per `(item, location, location_costing_group, lot, serial)`; it has no `qty_class`. The adapter values all physical movements including `qty_class='IN_TRANSIT'` without telling costing the class (`inventory_ledger/costing.py:82-160`), so a TO at destination adds to `item_cost.qty_on_hand` before on-hand receipt; a naive "item_cost.qty_on_hand = ledger ON_HAND" check will be wrong. State which movements/cost objects are in scope and whether in-transit is included (settings exist but are unused: `group_average.include_in_transit`). Group-average store cannot be reconciled until G-08 is fixed. Mark as decision-dependent until D-07. |
| C-11 | posted doc `posted_transaction_id` unique, exists, txn exists, source doc matches; "POSTED rows with NULL excluded from valid" | **PASS as rule, need scope corrections** | Must be family-specific: 5 ledger docs (partial unique to add, no FK), 3 costing docs (currently over-unique → G-01), `inventory_count` (partial unique, zero-variance POSTED counts legitimately have NULL — see C-13), `consignment_ownership_transfer` (NULLS NOT DISTINCT bug), `transfer_order` (never POSTED/NULL; decide whether to include its posted column at all). "Source doc matches" needs a mapping per family: landed costs posted from the bridge point at `VENDOR_BILL` or `ITEM_RECEIPT`, not `COSTING_LANDED_COST`; revaluations/COGS create no txn today. Add these. |
| C-12 | POSTED import rows have `inventory_transaction_id` → real txn; batch status matches rows; 0 POSTED without txn | **PASS direction; batch rule underdefined and currently violated** | The column exists (`tables.py:608`) but no FK and no writer → the check will flag all current POSTED rows (intended detection). For "batch status matches rows": `validate_import` sets batch `PARTIAL` when any row INVALID (`documents.py:1551-1557`); `post_import` ignores INVALID rows and sets batch `POSTED` when `failed == 0` (`:1613`), so a batch with INVALID rows can read POSTED. `success_count` is set to this run's `posted` (`:1615`) → retry of a POSTED batch overwrites to 0. Define: POSTED batch ⇒ all rows POSTED and success_count = count; PARTIAL ⇒ mix; and check counts. Also decide other import types (`COUNT`, `ITEM`, `PRICE`, `OPENING_SERIAL`) which currently all get turned into adjustments; only rows that create a transaction can satisfy the link. Add `inventory_transaction.import_batch_id` (exists, `tables.py:103`, never set by `post_adjustment`) to the linkage. |
| C-13 | snapshot/line variance arithmetic; count snapshot revisions; posted txn; negative/zero guard; count line uom not null | **WRONG / overly vague** | (a) `inventory_count_line.variance_qty` is a **GENERATED** column (`counts/tables.py:218`), so checking `variance = counted − snapshot` is tautological. The useful checks are: line.snapshot_qty = latest `inventory_count_snapshot` for the position (an existing helper `assert_snapshot_consistency` at `counts/engine.py:499-515` is **never called**), and T-20 line deltas = approved variance per key (not in C-13 at all). (b) "Snapshot revisions": there is no revision column; `recalculate_snapshot` sets `recalculated_from_id` to an arbitrary position's prior snapshot id (`counts/service.py:662`) and computes a revision as `count(distinct snapshot_at)+1` (`:688`); the unique key includes `snapshot_at` (`counts/tables.py:271-275`). A lineage check as stated is not well-defined; define revision semantics or add a key. (c) "posted txn": **zero-variance counts legitimately end POSTED with `posted_transaction_id = NULL`** (`counts/service.py:714-717` returns after setting POSTED when `movements` is empty). A blunt "POSTED ⇒ txn" rule false-positives; use `POSTED and has non-zero variance ⇒ txn` or treat zero-variance POSTED as an explicit exception. (d) Negative/zero: see R-06; negative counted is already blocked; approval-time on-hand guard absent; T-20 goes through ledger BLOCK. (e) "line uom not null" is already a DB NOT NULL (`counts/tables.py:215`); snapshot has no uom at all; `load_positions` can set `uom_id=""` if the item has no base UoM (`counts/repository.py:305`), so the check should be non-empty once snapshot uom is added. (f) Missing: count line/snapshot have **no `qty_class`**; `load_positions` reads all balances incl. IN_TRANSIT (`counts/repository.py:292`); `build_t20_movements` never sets qty_class → T-20 posts ON_HAND (`counts/engine.py:443-465`). A count can snapshot and adjust in-transit stock as on-hand. This must be in M/C-13. |
| C-14 | orphans for proposed FKs: balances/commitments/transit→item/location/status; lines→item/location/status/uom; detail→parent; count lot/serial | **PASS as an approach; narrow the list** | "lines→status/uom" and "detail→parent" are already enforced by 0008/0013 (or detail→line at least); don't manage them as new. Add `balance_bin`/`balance_lot` item/location/status, detail→transaction header, in-transit location/item, etc. (I-01c). Also include the 39 migration-only FKs in the expected set, and run the orphan check against **installed catalogs** not metadata. |
| C-15 | null/duplicate document numbers; duplicate natural keys; weird ownership/qty_class values | **PASS intent; needs sequencing** | Current null `document_number` values would fail a "0 null" gate before M-05's backfill; run only after. Balance/commitment have no `ownership`/`qty_class` CHECKs (only line does); `inventory_in_transit.status` has no check. Define allowed sets from the same enum source (I-04). |
| C-16 | max business date < next partition bound; no serial history before earliest partition | **PASS intent; incomplete** | Three partitioned parents with different keys/windows: `cost_ledger_entry.effective_date` (2026-01..2027-12), `cost_layer_consumption.created_at` (same 24 months), `serial_number_history.occurred_at` (6 months from migration month, `0013:105-121`); no default partitions. "Next partition bound" and "business date" are ambiguous. Check min **and** max for all three, month coverage, and no rows outside existing partitions. `cost_layer_consumption` is `created_at` not a business date. Also record the migration run month for serial windows. |
| C-17 | document statuses in allowed sets; no posted+void; count states reachable; import states match | **PASS intent; define** | No DB status CHECKs on the 8 ledger columns, so "allowed sets" must come from explicit per-table lists (state machines + actual update paths). "Count states reachable": `CANCELLED` is in `COUNT_TRANSITIONS` and DB check but has no API path — decide whether reachable means engine-declared or delivered; otherwise the check passes while the gap remains. `transfer_order.fulfilment_status` never `PARTIALLY_FULFILLED`, `receipt_status` never `RECEIVED`; import state mismatch is C-12. |
| C-18 | FULFILLED/CLOSED ⇒ T-10 exists; receipt stage T-11 when received; stage IDs resolve; header status matches fulfilment/receipt state | **WRONG** | (a) `close_transfer_order` sets `status='CLOSED'`, `receipt_status='CLOSED'` from **any** state with no guard (`documents.py:1016-1025`) → a CLOSED order may never have had a T-10; "CLOSED ⇒ T-10" false-positives. Use `fulfilment_status='FULFILLED'`/`qty_fulfilled>0` or header `status='FULFILLED'` (set only after T-10) instead. (b) `receipt_status`/`inventory_in_transit.status` never become `RECEIVED`; "when received" must be `qty_received>0` or `receipt_status='PARTIALLY_RECEIVED'`; there can be **multiple T-11** per order, so a single `receipt_transaction_id` cannot represent receipt stage — use a received-quantity link table (or one link per T-11). (c) "header status matches fulfilment/receipt state": `status` is set FULFILLED on any fulfilment (even qty < requested; `documents.py:906-908`); `receipt_status` is set PARTIALLY_RECEIVED even on the first (possibly full) receipt; `close` can happen with in-transit qty > 0. There is no valid mapping yet — implement M-16/state-machine fixes first, then define C-18. (d) "stage IDs resolve" requires new columns/first backfill; before links exist it is a review queue, as the plan says. |

#### Corrected C-03 (replace the sketch)

The as-built writer's truth is the detail rows, with `qty_class` from the line. `inventory_transaction_detail` has no
`qty_class`; `inventory_transaction_line` has it. Every physical `post()` writes at least one detail; value-only
placeholders are skipped. Use:

```sql
WITH truth AS (
  SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
         l.qty_class, d.lot_id, d.serial_id,
         SUM(d.qty_base) AS qty
  FROM inventory_ledger.inventory_transaction_line l
  JOIN inventory_ledger.inventory_transaction_detail d
    ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
  WHERE l.qty_base <> 0                 -- excludes value-only lines and qty-0 placeholders
  GROUP BY 1,2,3,4,5,6,7,8
)
SELECT b.tenant_id, b.id AS balance_id, b.qty_on_hand, truth.qty
FROM inventory_ledger.inventory_balance b
FULL JOIN truth
  USING (tenant_id, item_id, location_id, inventory_status_id,
         ownership, qty_class, lot_id, serial_id)
WHERE (b.id IS NULL AND COALESCE(truth.qty, 0) <> 0)                  -- missing non-zero balance
   OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(truth.qty, 0));
```

If legacy physical lines exist with **no** detail rows (possible only if data bypassed `post()`; the service always
creates one), add a `UNION ALL` fallback from `inventory_transaction_line` only for lines with no detail. Do not fall back
blindly: the writer's balance is detail-derived, so the detail truth is the right oracle. Also fix the nightly job's SQL
(G-16) to the same grouping + full join.

Do **not** ship C-03 as written; on any lot/serial receipt it will report drift that does not exist, and on cost-only
transactions it will report missing balances that should not exist.

---

## 2. Issue register (ranked)

Severity key: **BLOCKER** = must change before approval/execution because the plan as written would fail, be unsafe, or
make a false gate; **MAJOR** = material omission or incorrect claim that must be fixed in the plan/work item;
**MINOR** = precision/consistency or documentation.

### BLOCKER

**G-01 — Costing/consignment `posted_transaction_id` uniqueness is inverted (I-02, M-05, R-02, C-11).**
*Evidence:* `costing/tables.py:389,450,795` and `consigned/tables.py:160-165` define `UNIQUE NULLS NOT DISTINCT
(tenant_id, posted_transaction_id)`; `0011_costing.py:76-77`, `0012_costing_standard.py:33-34` and `0027` compile these
into DDL. `landed_cost.posted_transaction_id` is set only by the procurement bridge (`procurement/service.py:4521`), and
`cogs_adjustment` / `cost_revaluation` never set it. With every unposted row having NULL, PostgreSQL allows **one** row
per tenant in each of `landed_cost`, `cogs_adjustment`, `cost_revaluation`, and `consignment_ownership_transfer`; a second
DRAFT document fails with a unique violation. This is exactly the bug `0031_count_post_txn_idx.py` documents and fixes for
counts ("a tenant could hold only one count whose posted_transaction_id was NULL... every additional DRAFT/OPEN count
failed with an unhandled 500"). `costing/service.py` creates these docs with no `posted_transaction_id`, so the failure is
only avoided in tests because each test rolls back and creates at most one per table/tenant. *Required:* replace all four
constraints with partial unique indexes `(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL`
(follow the 0031 idempotent pattern — see G-05), and correct I-02 ("3 costing docs not unique" → "3 costing docs +
consignment transfer are over-unique with NULLS NOT DISTINCT; that must be fixed before adding the ledger partial
uniques"). Verify on an installed DB whether these constraints actually exist (they depend on when 0011/0012/0027 first
ran) — another reason for G-05's installed-schema baseline.

**G-02 — C-03 and its SQL sketch are at the wrong grain and flag value-only lines.**
*Evidence:* `_balance_delta` / `_apply_balance_deltas` (`inventory_ledger/service.py:317-340,517-553`) build balance keys
from `details[]`; procurement receipts pass `lot_id/serial_id/status/ownership` only inside `details[]`
(`procurement/service.py:2421-2444`), etc. Value-only lines have `qty_base=0` (`service.py:163-168`) and no physical
balance. The sketch computes `truth` from `inventory_transaction_line` and flags truth-only rows with NULL balance even
for qty 0. *Required:* replace with the corrected query in §1.5; verify against a copy seeded with a lot receipt and a
cost-only vendor bill before making it a gate. Also rename the row "grouped signed **detail** qty".

**G-03 — C-02 value sum fails for every costed receipt; no-detail value-only lines are also flagged.**
*Evidence:* `procurement/service.py:2431-2440` details omit `value_base`; `validate_command` defaults `detail.value_base`
to 0 (`service.py:210-241`); costing sets only `movement["value_base"]` (`service.py:398-416`), and details are inserted
with their own 0 (`service.py:476-490`). For value-only placeholder details, `post()` skips them (`service.py:467-478`).
*Required:* C-02 qty-only for physical lines; either (i) allocate the costed value to details in `post()`/backfill before
asserting `SUM(detail.value_base)=line.value_base`, or (ii) drop the value condition and record it as a known unowned
projection. Add a test fixture with a receipt + lot detail + costed value and a landed-cost T-26.

**G-04 — `qty_base <> 0` line CHECK breaks all value-only postings.**
*Evidence:* `VALUE_ONLY_POSTING_TYPES` (`inventory_ledger/service.py:36-44`) requires `qty == 0` and non-zero value
(`:163-168`); posting types T-04/05/06/19/24/25/26/27/28 are value-only (`:32-35`); actual value-only movements have
`qty_base=0`. M-06 and Phase 2 step 2 propose a plain `qty_base<>0` check. *Required:* `CHECK (qty_base <> 0 OR
movement_type IN (...))` using the full value-only movement-type set (and decide the `movement_direction` values), or
`CHECK (qty_base <> 0 OR value_base <> 0)` — test that T-04/26/27 etc. still post. The same caveat applies to any
"non-zero line" check in I-04/I-08 tests.

**G-05 — Migrations compile live metadata; additive migrations are not safe by default; no installed-schema baseline.**
*Evidence:* `0008_ledger_core.py:62-65`, `0011_costing.py:76-77`, `0012_costing_standard.py:33-34`,
`0013_numbered_inventory.py:95-98`, `0014_counts.py:59-61`, `0027_consigned.py:57` all `CreateTable` from the current
`tables.py`; `0031_count_post_txn_idx.py:32-40` explicitly says "0014 compiles the current table metadata, so a fresh
database built after this fix already creates the partial index; an existing database has the old constraint", and shows
the idempotent pattern (drop-if-exists + `CREATE INDEX IF NOT EXISTS`). The only `ALTER TABLE ... ADD COLUMN` in the tree
uses `IF NOT EXISTS` (`0005_item_master_uom.py:52`). The plan proposes adding `uom_id` to `inventory_count_snapshot`,
new link columns, new checks/triggers, and six new FKs to tables created by these migrations — without stating how
tables.py and the historical migrations stay compatible. *Required:* (a) baseline must read **installed** `pg_constraint`,
`pg_indexes`, `pg_trigger` (not metadata; metadata itself is unreliable here) and record Alembic version; (b) every
additive change to an old table must use an idempotent guarded migration + matching metadata + fresh-upgrade test; (c)
plan must state the current chain's drift (e.g., a fresh DB has `uq_inventory_balance_key`, not `uq_balance_key`; a fresh DB
now has the counts partial index, not the NULLS NOT DISTINCT constraint); (d) the 39 migration-only FKs must be preserved
in metadata or an explicit expected-installed-schema snapshot, or "one DDL source" will silently drop them on a fresh
build. "no schema drift" cannot be asserted from metadata alone.

**G-06 — Import repair has no row→draft-adjustment identity; R-08 misdescribes retry.**
*Evidence:* no `import_batch_id`/row column on `inventory_adjustment`; `create_adjustment` does not use `idempotency_key`
(`documents.py:314-363`); `post_import` passes distinct per-row keys but they are discarded; `adjustment_source` stays
`MANUAL`; memo only for non-OPENING_BALANCE. `retry` is the same function (`router.py:685-687`); FAILED rows are excluded
by `status IN ('VALID','PENDING')` (`documents.py:1563-1566`); success_count overwritten (`:1615`). *Required:* design a
matching/recovery procedure that tolerates ambiguity (e.g., batch created_at window, item/qty/date/memo evidence, record
ambiguity as review; add an import link/`import_batch_id` in the rebuild) and say that draft discovery is a heuristic
until linkage exists. Add tests: two batches with the same row number, opening-balance rows, failed rows, rerun of a
POSTED batch.

**G-07 — Backfill plan conflicts with append-only triggers and revoked grants.**
*Evidence:* `inventory_count_snapshot` has `trg_inventory_count_snapshot_append_only BEFORE UPDATE OR DELETE`
(`0014_counts.py:113-116`); `inventory_transaction_detail` has `trg_inventory_transaction_detail_append_only`
(`0008:68-83`) and loses UPDATE/DELETE grants (`0008:126`). M-01 proposes `uom_id` nullable → **backfill** → NOT NULL on
snapshot; M-06/Phase 2 propose **deduplicate existing details** then add unique key. Both are UPDATE/DELETE on immutable
tables. *Required:* state the exception path explicitly: e.g., add snapshot `uom_id` as a new nullable column with a
default derived from the count line, then either leave it nullable for historical rows (preferred, no immutable UPDATE)
or perform a DBA-owned, audited trigger-disable with before/after counts; for detail duplicates, do not delete — either
accept a historical exception and enforce uniqueness for new rows (trigger/constraint design) or treat as a separate
remediation decision. Also note adding `NOT NULL` via `ALTER TABLE` rewrite / lock, and that snapshot backfill cannot use
the current count line's UoM if item base UoM changed later.

### MAJOR

**G-08 — Group-average costing is completely broken, not a duplicate-store choice (M-09, C-10, Phase 3 "Cost objects").**
`LedgerCostingAdapter._cost_object` (`inventory_ledger/costing.py:63-74`) never passes `location_costing_group_id`;
`CostObject.__post_init__` raises for `GROUP_AVERAGE` (`costing/engine.py:165-167`); `item_inventory.costing_method` allows
`GROUP_AVERAGE` (`item_master/tables.py:226`), so any posting for such an item fails with 409 `COSTING_ERROR`.
`group_average_balance` has no writer (M-08b) and `location_costing_group_member` is only written via group API. The
plan's "choose canonical group store (ItemCost projection; group balance derived)" cannot be executed because `item_cost`
rows for group items would have NULL group id and there is no group resolution. *Required:* add an M item "GROUP_AVERAGE
resolution and posting wiring is missing/broken" with code fix (resolve group by location member, pass group id, persist
item_cost per group; define item_cost vs group_average_balance). Then update M-09 to stop calling this "immutability/
guard" work; the guard already exists. Add a golden test: group item in group member location posts, out-of-group falls
back/ refuses per decision (`group_fallback_method` is also unused: `costing/engine.py:1729-1735`).

**G-09 — `inventory_commitment_allocation` has no writer; `reallocate` is a no-op; C-07 is vacuous (M-10, C-07, I-06).**
See §1.5 C-07 and M-10b. The plan's allocation work is "add PK, expose reads or internal, drop duplicate indexes" but no
INSERT/UPDATE exists: `commit()` does not allocate, serial COMMITTED projection trigger never fires in production,
`released_at` never set, `reallocate` only emits an event. *Required:* add "implement allocation writer/release/
reallocation (or explicitly retire allocations and the serial COMMITTED state)" as an M item; otherwise C-07's
"0 violations" is a false assurance and the M-10 "audit/reallocation" goal is unmet. Add tests that commit actually
creates an allocation when a bin/lot/serial is requested.

**G-10 — C-06 commitment formula is wrong/underspecified; over-release bug; backordered/unowned projections.**
See §1.5 C-06 and M-08a. Add the as-built formula, fix `release_commitment` to check cumulative remaining, add
`qty_fulfilled+released_qty+qty_backordered <= qty_committed` and `qty_committed <= qty_on_hand` (policy), and either
implement or explicitly retire `qty_backordered` / `qty_on_order` (the only `qty_on_order` writer is uncalled
`facade.py:170-186`). Also decide whether fulfilled commitments should reduce `balance.qty_committed` (today they do
not; "Σ active" will fail after the first partial fulfilment).

**G-11 — Counts have no `qty_class`; count positions read IN_TRANSIT balances; T-20 posts them as ON_HAND.**
*Evidence:* no `qty_class` in `app/modules/counts` or contracts (grep empty); `CountsRepository.load_positions` calls
`port.balances(item_id=..., location_id=..., limit=500)` **without** `qty_class` (`counts/repository.py:292`), and uses
`raw["qty_on_hand"]`; `inventory_balance` includes `IN_TRANSIT` rows with qty in `qty_on_hand`; `build_t20_movements`
sets no `qty_class` (`counts/engine.py:443-465`), so `validate_command` defaults ON_HAND. Count lines/snapshots are keyed
without qty_class (`counts/tables.py:56-64`). *Required:* add `qty_class` to count position key/line/snapshot (or restrict
counts to ON_HAND and exclude in-transit explicitly) and to T-20; add a check that count positions are ON_HAND only. This
is a missing field and a reconciliation blind spot; add to M-01/M-07/C-13.

**G-12 — C-04/C-05 don't match the as-built projection grain/conditions.**
C-04 equality ignores optional unbinned stock; C-05 must aggregate `serial_id` too and its qty_committed comparison is
vacuous. See §1.5. Fix checks; add the unbinned-vs-binned truth check; decide whether `bin_required_on_txn` should be
enforced in the ledger (today it is not), or C-04 must be `<=`/truth-based.

**G-13 — Serial projection checks would fail on legitimate data; serial bin fields never written; IN_TRANSIT state never set.**
See §1.5 C-08. Add: `current_bin_id` and history `from_bin_id`/`to_bin_id` are never populated by the trigger
(`0013:203-232` omits bins), `IN_TRANSIT` state never written (trigger maps transit legs to AVAILABLE/identity state),
`COMMITTED`/`RELEASED` events are non-positional, registered `UNKNOWN` serials have no balance. Define C-08 precisely
(per-serial aggregate qty; state/location/status/ownership from the latest **positioning** event, bin excluded until
fixed; scope to serials referenced by ledger history). Add serial bin tracking or explicitly drop the bin columns from
the model.

**G-14 — Transfer-order state machine, stage links and C-18 are not coherent.**
`close_transfer_order` can close from any state; `fulfil_transfer_order` sets `FULFILLED` on partial qty; `receive` can
be called repeatedly; `receipt_status` never `RECEIVED`; in-transit row can stay >0 after close (`documents.py:906-908,
1006,1016-1025`); `transfer_order_line.qty_closed` never written; `in_transit_ownership` never applied. `posted_transaction_id`
on TO never written and has no defined meaning for a multi-stage order. M-14's single `receipt_transaction_id` cannot
represent multiple T-11s. *Required:* define TO state machine + stage link table (one link per stage/transaction, or
receipt document with its own txn), fix close/partial state, add M-16's RECEIVED transitions, then write C-18 against
`qty_fulfilled`/`qty_received`/T-10/T-11 facts — not header status alone. Also release commitments on close/cancel
(today approve creates commitments; close leaves them ACTIVE and `balance.qty_committed` unchanged).

**G-15 — C-12/C-13/C-18 as written miss or misstate several legitimate outcomes.**
Zero-variance counts POSTED with NULL txn; batch POSTED with INVALID rows possible; success_count overwritten; import
types other than adjustments; C-13 snapshot revision has no field and `recalculated_from_id` is arbitrary; T-20 variance
not checked; C-18 CLOSED without T-10; no RECEIVED state. See §1.5 rows. Each needs an explicit expected-state table and
a test fixture for legitimate edge cases (zero variance, no-detail value-only, partial receipt, unallocated serial).

**G-16 — Existing reconcile job and invariant tests are weaker than the plan assumes and will contradict C-03.**
`ledger_reconcile_balances_job` (`app/core/jobs/handlers.py:173-216`) reconciles balance rows to **detail** totals but:
omits `qty_class` from grouping (so ON_HAND and IN_TRANSIT balances compare against the same detail total), only starts
from `inventory_balance` (no missing-balance detection), and doesn't check bin/lot/commitments (despite its description
"balance reconciliation (detail vs balance, negative/availability checks)"). `test_balance_equals_sum_lines.py:21-50`
does the same line-grain/omitted-lot/serial check; `test_commitment_le_onhand.py:52-62` aggregates all ACTIVE
commitments without key matching or comparing to `balance.qty_committed`; `test_count_variance_equals_delta.py` is pure
unit tests, not DB. The plan says "currently the invariants name enforcement, not a test ID" and proposes building a new
`inventory_reconcile.py`, yet these existing gates are what a "scheduled job executes" exit gate would run — and they
would give false confidence or false alarms. *Required:* include fixing/retiring these existing checks and invariant
tests in Phase 1/2; do not only add C-xx. Also `ledger.reconcile_balances` is seeded with cron 15 2 * * * and would run
with the qty_class bug once a dispatcher exists.

**G-17 — Phase 0 "freeze behind existing feature flags" is not implementable for the named paths.**
*Evidence:* `inventory_ledger` router has no feature-flag gate at all (grep for feature_flag/flag_key empty; the flag
`inventory.ledger.enabled` exists only in provisioning/tests, never enforced). Costing's only gate is
`_engine_enabled` appended to the whole router (`costing/router.py:191-207`): disabling `costing.engine.enabled` blocks
**all costing routes, including GET reads**, and does **not** stop the procurement bridge or seeded jobs, which call
`CostingService` directly (`procurement/service.py:4448-4455`, `handlers.py:582-627`). Counts' `inventory.counts.enabled`
gates the whole counts service (including all generation) — no per-action CYCLE switch. *Required:* either add explicit
kill switches/guards for `imports.post`, `costing.revaluation.post`, `costing.cogs_adjustment.post`, direct
`landed-costs/{id}/post`, and the cron/on-demand job handlers (`ledger.import.process`, `costing.cogs.true_up`,
`costing.landedcost.allocate`, `costing.standards.revalue` — all call the broken transitions, `handlers.py:582-630,
815-836`), or state that Phase 0 requires a code/config change and a named owner; do not claim existing flags suffice.
Also note disabling costing's flag would block the baseline reads; the measurement would need read access preserved.

**G-18 — Phase 2 exit gate is impossible before Phase 3; immutability triggers are ordered before repairs.**
Phase 2 exit gate (plan line 235) requires "all checks C-01..C-17 zero" while C-12 (imports), C-11/C-10 (cost docs), C-13
(counts), C-06 (commitments), etc. can only become zero after the Phase 3 write-path repairs. Conversely Phase 3's
"reset status to pre-post" for falsely POSTED docs, and R-03's `posted_transaction_id` repair, may need to UPDATE posted
documents after Phase 2 installs "immutability guards" (and `inventory_count` already has a posted-immutable trigger).
*Required:* split gates: Phase 2 = constraints applied on cleaned data + schema tests; Phase 3 = all C-xx zero; and
sequence repairs (status resets, link fixes, detail value) **before** enabling triggers that would block them, or design
the trigger with an audited maintenance exception. Also state Phase 2 cleaning explicitly before each constraint
(orphan→FK, duplicate→unique, illegal status→CHECK), including rows currently violating.

**G-19 — RACI/acceptance do not close the execution gaps.**
RACI has no accountable owner for: data migration/backfill execution and rollback; release/change approval and
maintenance window; finance sign-off on valuation corrections (revaluations, COGS, landed, re-posting); security/RLS for
new tables; and no named owner for D-01..D-14 decisions (only "the decision meeting"). "No production data mutations
without a named owner" is stated as a principle but no role is named for data repair. Acceptance #7 ("D-01..D-14 decided
or deferred; no unresolved decision blocks a shipped change") is internally inconsistent with Phase 3 items that depend
on D-02/D-03/D-04/D-07/D-12; add a decision→work-item→phase dependency matrix. Acceptance #2 requires all-tenant audit
while §3.1 allows a sample; clarify the final gate vs baseline. Acceptance #5 ("posted documents immutable") needs the
reversal exception spelled out (currently `reverse_document` updates posted docs to REVERSED, `documents.py:484-500`).
*Required:* fill these roles, name decision owners/dates, add the dependency matrix.

**G-20 — More unowned projections / broken writers than M-08 lists.**
Verified in addition to G-08/G-09/G-10:
- `inventory_in_transit.value_base` always 0; `expected_receipt_date` never written; `inventory_in_transit.status`
  update only; (`documents.py:884-886,990`; `tables.py:424-445`).
- `inventory_balance_lot.expiry_date` never written; `lot_positions` returns null
  (`traceability_numbered/repository.py:237`; `service.py:570-584`).
- `serial_number.current_bin_id`, history `from_bin_id`/`to_bin_id` never written (`0013` trigger; no other writers).
- `transfer_order_line.qty_closed` never written; `transfer_order.in_transit_ownership` never used.
- `inventory_transaction_detail.value_base` not populated for costed receipts (G-03).
- `inventory_commitment.qty_backordered` / `inventory_balance.qty_backordered` never written (G-10).
- `inventory_balance.qty_on_order`'s only writer has no callers (G-10).
- `inventory_balance_lot.qty_committed` never written (M-08a).
- `inventory_count_snapshot.snapshot_ledger_sequence` populated from balance.last_ledger_sequence; may be null for
  commitment-created rows; not checked.
- `inventory_commitment_allocation` no writer (G-09).
- `transfer_order.posted_transaction_id` never written (M-14a).
Add each to "one writer per projection" (choose derive/retire/write) with owner; otherwise C-03..C-10 "zero" can pass
while reads return placeholders.

**G-21 — Existing `inventory_balance`/bin/lot DDL and metadata mismatches extend beyond I-05; one DDL source needs an installed-schema oracle.**
I-05 correctly names the balance drift, but the same class exists elsewhere: `0010`'s `qty_available` generated vs metadata
plain column; `inventory_balance` has no item/location/status FKs; `inventory_balance_bin`/`_lot` missing item/location
FKs; 39 migration-only FKs absent from metadata; 0011/0012/0014/0027/0008 compile live metadata. A "no schema drift"
test that only compares metadata→DDL will pass while a production DB built at an earlier revision differs. *Required:*
baseline installed-catalog snapshot; drift test = installed DB vs expected explicit schema, not only metadata compile;
inventory of all metadata↔migration deltas (not just balance). (This overlaps G-05; kept separate for the "one DDL
source" exit gate.)

### MINOR

**G-22 — Line-reference / count precision in the plan.**
- I-01 "line status/uom" FKs already exist (0008:136-139) — wrong; likely meant another table.
- I-07 "max()+1 race" is not demonstrated; the advisory lock is transaction-scoped and serialises per tenant
  (`service.py:269,298-301`). Keep UUIDv7/BIGINT as a capacity/scale choice, not a race fix.
- M-05 "8/9", "6/9" counts wrong (B-07).
- R-04 cites bare `service.py:517-584`; there are 15 `service.py` files; use `inventory_ledger/service.py`.
- R-01's `documents.py:1560-1621` is unique and correct; convention should include modules for all.
- "26 distinct source_doc_type" not reproduced exactly (B-03); include the extraction command/result if it matters.
- C-11/C-15 mention "weird ownership/qty_class" but only the line has a CHECK; list the allowed sets and tables.

**G-23 — M-04's inventory of logical edges is incomplete.**
Add: `cost_ledger_entry.inventory_transaction_id`/`inventory_transaction_line_id`, `cost_layer.source_inventory_transaction_line_id`,
`cost_layer_consumption.consuming_transaction_line_id`/`cost_ledger_entry_id`, `cost_variance` txn fields,
`cost_revaluation_line.inventory_transaction_id`, `landed_cost_allocation.cost_ledger_entry_id`,
`serial_number.last_transaction_id`, `inventory_commitment_allocation` lot/serial (now FK'd), boundary
`posted_transaction_id` (15 tables), `serial_ids[]`, non-FK `lot_id` (8 tables). The plan's "source-doc registry +
DocumentLink" should state which edges are FKs vs links, and adopt existing `platform.document_link` (M-04c).

**G-24 — Missing item: T-31 / import strategy is unstated.**
The plan never says "T-31 is absent" and does not record a decision that imports will be batch-of-commands rather than a
new T-31. Add to open decisions/§2.1: "No T-31; imports are orchestration over T-07/T-20 (decide)"; reference the design
T-31 mismatch and acceptance criterion.

**G-25 — Job coverage is not enumerated; some cron jobs are commands that always skip.**
The plan says "register missing job names from design vs seeded 57" but does not list them. Concrete gaps vs
`feature-sets/FS-04.md:119` and `FS-05.md:115`: `ledger.reconcile_commitments`, `ledger.reconcile_in_transit`,
`ledger.reconcile_open_quantities`, `ledger.negative_inventory.scan`, `ledger.replay.outbox`; `costing.recalculate`,
`costing.cogs_adjust`, `costing.reconcile_costs`, `costing.rollup`, `costing.layers.expire` (design names differ from
the seeded `costing.*` names), `costing.checkpoint.build`, `costing.underwater.true_up`. Also `counts.snapshot.refresh`
is seeded with cron `*/5 * * * *` (`0014_counts.py:50`) but registered as a **COMMAND** job requiring `count_id`
(`handlers.py:1028-1035`); when cron fires without payload it returns `_skip` (`handlers.py:265-268`). Same for
`procurement.match.run` / `procurement.po.close_overdue` (`0017:25-26`; handlers :292-315). Add: classify each seeded
cron job as sweep/command/no-op and either make command jobs sweep-safe or do not rely on cron evidence; list missing
names. (The plan's "seeded 57" is correct; its "missing job names" is not actionable without the list.)

**G-26 — Existing invariant tests are not acknowledged.**
The plan says invariants have enforcement notes but not test IDs, and proposes `inventory_reconcile.py`. There are
already invariant tests (`test_balance_equals_sum_lines.py`, `test_commitment_le_onhand.py`,
`test_count_variance_equals_delta.py`, `test_serial_projection_matches_history.py`, `test_append_only_privileges.py`,
`test_reconcile_exact.py`, ...). Audit them for the same grain gaps (G-16), map each INV to a test/gate or explicitly
retire; otherwise Phase 0 "all invariants have a test/gate reference" may be claimed by citing weak tests.

**G-27 — In-transit/transfer dead fields and states beyond M-16.**
`qty_closed`, `in_transit_ownership`, `inventory_in_transit.value_base`, `expected_receipt_date`, `receipt_status`
`RECEIVED`/`CLOSED` semantics, `transfer_order` close-from-any-state, commitments not released on close/cancel. Add to
M-14/M-16/Phase 3 transfers.

**G-28 — `recalculate_snapshot` and snapshot revision provenance are unowned.**
`recalculated_from_id = latest_by_position[next(iter(latest_by_position))]["id"]` (`counts/service.py:662`) is an
arbitrary first position's snapshot, not a revision header; the revision label is a count of distinct snapshot_at
(`:688`); no revision column; uniqueness includes `snapshot_at`. C-13's "count snapshot revisions" cannot be tested until
the model is fixed (add revision key or use the count_round/recalculation event id). Include in M-07/C-13.

**G-29 — Acceptance/gating wording.**
- "after-repair audit.after.json shows all §4 checks zero" cannot hold with C-02/C-03/C-08/C-09/C-13/C-18 as written;
  fix checks first.
- "all checks C-01..C-17 zero" in Phase 2 (before Phase 3) — see G-18.
- "audit.before.json covers every tenant/core table" vs Phase 0 sample wording — define baseline scope.
- "posted documents immutable (DB + tests)" vs `reverse_document` status update — define allowed posted→reversed
  transition and test it.
- "no `POSTED` document without a real transaction" must exempt zero-variance counts (C-13) and define "POSTED" for
  transfer orders (never POSTED) and costing docs (bridge only).
- "0 duplicate path shapes" etc. Phase 1 items are from API review; not re-verified here beyond counts.

**G-30 — M-05 backfill/immutability ordering.**
Document numbers should be backfilled (and generated at create) before adding "posted immutable" triggers, because
updating a posted document's document_number would be blocked after the trigger; also for costing docs, the
`UNIQUE NULLS NOT DISTINCT` drop must precede any number/unique work. Add explicit "backfill before freeze" order for
each table.

---

## 3. Recommended corrections to the reconciliation suite before it becomes a gate

I would change the plan's §4 as follows (beyond G-02/G-03/G-04):

1. **C-02** — split into **C-02a qty** (physical lines, `qty_base<>0`, detail sums) and **C-02b value** (only after
   deciding/implementing detail value allocation). Until then C-02b should be a *reported* metric, not a gate.
   Value-only lines are excluded from qty sum.
2. **C-03** — use detail truth + line `qty_class` (see SQL above); no value-only rows; fallback only for physical lines
   with no details; run per tenant and full.
3. **C-04** — replace with: (a) bin truth vs `inventory_balance_bin` at detail grain for `bin_id IS NOT NULL`; (b) for
   each non-bin key, `SUM(bin) <= balance.qty_on_hand`; (c) unbinned remainder = sum of ON_HAND details with
   `bin_id IS NULL`; only require equality for items where bin-required is enforced (currently nowhere) or after
   enforcing it.
4. **C-05** — qty_on_hand only, aggregate balance over `qty_class` **and** `serial_id`; exclude qty_committed until a
   lot-commitment derivation exists. Add `inventory_balance_lot.expiry_date` as an unowned-column item.
5. **C-06** — state the formula: `balance.qty_committed(k) = Σ (qty_committed − released_qty)` over non-RELEASED
   commitments at `k`, ON_HAND, lot/serial NULL; add bounds `released_qty ≤ qty_committed`,
   `qty_fulfilled + released_qty + qty_backordered ≤ qty_committed`, `qty_committed ≤ qty_on_hand` (policy), and fix
   release arithmetic. Do not require "Σ ACTIVE" in the current code.
6. **C-07** — N/A until allocations are written; then per-commitment active allocation sum and per-serial uniqueness
   (DB index already).
7. **C-08** — per-serial aggregate qty ≤1; projection state/location/status/ownership = latest **positioning** history
   event; scope to serials referenced by ledger history or state≠UNKNOWN; bin excluded until written; add state
   `IN_TRANSIT` handling or remove from enum.
8. **C-09** — split into: (a) TO line `qty_fulfilled`/`qty_received` vs T-10/T-11 **IN_TRANSIT/ON_HAND leg** sums;
   (b) `inventory_in_transit.qty_in_transit` vs TO line; (c) IN_TRANSIT balances at destination aggregated per
   `(item, to_location, status, ownership, lot)` vs in-transit; status `RECEIVED` rule comes after M-16; handle
   missing rows and closed-with-transit.
9. **C-10** — decide item_cost vs in-transit and group-average first; define scope; no gate until D-07.
10. **C-11** — per-family uniqueness/existence/source mapping; exclude zero-variance count; handle landed bridge source
    docs; cost docs need G-01; TO excluded unless posted txn gets a defined role.
11. **C-12** — define batch invariant, success_count, retry semantics; only apply to import types that create
    transactions (or define links for all); add `inventory_transaction.import_batch_id`.
12. **C-13** — add T-20 delta vs approved variance; snapshot→latest revision + line snapshot equality; allow zero
    variance POSTED NULL txn; `qty_class` + snapshot `uom`; non-empty UoM; revision semantics (G-28); approval-time
    policy check after it exists.
13. **C-14** — orphan list = only missing FKs; include existing ones as "must remain"; include bin/lot, detail→header,
    in-transit item/locations; run against installed catalogs.
14. **C-15** — run after doc-number backfill; state allowed sets and sources.
15. **C-16** — min+max per each of the three partitioned tables; month coverage; serial window start recorded; no
    default partitions.
16. **C-17** — explicit per-table allowed states from one enum; define "reachable" vs "declared"; fix `transfer_order`
    states before using; import-state cross-ref C-12.
17. **C-18** — only after TO state machine/G-14: use `qty_fulfilled`/`qty_received`/T-10/T-11 facts; multiple receipt
    links; do not treat CLOSED-without-T-10 as missing; define `RECEIVED` state.

Also: run every check on a **seeded fixture** that includes (1) a lot+serial receipt with detail-level dims, (2) a
value-only vendor bill, (3) a zero-variance count POSTED, (4) a partially fulfilled commitment, (5) a TO with two
partial receipts, (6) a zero-qty on-hand position, (7) a value-only line with placeholder detail, and (8) a
group-average item — before declaring "zero". The current plan has no such test fixtures and its "0 mismatches" would
be meaningless without them.

---

## 4. Missing plan items (beyond the claims above)

### 4.1 Data/model / broken writers to add

| # | Missing item | Evidence |
|---|---|---|
| X-01 | **Counts need `qty_class`** on line/snapshot/position key and T-20; exclude IN_TRANSIT from count positions | `counts/repository.py:292`; `counts/engine.py:443-465`; no qty_class in counts |
| X-02 | **Group-average costing broken** (adapter never passes group; no `group_average_balance` writer; `group_fallback_method` unused) | `inventory_ledger/costing.py:63-74`; `costing/engine.py:165-167,1729-1735` |
| X-03 | **Allocation writer/release/reallocate missing**; serial COMMITTED state never reached in production; reallocate is a no-op | `documents.py:95-170,257-277`; no INSERT into `inventory_commitment_allocation` |
| X-04 | **In-transit fields dead**: value_base always 0, expected_receipt_date never written, `in_transit_ownership` unused, `qty_closed` never written; in-transit status/receipt_status never RECEIVED; close leaves qty | `documents.py:884-886,990,1016-1025`, `tables.py:424-445` |
| X-05 | **Serial bin tracking absent**: `current_bin_id`, history `from_bin_id`/`to_bin_id` never written; `IN_TRANSIT` state unused | `0013:203-232`; no writers in `app` |
| X-06 | **`inventory_balance_lot.expiry_date` never written**, though `lot_positions` returns it | `service.py:570-584`; `traceability_numbered/repository.py:237` |
| X-07 | **`inventory_transaction_detail.value_base` not allocated from costed line** | `service.py:398-416,476-490`; `procurement/service.py:2431-2440` |
| X-08 | **Commitment `qty_backordered` / `qty_on_order` unowned**; `apply_on_order_delta` has no callers | `facade.py:170-186`; grep shows no callers |
| X-09 | **Import row/draft linkage + `import_batch_id` on transaction + `adjustment_source='IMPORT'`**; per-row idempotency actually persisted | `documents.py:314-363,1560-1626`; `inventory_transaction.import_batch_id` `tables.py:103` |
| X-10 | **TO stage link design**: multiple T-11 receipts, multiple fulfilment calls, link table + role; `transfer_order.posted_transaction_id` meaning; commitment release on close/cancel | `documents.py:810-1025` |
| X-11 | **Existing `ledger.reconcile_balances` SQL fix** (qty_class, full join, missing balances, bin/lot/commitment scope) and invariant tests audit | `handlers.py:173-216`; `test_balance_equals_sum_lines.py:21-50`; `test_commitment_le_onhand.py:52-62` |
| X-12 | **Count snapshot revision identity**: no revision column, arbitrary `recalculated_from_id`, snapshot unique includes `snapshot_at` | `counts/service.py:662,688`; `counts/tables.py:271-275` |
| X-13 | **Cost-journal logical edge inventory** (not just one wrong-direction FK) and existing `platform.document_link` adoption | `costing/tables.py`; `platform.py:283-291`; `0001:566` |
| X-14 | **`T-31` / import strategy decision** explicitly recorded; other import types' semantics | `inventory_ledger/tables.py:35`; design gap `INVENTORY-DATA-MODEL.md:202-204` |
| X-15 | **`transfer_order` state machine fixes** before C-18; `fulfilment_status` never `PARTIALLY_FULFILLED`, `receipt_status` never `RECEIVED`, `close` unguarded | `documents.py:906-908,1006,1016-1025` |
| X-16 | **`inventory_count_snapshot` append-only exception** for UoM expansion (G-07) | `0014:113-116` |
| X-17 | **`inventory_transaction_detail` dedupe policy** given immutability (G-07) | `0008:68-83,126` |
| X-18 | **Versioning/backfill hazards**: mutable-metadata migrations (G-05); BIGINT table rewrite; new columns' defaults on partitioned/append-only tables; backfill ordering before immutability triggers; RLS/grants for any new link table | `0008/0011/0012/0013/0014`; `0031:32-40` |

### 4.2 Process / plan items to add

- **Installed-schema baseline**: snapshot `pg_constraint`, `pg_indexes`, `pg_trigger`, partition bounds, and Alembic
  version from the target DB — not just metadata and row counts. Without it, "what is installed" is unknowable because
  of G-05; this also decides whether the G-01 costing/consignment constraints exist in the target.
- **Decision→phase matrix** for D-01..D-14 (owner, deadline, work item blocked). Several Phase 3 items depend on
  D-02/D-03/D-04/D-07/D-12; "do not let undecided decisions block non-destructive fixes" needs an explicit list of which
  fixes are non-destructive.
- **Rollback/backout plan per migration**, including: restoring dropped `NULLS NOT DISTINCT` constraints is impossible
  if multiple unposted docs now exist (0031 downgrade comments say exactly this); data-migration reversibility for UoM
  backfill/dedup; lock/time estimates for BIGINT type change.
- **Feature-flag / kill-switch plan** for Phase 0 freeze (G-17), including the four costing/import write paths and the
  worker job handlers that call them.
- **Test fixture matrix** for every reconciliation check (legitimate edge cases listed at end of §3).
- **RACI additions**: migration/backfill accountable (DBA/data engineer), release/change manager + rollback owner,
  finance sign-off for valuation, security/RLS for new tables, named decision owners; a per-issue owner column in
  §2.1–2.3 or at least a ticket mapping.
- **Scheduler**: enumerate seeded vs design job names and classify sweep/command/no-op (G-25); include `counts.snapshot.refresh`
  and `procurement.*` cron commands; state what "scheduled job executes" evidence means given payload-requiring jobs.
- **Existing invariant tests**: map INV → test/gate; fix weak tests (G-16/G-26).
- **Data-repair authority**: who may disable append-only triggers or issue DBA backfills; audit record format; before/
  after constraints snapshot. "Break-glass exceptions" is mentioned but no owner/process is defined for data.

---

## 5. What the plan gets right (do not lose)

- The **order** — measure → freeze unsafe paths → additive constraints on cleaned data → fix write paths/backfill →
  selective reorg — is the right direction; wholesale merge is correctly deferred.
- Refusing to guess `posted_transaction_id`/backfills from source docs, and refusing to auto-generate missing import
  transactions, is correct given the current evidence ambiguity (indeed G-06 shows how ambiguous it is).
- Most descriptive gaps are real and accurately located: imports false POSTED (R-01), costing document posts only flip
  status (R-02), missing balance/commitment/worksheet/count FKs (I-01a), count tautology (M-07), missing
  posted-transaction uniqueness on 5 ledger docs (I-02a), scheduler no-op/missing maintenance (M-12/R-07), missing
  UoM/ownership on reads/worksheet (M-01/M-15), in-transit status never RECEIVED (M-16), transfer-order stage link gap
  (M-14a), and NetSuite delta (M-13).
- "Do not start with drops/renames/backfill by guess" and the explicit list of good spines (tenant keys, append-only
  ledger, derived balances, cost journal, ownership dimension) are appropriate.
- Not claiming DB evidence is honest: the plan labels itself static/draft; this audit shares that limitation.

---

## 6. Final verdict

**Is the plan complete?** No. It covers the main observed defects but omits at least: group-average posting broken,
allocation writer missing and C-07 vacuous, counts `qty_class`/IN_TRANSIT, in-transit value/date fields, serial bin
tracking, detail value allocation, `qty_closed`/`in_transit_ownership`, import↔draft linkage, snapshot revision identity,
and a correct installed-schema/migration-drift strategy. Its own check suite would either fail on clean data (C-02,
C-03, C-04, C-06, C-08, C-09, C-18 as written) or give false assurance (C-07, C-10, C-15/C-17, and the existing
`ledger.reconcile_balances`).

**Is it safe to execute?** **Not yet as written.** `BLOCKER` G-01..G-07 must be resolved before Phase 0/1 is approved:
G-01 (over-unique costing/consignment posted links) can block normal document creation and is misdiagnosed; G-02/G-03
make the "zero mismatch" acceptance gate wrong; G-04 would reject all value-only postings; G-05 means additive
migrations can break fresh upgrades and the plan has no installed-schema baseline; G-06 makes import repair unreliable;
G-07 makes the proposed backfills conflict with the append-only controls the plan itself says to preserve. Add MAJOR
G-08..G-21 and the missing items in §4, then re-review the revised checks against a seeded fixture.

**Conditional path to approval:** (1) correct the seven blockers; (2) replace §4 with the corrected rules and edge-case
fixtures; (3) enumerate/install-baseline the schema and decisions; (4) add the missing writers/fields and owners; (5)
re-run the check suite on the target copy and publish `audit.before.json` including installed catalogs and per-tenant
counts. With those, the integrity-first direction is sound and worth executing.

**What is not claimed here:** no live DB data was inspected, so whether any tenant actually has false-POSTED imports,
duplicate details, the 3 costing constraints, the 39 FKs, etc. remains to be measured. The blockers above are concluded
from code/DDL at `8058075`; G-01's presence in an *existing* DB specifically depends on when 0011/0012/0027 were first
applied (fresh DBs definitely have it), which only the installed-schema baseline can settle.

---

## Appendix — verification trail

Commands/queries used (all read-only; no DB connection succeeded — the `inv-s0-gate` containers' `postgres` host is not
resolvable from their network and the task forbids writes, so no SQL was executed against data):

- `git log -1`: `8058075`; migration revision walk: 32 revisions, single head `0032_currency_global_writes`.
- Metadata walk over `item_master`, `traceability`, `traceability_numbered`, `inventory_ledger`, `costing`, `counts`,
  `consigned` `tables.py`: 86 tables, 1,387 columns; Pk/unique/index/FK/CHECK presence; `posted_transaction_id` and
  `document_number` inventories; compiled `CreateTable` DDL for `cogs_adjustment`/`landed_cost`/`cost_revaluation` to
  confirm `UNIQUE NULLS NOT DISTINCT`.
- Source reads: `inventory_ledger/service.py` (validate/post/_balance_delta/_apply_balance_deltas/_next_sequence),
  `inventory_ledger/documents.py` (commit/release/import/TO/worksheet/adjustment), `inventory_ledger/costing.py`,
  `costing/service.py`, `costing/engine.py`, `costing/tables.py`, `costing/repository.py`, `procurement/service.py`
  (receipt, landed bridge), `counts/{service,engine,repository,tables}.py`, `api/schemas/{inventory,counts}.py`,
  `contracts/counts/schemas.py`, `api/routers/counts/router.py`, `core/jobs/{handlers,registry,seeded}.py`,
  `core/jobs` coverage summary, `platform.py` DocumentLink, reporting views/catalogue, `0013` trigger functions.
- `validate_model.py` run (read-only): all checks PASS including 86 tables, 26 invariants, 70 relationships, 983 paths.
- Job coverage computed in-process: seeded 57 / registered 57 / 46 handlers / 11 no-op; cron-command and cron-noop
  classification from migration seeds + handler specs (47 of 57 seeds parsed; at least the named three cron commands
  verified directly).

---

## Post-fix recheck — Revision 2 of GAP-REMEDIATION-PLAN (2026-12-23)

**Scope:** fast re-check of only the seven BLOCKERs, the major findings, the corrected C-02..C-18 rules and the
Phase 2/3 gates in `GAP-REMEDIATION-PLAN.md` Revision 2 (373 lines). Same static baseline `8058075`; no DB queried;
no other files changed.

**Result: all 7 BLOCKERs are resolved; G-08..G-21 are addressed; corrected checks and split gates are sound.** One
MAJOR documentation contradiction remains, plus three MINOR corrections. No BLOCKER remains.

| Item | Revision 2 status | Recheck note |
|---|---|---|
| G-01 costing/consignment over-unique | **RESOLVED** | I-02 now names all 4 tables (`cogs_adjustment`, `landed_cost`, `cost_revaluation`, `consignment_ownership_transfer`), orders drop→partial unique `WHERE posted_transaction_id IS NOT NULL`, and requires installed-catalog verification. Also verified the new counts: 26 carrying tables, 11 with some unique, 15 without (5 ledger + 6 procurement + 3 manufacturing + 1 costing line) — matches metadata. |
| G-02 C-03 grain/SQL | **RESOLVED** | C-03 and §2.1 now use detail truth joined to line for `qty_class`, `WHERE l.qty_base <> 0`, FULL JOIN with missing only when truth<>0. This is the corrected query from my report. |
| G-03 C-02 value | **RESOLVED** | Split into C-02a qty gate and C-02b report-only; value-only placeholder/no-detail recognised. |
| G-04 line non-zero CHECK | **RESOLVED** | §2.2 uses `qty_base <> 0 OR movement_type IN ('COST_ONLY','VARIANCE','REVALUATION','COGS_ADJUST','LANDED_COST','DROP_SHIP')`, which equals the six normalised value-only movement classes (`service.py:40-48`). T-04/05/06/19/24–28 covered. |
| G-05 live-metadata migrations | **RESOLVED (with minor correction)** | Installed catalog snapshot, guarded idempotent migrations, fresh+dirty upgrade, expected-installed FK set and 43/261/51 now explicit. **Minor:** "6 old migrations compile live metadata" undercounts — 20 revision files (0004–0028) import module tables and compile `CreateTable`; apply the guard rule to all metadata-compiled tables, not only six. The 43 count is accepted from `verification/02-schema-model.md` (it supersedes my earlier 39). |
| G-06 import repair/retry | **RESOLVED** | R-01 is now heuristic/review, not auto-match; R-08 rewritten; M-21 adds row→adjustment/`import_batch_id` and `adjustment_source=IMPORT`; per-row idempotency persisted. |
| G-07 append-only backfill | **RESOLVED (with residual contradiction below)** | §3 forbids UPDATE/DELETE on detail/snapshot/serial history; snapshot fields nullable/target or audited DBA exception; detail dedupe dropped. C-02b stays report-only. |
| G-08..G-21 majors | **RESOLVED** | M-20/M-10/M-17/M-18/M-19 added; C-04..C-10 rewritten; M-14 link table + M-16/RECEIVED + C-18 corrected; existing weak jobs/tests moved to M-19/Phase 3; Phase 0 kill switches explicit; RACI/matrix/D-15 added (JSON now 15 open decisions, 16 state machines); M-08 expanded. |
| C-02a/b, C-03, C-04, C-05, C-06, C-07, C-08, C-09, C-10, C-11, C-12, C-13, C-14, C-16, C-17, C-18 | **RESOLVED** | Re-read each against source: detail-grain qty-only C-02a; C-04 bin truth+unbinned remainder; C-05 qty_on_hand only aggregated over qty_class+serial_id, no qty_committed gate; C-06 as-built formula + bounds + release repair; C-07 N/A until writer; C-08 per-serial aggregate + positioning events + bin excluded; C-09 T-10/T-11 IN_TRANSIT legs + destination balance grouping + repeated T-11; C-10 decision-dependent; C-11 family mapping; C-12 batch/retry rules; C-13 non-tautological checks; C-14 missing-only FK list; C-16 three parents + min/max; C-17 explicit sets; C-18 no CLOSED⇒T-10, no RECEIVED requirement, multiple T-11. |
| Phase 2 gate | **RESOLVED** | Structural gate only: C-01/C-02a/C-14/C-16 on fixtures, schema/FK snapshot, fresh+dirty upgrade; explicitly no C-03..C-13/C-18 zero before Phase 3. |
| Phase 3 gate | **RESOLVED** | All §2 checks zero on seeded fixtures + full copy (with explained exceptions); no POSTED without real txn; jobs/tests fixed/retired. |

**Remaining MAJOR (documentation/decision — does not invalidate a gate):**

- **Detail value backfill contradiction.** §3 first bullet says *never UPDATE/DELETE `inventory_transaction_detail`*, yet
  the fourth bullet includes "detail values" in the list to backfill; C-02b says detail value is report-only until
  "allocated/backfilled"; Phase 3 says "detail value allocation C-02b". For existing rows, `detail.value_base` **cannot**
  be backfilled under the no-UPDATE rule (costing left it 0; `service.py:398-416,476-490`). *Fix:* state explicitly that
  historical `detail.value_base` stays a recorded exception (or needs the same audited DBA maintenance exception as
  snapshots), new rows get value allocated at post time, and remove "detail values" from the plain backfill bullet /
  keep C-02b permanently report-only until that decision. Not a blocker because C-02b is excluded from gates.

**Remaining MINOR corrections:**

1. "6 old migrations compile live metadata" → 20 revision files compile module metadata (`0004–0028`); expand the
   guarded-migration sweep accordingly (the required controls already cover it).
2. M-04 evidence says "`platform.document_link` exists unused" — it exists and is already written by
   counts/procurement/quality/pricing/item_master (`counts/repository.py:422-434`, `procurement/service.py:4428`, etc.).
   Say "exists but is not used for ledger document links / has no FK or role" instead of "unused".
3. C-08 "projection state ... equals latest positioning history event" — state is *derived from* the event (e.g.
   RECEIVED→AVAILABLE), not equal to the event text; phrase as "expected state derived from the latest positioning event".
   Also Phase 2 step 4 ("immutability triggers after repair") reads slightly ahead of the Phase 2 exit ("do not enable
   before Phase 3 status corrections"); keep the exit rule as authoritative or move trigger enablement wholly to Phase 3.

**Post-fix verdict:** No BLOCKER remains. The plan is now complete enough to execute **after** the one MAJOR
detail-value wording/exception is fixed and the three minor corrections are made; Phase 2/3 gates are correctly split
and the reconciliation suite now matches the as-built grain. I would approve the Revision 2 direction with those
editorial fixes, and re-verify only the clarified detail-value exception (no need to redo the full audit).
