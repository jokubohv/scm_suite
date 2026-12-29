# 10 — Independent review of Phase 2 slice 3 and the Phase 2 exit gate (0035 / 0036)

**Reviewer:** `phase2-reviewer` (task-20; independent of the coder)
**Date:** 2026-12-23 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted working tree (Phase 0/1 +
Phase 2 slices 1–3)
**Scope:** independent, adversarial review of `0035_fields_fks_identity`, `0036_default_partitions`, the metadata edits
(ledger/counts/costing), helper tools (`phase2_oracle.py`, `ensure_partitions.py`, `inventory_baseline.py`), the
frozen oracle, the new/edited tests, manifests/head docs, and the `PHASE2-EXIT.md` / `PHASE2-STATUS.md` assessment,
against `GAP-REMEDIATION-PLAN.md` Phase 2 and review 06/07.
**Write scope:** I wrote only this file. I did not fix anything; no commit, no production DB/credentials.
**Data premise:** the user waived real-copy duplicate measurement/rehearsal (SCM data disposable; fresh rebuild
acceptable); I reviewed the fresh-rebuild structural path plus fresh → downgrade → dirty-upgrade paths.

---

## 0. Verdict

**CHANGES REQUIRED** — **0 BLOCKER, 1 MAJOR, 2 MINOR**.

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | — |
| MAJOR | **1** | `0035` upgrade preflight checks negative `snapshot_qty` on the **wrong table** (`inventory_count_snapshot`), while the new `snapshot_qty >= 0` check is on `inventory_count_line`; the committed test seeds the wrong table and therefore gives false confidence |
| MINOR | **2** | (1) the `PHASE2-EXIT.md` "installed expected schema/FKs match = Met" row / residual #7 understate the remaining 0010 balance metadata↔DDL drift (missing/extra checks, generated column, names, column order); (2) check-count wording and stale-doc/residual lists are incomplete |

Everything else in the slice is correct, well tested and independently reproducible: the new fields, 11 new CHECKs +
the replaced count-line check, 33 validated tenant-scoped FKs, allocation/commitment identity cleanup, costing
document-number partial uniques, 3 DEFAULT partitions, maintenance functions/CLI, the installed-catalog oracle, and the
C-01/C-02a/C-14/C-16 fixture gates all check out. The fresh-upgrade catalog counts match the coder's claims exactly
(287 tables, 859 local FKs / 294 core, 827 unique/PK, 551 checks, 1257 indexes, 48 costing months, 3 defaults,
57 core partitions). The MAJOR is a **preflight-guard/test defect**, not a schema/data-loss defect: the migration still
aborts atomically (rollback, version stays 0034, no partial DDL), and it cannot occur on the approved fresh-rebuild
path. It must still be fixed before the "preflights run before any DDL" contract and the exit claim are accurate.

**Phase 2 exit:** the structural gate is **substantially met for the approved fresh-rebuild path**, but I would not
mark Phase 2 fully closed until (a) MAJOR-1 is fixed and (b) the lead explicitly accepts the remaining I-05 0010
balance metadata drift as a deferred exception (the exit table currently says "Met" without that qualification).
The immutability deferral is **acceptable per plan** (`GAP-REMEDIATION-PLAN.md:266-267` says do not enable
posted-immutability before Phase 3 status/link corrections). Details in §6.

---

## 1. Findings

### MAJOR-1 — `0035` negative-`snapshot_qty` preflight targets the wrong relation; the test seeds the wrong relation too

**Evidence.**
- The new CHECK is on `counts.inventory_count_line`:
  `0035_fields_fks_identity.py:335-336` (`COUNTS_LINE_SQL = "counts.inventory_count_line"`, old tautology name
  `ck_inventory_count_line_ck_inventory_count_line_snapshot`), applied at `:513-514`
  (`_add_check(COUNTS_LINE_SQL, COUNTS_LINE_CHECK, "snapshot_qty >= 0")`); metadata
  `app/modules/counts/tables.py:232`; plan `GAP-REMEDIATION-PLAN.md:57` ("`ck_inventory_count_line_snapshot` is
  `snapshot_qty = snapshot_qty`; … fix tautology").
- The preflight instead counts negative rows in the **snapshot** table:
  `0035_fields_fks_identity.py:424-428`
  (`SELECT count(*) FROM counts.inventory_count_snapshot WHERE snapshot_qty < 0`). No new CHECK is added to
  `counts.inventory_count_snapshot.snapshot_qty`; a pre-0035 row there with negative `snapshot_qty` is allowed by the
  schema, while a negative `counts.inventory_count_line.snapshot_qty` (the actual constraint target) is not checked.
- The committed dirty test seeds the wrong table:
  `app/tests/migrations/test_0035_fields_fks_identity.py:1181-1190` inserts `-1` into
  `counts.inventory_count_snapshot`, then `:1207` asserts `"negative snapshot_qty" in output`; it never inserts a
  negative `counts.inventory_count_line.snapshot_qty`. The test therefore passes without exercising the constraint it
  claims to protect.
- **Independent reproduction** (`inv_p2rev3_snappedge`): fresh DB → `alembic downgrade 0034_posted_link_headers` →
  insert a normal count + a `counts.inventory_count_line` with `snapshot_qty = -1` (snapshot table empty) →
  `alembic upgrade head`. Result: exit 1, **no** `Phase 2 structural preflight failed` message; instead a raw
  `CheckViolationError: check constraint "ck_inventory_count_line_ck_inventory_count_line_snapshot" … is violated by
  some row` from the `ALTER TABLE … ADD CONSTRAINT` DDL. Version stayed `0034_posted_link_headers` (per-migration
  transaction rolled back; no lasting DDL), but the promise "preflights fail before DDL with a clear message" did not
  hold for this condition.
- Conversely, a DB with negative rows only in `counts.inventory_count_snapshot` would be blocked by the preflight even
  though no new constraint would reject it (over-broad preflight).

**Why it matters.** Phase 2 step 2 is "data cleaning before each constraint" and the handoff/exit claim preflights
before any DDL (`SLICE-3.md:122-127`, `:189-196`). For the count-line check the guard is ineffective and the test is
misleading; if real legacy data has negative count-line snapshots (e.g. an `ALLOW` negative-on-hand tenant), the
operator gets an opaque DB error instead of the actionable preflight. The migration still fails safely (atomic
rollback; no data deleted), and a fresh rebuild never contains such rows.

**Fix (small, mandatory before accepting the preflight/exit claim).**
1. Change the negative preflight query to `counts.inventory_count_line` (and name it in the message); optionally keep a
   separate advisory check on `inventory_count_snapshot.snapshot_qty` only if intended, with its own wording.
2. Update the dirty test to seed the negative value in `counts.inventory_count_line.snapshot_qty`, assert the
   `inventory_count_line` message, and keep a positive test that the `snapshot_qty >= 0` check rejects `-1` on the
   line table.
3. Re-run the independent dirty scenario above and the migration suite.

### MINOR-1 — Exit table says "installed expected schema/FKs match — Met" while the known 0010/0009 metadata↔DDL drift includes more than "check names"

**Evidence (independent metadata↔installed audit on the fresh head, 287 tables).**
- **FKs:** metadata 815 (semantics) ⊆ installed 859 local FKs; installed − metadata = exactly the expected 44
  (43 model migration-only + `manufacturing.assembly_item.fk_routing_default_routing_id`); 33 new FKs exact and
  tenant-scoped; 0 type mismatches; no `posted_transaction_id` FK. This part is genuinely met.
- **But the metadata/installed comparison is not exact by name/schema**, and the residual is under-described:
  * `inventory_balance.qty_available`: DDL `0010_ledger_balances.py:39` is `GENERATED ALWAYS AS (GREATEST(qty_on_hand -
    qty_committed, 0)) STORED`; metadata declares a plain `NUMERIC` default `0`. This is a **column-definition**
    drift, not a check-name difference (`PHASE2-EXIT.md:68-71` only names check names).
  * `inventory_balance`: metadata `ck_balance_on_hand` (`qty_on_hand >= 0`) is **missing from DDL**
    (`0010_ledger_balances.py:43-44` installs only `ck_balance_committed`, `ck_balance_serial`); installed has
    `ck_balance_lot_committed` (`0010:96`) missing from metadata; installed `ck_commitment_released_qty`
    (`0009_ledger_commitment_guards.py:46`) is missing from metadata.
  * Names differ on 4 metadata FKs (3 `inventory_balance*_tenant_id_fkey` from 0010 vs `fk_inventory_balance*_tenant`;
    1 63-char-truncated `fk_consignment_ownership_transfer_consignment_ownership_transfe`), 6 PK/unique constraints on
    the three balance tables (`inventory_balance_pkey`/`uq_inventory_balance_key` etc. vs `pk_inventory_balance`/
    `uq_balance_key` etc.), and 19 metadata check names are absent from the catalog while 20 installed check names are
    not in metadata (mostly 0010 naming + long-name truncation; expression multiset matches after parenthesis/cast
    canonicalisation except the balance/commitment checks above).
  * `platform.app_user` and `inventory_ledger.inventory_balance` column *order* differs (sets match).
  * The exit-gate metadata reconciliation compares FK semantics and unique/PK semantics only
    (`test_phase2_exit_gates.py:200-229`) and explicit index `(table, name, unique)` only (`:231-245`); it does not
    compare FK/unique/PK/check names, column order, generated expressions or check expressions. It is therefore
    consistent with the oracle but cannot detect this drift.
- These are pre-existing 0010/0009 drift (also recorded in `verification/03-gap-plan.md:127`) and are not caused by
  slices 1–3. The coder does name "I-05 residual" and "0010 hand-written balance check names … differ"
  (`PHASE2-EXIT.md:68-71`, `PHASE2-STATUS.md:45`), and the handoff explicitly says "semantic tables/columns/FKs/
  unique/PK/indexes match; all new checks match exactly" (`SLICE-3.md:207-210`). However, the exit table row
  "Installed expected schema/FKs match — **Met**" (`PHASE2-EXIT.md:21`) and the summary wording ("check names")
  overstate the result: the literal plan exit ("installed expected schema/FKs match") is **not** achieved while
  `ck_balance_on_hand` is undeployed, `qty_available` differs, and the extra checks exist only in DDL.

**Fix (non-code or small code).** Amend the exit table row to "Met for the 0033–0036 additions and FK/unique/PK/index
semantics; I-05 0010 balance metadata↔DDL drift remains (missing/extra checks, generated `qty_available`, names,
column order)" and expand residual #7 to the exact items above (or close I-05 by regenerating 0010/metadata in a
follow-up). If the lead accepts I-05 as an explicit deferred exception, record that decision next to the exit verdict.

### MINOR-2 — Check-count wording and stale-doc/residual lists are not fully accurate

- `PHASE2-EXIT.md:37` says "**12 new checks** (line non-zero, 8 status, worksheet ownership, snapshot qty_class) +
  replaced counts snapshot check" — the list is **11** new checks plus 1 replaced check (`0035:86-144`; `SLICE-3.md:163`
  says "all 11 new checks"). Fix wording to "11 new checks + replacement of the counts snapshot check".
- `PHASE2-EXIT.md:75-96` lists stale references but misses:
  `inventory-data-model/verification/00-CONSOLIDATED.md:61` ("261 statically installed (218 + 43)"),
  `inventory-data-model/STATUS.md:54` ("43 migration-only FKs / 261 static installed"), and
  `inventory-data-model/README.md:30` (still describes `PHASE2-STATUS.md` as "accepted slice 1 …" only). They are
  historical/status docs, so a one-line "historical" note or refresh is enough.
- The "Line-level FKs outside C-14 — not added" list (`PHASE2-EXIT.md:59-62`) is accurate for the named line tables
  but not exhaustive: `inventory_adjustment.reason_code_id` (header) and costing links
  (`cost_ledger_entry.{inventory_transaction_id,inventory_transaction_line_id,...}`, `cost_layer.source_inventory_transaction_line_id`,
  `cost_layer_consumption.{consuming_transaction_line_id,cost_ledger_entry_id}`) also have no FK. These are outside
  C-14 and were not claimed; add "etc." or a scope sentence so the residual list is not read as exhaustive.

### Non-counted observations (no severity)

- **Line check exception set is 8, not the plan's 6** (`SLICE-3.md:40-45`, `GAP-REMEDIATION-PLAN.md:166-167`): it adds
  `STANDARD_REVALUATION` and `LANDED_COST_EST`. Both are value-only-sounding legacy movement classes (unused by the
  current service; `MOVEMENT_TYPES` already includes them), so the check is only slightly broader; no writer was found
  that relies on them for a physical zero-qty line. Lead's message specified the 8-value list; fine.
- **C-14 fixture gate has no negative (orphan) fixture** (`test_phase2_exit_gates.py:358-368`): it loops the coder's
  `NEW_FKS` list on a mostly-empty fixture and counts 0; it does not independently derive the C-14 list. I verified C-14
  coverage independently (all named C-14 families are covered; see §3.2), and every FK is catalog-validated, so the
  gate is acceptable on fixtures; a negative test would require dropping an FK/constraint and is optional.
- **C-01/C-02a SQL is real and has positive + negative cases** (`test_phase2_exit_gates.py:92-116,323-356`); I
  reproduced the same checks independently. C-16 bounds are fully asserted in `test_0036` `_assert_partition_catalog`
  (`:188-224`) and routing/move in `:226-395`; the exit-gate test itself checks counts/min/max/anchor.
- **Oracle is a frozen fresh-head snapshot, not an independent design oracle.** `phase2_oracle.py` reads the PG catalog
  and diffs against `inventory-data-model/phase2/expected-head-catalog.json` (generated from the same head). It is a
  good regression pin and I confirmed it detects tampering (dropped index + dropped default → `ORACLE MISMATCH: 2
  difference(s)`), but design correctness comes from my independent SQL/FK audit, not from the snapshot. `build_catalog`
  writes `head = EXPECTED_HEAD` from a constant rather than reading `alembic_version`; the test separately asserts the
  version, so no current gap.
- **Timezone assumption in partition maintenance:** `0036` bounds and `_ensure_month_partition` predicates use
  `date`/`timestamptz` casts in the session timezone; the docstring says these databases are UTC. On a non-UTC
  maintenance session, default-row move for a timestamptz parent could move/leave boundary rows inconsistently. The
  container/DB session is UTC in this repo; keep the maintenance role/session UTC or make the function timezone-explicit.
- **Partition maintenance is not wired to a scheduler** (`ledger.partition.maintenance` job row still has no handler;
  `PHASE2-EXIT.md:66-67` discloses). Functions + `tools/ensure_partitions.py` are idempotent/advisory-locked and tested;
  scheduling remains a residual. Default partitions accept out-of-window rows in the meantime.
- **Costing document-number writers use `id[:8]` (32-bit hex) prefixes** (`costing/service.py:528,630,802`); the new
  partial unique indexes can expose a prefix collision at posting time on large data. M-05 (sequence/backfill policy)
  remains a Phase 3/policy item; not a regression for a fresh disposable rebuild.
- **`snapshot_qty >= 0` on count lines** is what the lead specified; note that `counts.load_positions` can return
  negative `qty_on_hand` under an `ALLOW` negative-inventory tenant (and `inventory_balance`'s DDL lacks
  `ck_balance_on_hand`), so a count snapshot of a negative position would now be rejected. This is a policy consequence
  of the chosen expression, not a slice bug; decide with the count owner if negative on-hand counts are in scope.
- **`inventory-data-model/inventory-data-model.json`** still has `foreign_key_appendix.meta.verified_snapshot` at the
  old 08:29 timestamp and baseline narrative; only the approved count fields (`251/294`) were updated, and
  `fk_edges.json` matches; disclosed in `PHASE2-EXIT.md:91-94`.
- **`inventory_baseline` expected model & tests** are updated honestly: `TARGETS` 57/294/251/43, `DEFAULT_PARTITIONS`
  checked for presence + `DEFAULT` bound, fixed-month bounds still checked, serial contiguous; unit+integration+platform
  tests pass; `phase0/audit.before.json` untouched. Baseline six-schema index totals moved 701/390 → 719/398 (the 3
  defaults inherit indexes); this is expected, not a regression.

---

## 2. What the slice actually changes (verified against the DDL/catalog)

### 2.1 `0035_fields_fks_identity` — fields, checks, identity

- **Line non-zero check** `ck_inventory_transaction_line_ck_line_nonzero_qty`
  (`qty_base <> 0 OR movement_type IN (COST_ONLY,VARIANCE,REVALUATION,STANDARD_REVALUATION,COGS_ADJUST,LANDED_COST,
  LANDED_COST_EST,DROP_SHIP)`) exists in metadata (`inventory_ledger/tables.py:195-207`) and catalog; I verified
  all 8 value-only classes at qty 0 are accepted and physical `RECEIPT/ADJUSTMENT/TRANSFER/COUNT_VARIANCE` at qty 0
  are rejected, while physical qty 5 is accepted. `inventory_ledger/service.py:43-52` maps T-04/05/06/19/24–28 to
  these classes; reversal of value-only txns is normalised to the same classes (not `REVERSAL`) in
  `validate_command` (`service.py:157-202`), so no writer regression found.
- **Counts**: `ck_inventory_count_line_ck_inventory_count_line_snapshot` is now `snapshot_qty >= 0`
  (`counts/tables.py:232`, catalog); a `-1` count line is rejected (independent). The **preflight bug is MAJOR-1**.
- **Snapshot targets**: `uom_id` nullable (FK `fk_uom_uom_id`), `qty_class` nullable default `'ON_HAND'`,
  CHECK `qty_class = 'ON_HAND'`; old-style NULL `qty_class` remains legal (no backfill); new writer inserts omitting
  them get `ON_HAND`/NULL. Verified in DB; `SnapshotRow.as_values` (`counts/engine.py:226-243`) still doesn't write
  `uom_id` (Phase 3, disclosed).
- **Worksheet line**: `uom_id` nullable (FK), `ownership` NOT NULL DEFAULT `'OWNED'`, CHECK OWNED/CONSIGNED; existing
  writer insert (omits both) gets `OWNED`/NULL; bogus ownership rejected; orphan uom/reason-code rejected. Verified.
- **8 status CHECKs**: `inventory_transfer.status`, `transfer_order.status/fulfilment_status/receipt_status`,
  `inventory_in_transit.status`, `inventory_adjustment.status`, `inventory_worksheet.status`,
  `inventory_distribution.status` — all match the model state machines (`inventory-data-model.json` state_machines:
  stock-document, inventory-distribution, transfer-order-*) and every current writer value:
  `inventory_ledger/documents.py` inserts DRAFT/IN_TRANSIT/PENDING, updates PENDING_APPROVAL/APPROVED/POSTED/REVERSED/
  VOID/FULFILLED/CLOSED/CANCELLED/PARTIALLY_RECEIVED/RECEIVED; no other app module updates these statuses (grep across
  `app/modules`, excluding tests; only `reporting/views.py` reads them). `void_document` is only routed for adjustment/
  worksheet/transfer (all allow VOID); TO and distribution have no void route and their sets exclude VOID. All allowed
  values accepted + `BOGUS` rejected independently on every column.
- **Costing document numbers**: three partial unique indexes `(tenant_id, document_number) WHERE document_number IS
  NOT NULL` on `cogs_adjustment`, `landed_cost`, `cost_revaluation` (`costing/tables.py:396-402,473-480,836-842`;
  catalog verified). Duplicate non-null rejected / multiple NULL allowed independently; preflight checks duplicates on
  all three. The five ledger docs keep their existing `(tenant_id, document_number)` UNIQUE constraints (asserted).
- **Allocation / commitment identity**: `inventory_commitment_allocation.pk_alloc` is now a real
  `PRIMARY KEY (tenant_id, commitment_id, allocation_seq)` (old `UNIQUE` converted; no FK references it);
  `uq_alloc_serial` (0009) dropped, `uq_alloc_active_serial` (0013, same predicate) kept; unconditional
  `uq_commitment_source` dropped, partial `uq_commitment_active_source` (`status = 'ACTIVE'`) kept. Independent DB
  checks: duplicate allocation key rejected, duplicate live-serial allocation rejected, serial reusable after release,
  second ACTIVE commitment for one source rejected, new ACTIVE allowed after RELEASE (0009 intent). Catalog has only
  `pk_alloc` (primary), `uq_alloc_active_serial`, `uq_commitment_active_source`. Downgrade restores
  `uq_alloc_serial`/`uq_commitment_source` + unique `pk_alloc`; verified.

### 2.2 `0035` — 33 new FKs (C-14 + systematic)

All 33 are validated, composite `(tenant_id, col) → (tenant_id, id)`, and exactly the migration's `NEW_FKS` and the
independent `EXPECTED_NEW_FKS` in `test_0035…py:65-190`. Independent catalog audit: 0 semantic/name mismatches among
`NEW_FKS`, 0 child/target type mismatches, no FK on `posted_transaction_id`, all 33 tenant-scoped. C-14 coverage checked
against `GAP-REMEDIATION-PLAN.md:129`: balances/bin/lot → item/location/status (+balance_bin.bin), commitment →
item/location/status, allocation → bin, in-transit → TO line/item/from/to location, detail → header/bin/status,
count line/snapshot → lot/serial (+snapshot bin/uom), worksheet line → item/location/status/bin/uom/reason; existing
line→item/location/status/uom and detail→line remain; 43 migration-only FKs remain. The only `*_id` columns still
without an FK on the C-14 tables are the declared residuals (line-level transfer/adjustment/distribution/TO uom/bin/status,
`inventory_transaction_line.reason_code_id`, transfer/TO from/to locations) plus `inventory_adjustment.reason_code_id`
and costing links (see MINOR-2); none is C-14-required.

### 2.3 `0036_default_partitions` — defaults, routing, maintenance

- 3 DEFAULT partitions (`costing.cost_ledger_entry_default`, `costing.cost_layer_consumption_default`,
  `traceability.serial_number_history_default`) exist; catalog 57 core partitions = 48 costing months
  (2026-01..2027-12) + 6 serial months (2026-12..2027-05 this run) + 3 defaults.
- Independent routing: 2027-05 costing/serial rows → month partitions; 2028-02 rows → DEFAULT partitions.
- `costing.ensure_month_partitions` / `traceability.ensure_month_partitions` (and `_ensure_month_partition`) exist with
  exact signatures; contain `pg_advisory_xact_lock`; are idempotent (re-run returns 0); move default rows into new
  month partitions (2028-02 entry/consumption/serial all moved; DEFAULT count 0); inserting a 2030-01 row lands in
  default, then `ensure_month_partitions(2030-01)` moves it to `…_203001`. Two concurrent calls for a new range
  returned `4` and `0` (serialized by the advisory lock; no duplicates/errors).
- `tools/ensure_partitions.py`: dry-run reports missing (6 for 2029-01..02), real run creates `{costing:4,
  traceability:2}`, second dry-run shows no missing; default args use 2026-12..2027-01 and report none missing.
- Downgrade: refuses before DDL if any DEFAULT has rows (independent: 2030-01 row → message, version stays 0036,
  schema dump identical, row kept); after moving it to a month partition, downgrade succeeds, row preserved, functions/
  defaults gone, dynamic month partition kept; re-upgrade restores defaults/functions and keeps the dynamic partition.
  Downgrade does not delete rows/partitions. `0036` has no data guard bug found.

---

## 3. Independent metadata / FK / oracle audit (not trusting the coder's helpers)

### 3.1 Fresh-head catalog (independent SQL)

`alembic upgrade head` from empty DB (8.5 s) → `0036_default_partitions`, single head (36 revisions). Independent SQL:

| Item | Expected (coder) | Measured |
|---|---|---|
| non-partition user tables (excl. `alembic_version`) | 287 | **287** |
| local FKs, all schemas (`conparentid = 0`) | 859 | **859** (all validated) |
| local FKs, six baseline core schemas | 294 | **294** |
| unique/PK constraints, non-partition | 827 | **827** |
| CHECK constraints, non-partition | 551 | **551** |
| indexes, non-partition | 1257 | **1257** |
| core partitions | 57 | **57** (48 costing + 6 serial + 3 DEFAULT) |
| DEFAULT partitions | 3 | **3** |
| FKs on `posted_transaction_id` | 0 | **0** |

Serial partitions: `202612..202705` with UTC bounds (`2026-12-01 00:00:00+00` …), contiguous; defaults named
`cost_layer_consumption_default`, `cost_ledger_entry_default`, `serial_number_history_default`.

### 3.2 Metadata reconciliation (independent union of platform + `app.modules.*.tables`)

- 287 metadata tables == 287 installed tables; columns match as sets/order except 2 pre-existing order differences
  (`platform.app_user`, `inventory_ledger.inventory_balance`; sets equal).
- 815 metadata FK semantics; 859 installed local FKs; metadata ⊆ installed; installed − metadata == exactly the expected
  44 (43 model migration-only + routing FK); 0 semantic mismatches; the 4 **name** differences are 3 0010 balance
  tenant-FK names + 1 63-char truncation; 33 `NEW_FKS` exact/tenant-scoped; 0 type mismatches; 0 posted FKs.
- Unique/PK: 827 metadata semantics == 827 installed semantics; 6 names differ on the three 0010 balance tables
  (`pk_inventory_balance` vs `inventory_balance_pkey`, `uq_balance_key` vs `uq_inventory_balance_key`, etc.).
- Explicit indexes: all 396 metadata indexes installed; catalog extras (metadata tables only) == exactly the 28 known
  platform/pricing migration-only indexes; 0 real definition mismatches (6 apparent differences are parentheses around
  literals; 0 after canonicalisation); all 11 new 0035 checks + replacement present in both metadata and catalog.
- Check expressions: after canonicalising casts/`= ANY ARRAY`/parentheses, 7 tables differ: `inventory_balance`
  (metadata-only `qty_on_hand >= 0`), `inventory_balance_lot` (catalog-only `qty_committed >= 0`), `inventory_commitment`
  (catalog-only `released_qty >= 0` from 0009), and 4 cosmetic differences (`BETWEEN` vs `>= AND <=`, `NOT LIKE` vs `!~~`,
  `NOT IN` vs `<> ALL`, array trait notation). 19 metadata check names absent / 20 installed names extra are the naming
  and truncation drift described in MINOR-1.
- `inventory_balance.qty_available` is generated in the catalog but declared plain in metadata (MINOR-1).

### 3.3 Oracle, baseline and negative detection

- `phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` → **ORACLE MATCH: 287 tables, 859
  FKs, 827 unique/PK, 551 checks, 1257 indexes, 48 costing partitions, 3 default partitions**.
- **Oracle negative check:** on a template copy I dropped `costing.uq_cogs_adjustment_document_number` and
  `costing.cost_ledger_entry_default` → `ORACLE MISMATCH: 2 difference(s)` (index + default partition missing); exit 1.
- `inventory_baseline.py` on clean fresh head: alembic `match 0036`; core tables **86/86**; core partitions **57/57**
  (3 defaults listed, bounds mismatch 0); migration-only FKs **43/43** (0 missing/mismatch); FK totals **294/294**;
  model expected loaded + consistent (`251/294/43`, 86 tables); probes **38 ok / 0 unavailable / 0 errors / 0 flagged**
  (CNT-01/CNT-02 now executable); indexes 719 total / 398 unique / 0 invalid in six-schema scope (up from 701/390
  because the 3 DEFAULT partitions inherit indexes). **Negative:** dropping the default partition → baseline
  `core_partitions: mismatch` with `missing ['cost_ledger_entry_default']`.
- `model_expected` consistent; `inventory-data-model/inventory-data-model.json` count fields 251/294/43 and
  `fk_edges.json` 251/294; non-count narrative still baseline (disclosed).

### 3.4 Behaviour checks (independent script; all passed unless noted)

- Line check: 8 value-only classes at qty 0 accepted; physical `RECEIPT/ADJUSTMENT/TRANSFER/COUNT_VARIANCE` at qty 0
  rejected (CheckViolation); physical qty 5 accepted.
- C-01 / C-02a independent SQL: clean fixture (physical line + matching detail, value-only line excluded) → 0;
  tampered header with totals/no lines → detected; physical line without detail → detected.
- 8 status columns: each allowed value accepted, `BOGUS` rejected; all 8 sets match model state machines/writers.
- Counts: `snapshot_qty=0` accepted, `-1` rejected, orphan count-line `lot_id` FK rejected; new snapshot omitting
  `qty_class/uom_id` → `ON_HAND`/NULL; `IN_TRANSIT` rejected; orphan `uom_id` rejected; NULL `qty_class` accepted.
- Worksheet: omitted `ownership/uom_id` → `OWNED`/NULL; bogus ownership rejected; orphan uom and reason-code FKs
  rejected.
- Commitment/allocation: second ACTIVE same source rejected; new ACTIVE after RELEASE accepted; duplicate allocation
  key and duplicate live serial rejected; orphan bin FK rejected; serial reusable after release accepted.
- Costing document numbers: duplicate non-null rejected on all 3; multiple NULL allowed.
- FK enforcement: orphan balance item, detail header, in-transit TO line rejected (representative; all 859 validated).
- Partitions/maintenance: routing, default moves, idempotency, concurrency/advisory lock, `ensure_partitions.py` CLI
  all verified as in §2.3.

### 3.5 Dirty path / downgrade / preflight (independent)

- Fresh head → `alembic downgrade 0034_posted_link_headers`: 0036+0035 downgrade succeeds; verified legacy shape:
  261 core FKs, snapshot/worksheet new columns absent, tautology `snapshot_qty = snapshot_qty` restored, `pk_alloc`
  UNIQUE, `uq_alloc_serial` + `uq_commitment_source` restored, no DEFAULT partitions/functions.
- Seed violating rows (zero-qty physical line, orphan balance item, `inventory_transfer.status='BOGUS'`, negative
  `inventory_count_snapshot.snapshot_qty`, duplicate costing doc number) → `alembic upgrade head` fails **preflight**
  with all five messages, `no DDL was executed`, version stays 0034, **full schema dump identical**, FKs unchanged.
  This confirms the four other preflight classes; the negative-count-line case is MAJOR-1 (not covered).
- Truncate fixture rows → upgrade succeeds (294 FKs, 3 defaults); then test the untested **0035 downgrade preflight**:
  two commitments sharing `(tenant_id, source_type, source_line_ref)` (one ACTIVE, one RELEASED) → downgrade to 0034
  fails with `Phase 2 structural downgrade preflight failed (0035)`, version stays 0035, **schema dump identical**, no
  rows deleted; removing the duplicate → downgrade succeeds (261 FKs); re-upgrade → 294.
- **0036 downgrade preflight**: insert 2030-01 `cost_ledger_entry` (lands in DEFAULT) → downgrade 0035 fails with
  `Phase 2 partition downgrade preflight failed (0036)`, version stays 0036, schema dump identical, row kept; move row
  via `ensure_month_partitions(2030-01)` → downgrade succeeds, row retained in dynamic month partition; re-upgrade
  succeeds and keeps the dynamic partition/row.

---

## 4. Test / validator results

| Check | Result |
|---|---|
| `python -m app.migrations.chain_guard --require-complete` | **OK**, 36 revisions, 0 errors/warnings |
| `python tools/feature_sets.py validate` | **VALIDATE OK**, 16 sets, 0 warnings |
| `python tools/check_parallel_plan.py` | **OK**, `migrations=36` |
| `ruff check` supplied files (migrations, changed tables, tools, new/edited tests) | **All checks passed** |
| `pytest app/tests/migrations -q` (disposable DB) | **75 passed** (0033 23, 0034 24, 0035 20, 0036 3, exit gates 2, chain 3) |
| `pytest app/tests/migrations/test_0035… test_0036… test_phase2_exit_gates.py` (no DB) | **20 passed, 5 skipped** (integration skip messages; no silent skips with DB) |
| `pytest app/tests/unit app/tests/contracts -q` (migrated DB) | **1018 passed, 1 skipped** (unit 861 collected = 860 passed + 1 skipped; contracts 158); matches coder's unit 860/1 |
| `pytest app/tests/integration -q` (fresh head DB) | **437 passed, 7 failed, 0 skipped** (coder reported 433/7/4; their 4 skipped tests executed here; same 7 failures) |
| `pytest app/tests/unit/tools/test_inventory_baseline.py test_inventory_baseline_integration.py app/tests/integration/platform_data/test_platform_schema_live.py -q` (DB) | **96 passed** |
| `python tools/phase2_oracle.py --check …expected-head-catalog.json` | **ORACLE MATCH** (287/859/827/551/1257/48/3) |
| `python tools/inventory_baseline.py …` (clean fresh head) | **match** (0036; 86/86; 57/57; 43/43; 294/294; 38 ok / 0 unavailable / 0 errors) |
| `python3 inventory-data-model/validate_model.py` | **PASS 51/51**, 0 failed |

- The same 7 full-integration failures are the pre-existing, unrelated class from the slice-1/2 reviews:
  six `assert 400 == 422` validation/error-code expectations (`platform_admin`, `platform_artifacts`,
  `platform_boundary/test_finance_reference.py:182,206`, `platform_boundary/test_outbox_jobs.py:116,201`) and
  `reporting/test_available_to_build_passthrough.py` `no partition of relation "outbox_event" found for row`
  (`occurred_at=2026-10-22`). None touches the changed tables, FKs, checks or partitions. They were reproducible before
  slice 3 and are not caused by it. No new failures vs the 1017/1 + 437/7 slice-2 baseline.
- No-DB migration test run: 0035/0036/exit gates 20 passed, 5 skipped; with DB all 75 migration tests passed. The
  new tests are real (metadata constants copied independently in `EXPECTED_NEW_FKS`/`STATUS_CHECKS`, actual catalog
  assertions, allowed/violating SQL cases, dirty downgrade/re-upgrade, partition routing/move, oracle negative check).
  The one test defect is the negative-snapshot table (MAJOR-1).
- Re-scoped 0033/0034 tests: 0033 adds the 3 doc-number indexes to its costing index-name sets and asserts 283 core FKs
  at 0033/0034 (22 metadata FKs compiled by 0008/0014); 0034 chain test now asserts position, not final head, and the
  0034 test adds the chain-guard length test. `_assert_fk_preservation` still checks 43 migration-only FKs and the
  exact installed total (283 at those revisions ignore `diff_fk_totals.status` because the model is 294 at head);
  no helper/assertion was removed. 0033+0034 re-run 46 passed (23+23) in the full migration suite; 0033 alone 23 passed.

---

## 5. Hygiene / integrity

- `HEAD` still `8058075`; nothing staged; no commit/push; no branch change. Slice-3 window (mtimes 23:09–23:33)
  contains only the handoff files: 0035/0036 migrations, 5 metadata/test files, tools, oracle JSON, migrations/test
  updates, docs/status, and the oracle snapshot; no unrelated or Phase 3 writer/service edits
  (`inventory_ledger/service.py`, `documents.py`, `counts/service.py`, `manufacturing/…service.py`,
  `procurement/service.py` mtimes remain 12:xx; git diff in the window has no writer changes).
- `design/DATA-MODEL.md` M19/M20 rows present; `design/feature-sets.json` / `parallel-plan.json` append 0035+0036 to
  FS-00/PAR-00; `app/migrations/__init__.py:4` ends at `0036_default_partitions`; `deployment/HEADLESS-READINESS.md:14`
  says 36/head 0036; `inventory-data-model/README.md:7`, `PHASE0-1-STATUS.md:22,74`, `phase0/BASELINE.md:5` updated
  with slices 1–3 and historical-snapshot notes; `phase0/audit.before.json` untouched (mtime 11:57, not rewritten);
  expected-head sets in `test_0001…py:169,182` and `test_platform_schema_live.py:42` include 0035/0036;
  baseline test head `startswith("0036_")` at `test_inventory_baseline.py:902`.
- Only a disposable Postgres 17.12 container (`inv-p2rev3-pg-7c2e`, 127.0.0.1:64579) was used; the coder's container
  was gone; `inv-s0-gate`/other stacks were not touched; no production DB/credentials; no commit. (Container + DBs
  removed after the review.)
- No new posted-immutability triggers were added; only pre-existing append-only/immutability triggers remain; the
  deferral matches the plan and is honestly stated.

---

## 6. Phase 2 exit assessment (criterion by criterion)

| Plan Phase 2 exit / step | Assessment | Evidence / caveat |
|---|---|---|
| Migrations apply to fresh DB | **Met** | fresh `upgrade head` 36 revisions (8.5 s); 75 migration tests; oracle/baseline fresh |
| Migrations apply on dirty/previous revision (copy waived by user) | **Met via downgrade/re-upgrade** | fresh → downgrade 0034 → legacy shape → preflight fail → clean → upgrade head (294 FKs); user waived real copy |
| Installed expected schema/FKs match | **Met for 0033–0036 additions + FK/unique/PK/index semantics; NOT literal for legacy 0010 metadata↔DDL** | 815+44=859 FK semantics, 827 unique/PK semantics, 28 extras, new checks in both; but `ck_balance_on_hand` missing, `ck_balance_lot_committed`/`ck_commitment_released_qty` extra, `qty_available` generated vs plain, 4 FK/6 UQPK names, 19/20 check-name diffs, 2 column orders (MINOR-1; pre-existing I-05) |
| C-01 header totals = sum(lines) | **Met on minimal fixture** | independent SQL + test: clean 0; header-without-lines detected; not run on real/full data (waived) |
| C-02a physical detail qty equality | **Met on minimal fixture** | clean 0; physical-no-detail detected; value-only excluded; C-02b report-only |
| C-14 orphan checks / missing FKs | **Met** | 33 validated composite FKs in metadata+catalog; C-14 families independently mapped; fixture 0 orphans (mostly empty tables); no negative orphan fixture; full-data orphan count waived |
| C-16 partition bounds | **Met** | 57 = 48 months + 6 contiguous serial (2026-12..2027-05) + 3 defaults; all 48 month + serial bounds asserted; routing/default move/maintenance verified |
| Schema/metadata tests + oracle green | **Met** | ORACLE MATCH (and tamper-detects); metadata reconciliation passes; chain 36, feature_sets, parallel-plan, ruff green |
| Existing invariant tests audited (G-16) | **Existing suite; 7 unrelated failures** | unit+contracts 1018/1; integration 437/7/0; failures same pre-existing outbox/400-vs-422; not caused by slice |
| Posted-immutability triggers | **Deferred — acceptable per plan** | plan says do not enable before Phase 3 status/link repairs; only existing append-only triggers remain; no audited reset exception added; no claim of zero C-18..C-21 |
| Real-copy measurement / R-03 dirty data | **Waived by user** | no real data inspected; fresh rebuild accepted; not a pass on real data |
| Writer population (snapshot uom/qty_class, worksheet uom, allocations, revaluation/COGS/landed, M-14, etc.) | **Not done — Phase 3** | explicitly deferred and not claimed |
| Metadata↔DDL residual drift (I-05) / one DDL source | **Not fully met — residual** | 0010 balance drift above; 0010 raw DDL unchanged; coder names I-05 residual |
| Line-level/other non-C-14 FKs | **Residual (not C-14)** | coder list + `inventory_adjustment.reason_code_id`/costing links; recorded, not claimed |
| Partition maintenance scheduled | **Residual** | functions + CLI tested; not wired to a job handler/cron; default partitions accept rows meanwhile |
| Other checks C-03..C-13 / C-18..C-21 | **Not claimed** | writer/data-repair dependent; not zero-claimed |

**Assessment:** All **slice-3** structural work is real and independently reproducible; the fresh-rebuild structural gate is
met **except** for the MAJOR-1 preflight defect (must fix) and the remaining I-05 0010 metadata drift (pre-existing;
must be an explicit accepted exception or closed). The immutability deferral is **consistent with the plan**, not a
silent gap. If the lead accepts I-05 as a deferred exception and the coder fixes the negative-snapshot preflight/test,
I would recommend closing Phase 2 for the fresh-rebuild structural path, while keeping C-03..C-13/C-18..C-21, writer
repairs, real data and scheduling in Phase 3. Do not claim a real-data/zero-orphan proof from this slice.

---

## 7. Coverage table

| Area | Checked? | Note |
|---|---|---|
| 0035 fields: line non-zero, snapshot uom/qty_class, worksheet uom/ownership | **Yes** | metadata + catalog + independent allowed/violating SQL |
| 0035 11 new checks + replaced count-line check | **Yes** | both metadata/catalog; behaviour; MAJOR-1 on negative preflight |
| 8 status checks vs model state machines + all current writers | **Yes** | static writer grep + state-machine JSON + DB allowed/violating |
| Costing document-number partial uniques (3) | **Yes** | metadata/catalog/behaviour; preflight duplicate check |
| Allocation PK / `uq_alloc_serial` / `uq_commitment_source` decisions | **Yes** | catalog + behaviour + downgrade restore; no FK references old PK |
| 33 FKs: count, names, columns, targets, tenant scope, types, validation | **Yes** | independent catalog audit + C-14 mapping; no posted FK |
| Existing 43 migration-only FKs / 294 core / 859 all-schema preserved | **Yes** | baseline + independent count + dump diff |
| Preflights: orphans, zero-qty, status, duplicate doc no, negative snapshot | **Partial** | four work; negative **count-line** snapshot is MAJOR-1 (snapshot-table wrong target) |
| Downgrade 0035 (restore shape) / downgrade preflight (commitments) | **Yes** | independent dirty scenario incl. previously untested commitment preflight |
| Fresh→0034→head; 0034→head upgrade; idempotent re-upgrade | **Yes** | dirty scenario + tests |
| DEFAULT partitions (3), routing, bounds, 57 total | **Yes** | independent SQL + tests |
| `ensure_month_partitions` functions: idempotent, advisory lock, move rows | **Yes** | independent moves + concurrent calls `4,0` + `pg_advisory_xact_lock` in source |
| 0036 downgrade preflight / dynamic partitions preserved / re-upgrade | **Yes** | independent + coder test |
| `tools/ensure_partitions.py` dry-run/run/json/defaults | **Yes** | CLI runs verified |
| Oracle: match + tamper detection + not self-fulfilling | **Yes** | ORACLE MATCH; negative drop tests; independent SQL counters |
| Metadata reconciliation (tables/cols/FKs/UQ/PK/indexes/checks) | **Yes (semantic)** | 0 semantic FK mismatches; name/column-order/check drift documented (MINOR-1) |
| C-01/C-02a positive + negative fixtures | **Yes** | SQL read + run; independent reproduction |
| C-14 orphan gate; C-16 bounds | **Yes** | C-14 fixture 0 orphans + catalog; C-16 bounds in 0036 + exit test |
| Full unit+contracts / integration / baseline targeted tests | **Yes** | 1018/1; 437/7/0; 96; 7 failures unrelated |
| Chain guard 36 / feature_sets / parallel_plan / ruff / model validator | **Yes** | all pass |
| Stale count references and docs | **Yes** | most current docs updated; residual stale list incomplete (MINOR-2) |
| Hygiene: no writer/Phase 3/data-copy; no commit/prod | **Yes** | mtimes + diff; HEAD 8058075 |
| Real data/copy, full-data C-01/C-02a/C-14/C-16, R-03 cleanup | **No — waived** | user-approved disposable data/fresh rebuild |
| Posted-immutability triggers | **No — deferred per plan** | acceptable; only existing append-only triggers |
| Other Phase 2/3 gates (C-03..C-13, C-18..C-21, writer population, scheduling) | **No** | explicitly not claimed; Phase 3 |
| I-05 single DDL source / 0010 balance drift | **No — residual** | MINOR-1; exit must record exception |

---

## 8. Recommendation

1. **Mandatory before accepting the migration/exit claim:** fix MAJOR-1 — change `_preflight_upgrade` negative
   `snapshot_qty` query to `counts.inventory_count_line`, update the dirty test seed/assertion (and optionally add a
   separate advisory check for snapshot-table negatives with its own wording), then re-run the migration suite and
   the negative-count-line scenario.
2. **Exit wording (MINOR-1):** change "Installed expected schema/FKs match — Met" to a qualified status and list the
   exact I-05 drift in residual #7; either get the lead's explicit acceptance of I-05 as deferred or regenerate 0010
   metadata/DDL to close it. Do not present "metadata audit 0 missing" without "semantic" and the name/definition
   exceptions.
3. **Docs (MINOR-2):** fix "12 new checks" wording; add the missed stale docs (`00-CONSOLIDATED.md:61`, `STATUS.md:54`,
   `README.md:30`) to the stale list or annotate them; expand the residual FK list or scope it.
4. **If MAJOR-1 is fixed and I-05 is accepted as a deferred exception:** close Phase 2 for the approved fresh-rebuild
   structural path. Keep Phase 3 (writers, revaluation/COGS/landed posting, allocations, imports/transfers, WIP,
   fiscal period, cost versions, real data), C-03..C-13/C-18..C-21 zero checks, partition scheduling, line/other FKs and
   immutability (after repairs) as the remaining work; do not claim Phase 2 exit on real data or zero for the
   unimplemented checks.
