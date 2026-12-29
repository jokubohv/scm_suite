# Phase 2 exit-gate assessment — structural integrity (Revision 2, after slices 1–3)

**Date:** 2026-12-23 (America/New_York). **Head:** `0036_default_partitions` · 36 revision single chain.
**Baseline:** `main` @ `8058075` + uncommitted Phase 0/1/2 working tree; no commit/push; no production DB.
**Data premise (user decision):** SCM's current data is disposable — real-copy duplicate measurement,
backfill/reconciliation and rehearsal on a restored production copy are **waived**; a fresh rebuild is
acceptable. This assessment is therefore about the **fresh-rebuild structural path** (plus fresh →
downgrade → dirty upgrade), not a production data copy.

**Verdict: Phase 2 structural exit is CLOSED for the approved fresh-rebuild path, with explicit
deferrals listed below and the I-05 metadata-drift exception accepted by the lead (2026-12-24, §0).**
This is **not** a claim that every Phase 2/3 reconciliation check is zero or that metadata↔installed
parity is exact by name/column order. C-03..C-13 and C-18..C-21 (writer/data-repair dependent) are
**not claimed**; Phase 3 is not started; posted-immutability triggers are deliberately deferred.

## 0. Lead closure decision — 2026-12-24

- **Independent review 10 (first pass):** CHANGES REQUIRED — 0 BLOCKER / 1 MAJOR / 2 MINOR. MAJOR-1
  (negative-`snapshot_qty` preflight queried the wrong table) and MINOR-1/2 were fixed by the coder.
- **Post-fix verification 10a:** **PASS — 0 open BLOCKER / 0 MAJOR / 0 MINOR**; reviewer independently
  reproduced the 0034→head negative-count-line preflight (clear error, no raw `CheckViolationError`,
  no DDL, version stays 0034, schema dump byte-identical), and confirmed the exit wording is accurate.
- **Lead decision:** I **accept** the pre-existing I-05 0010/0009 metadata↔DDL drift (missing/extra
  checks, generated `qty_available`, FK/PK/unique/check name mismatches, two column-order diffs) as an
  explicit Phase 2 closure exception. All 0033–0036 additions and FK/unique/PK/index semantics match;
  exact-name/column-order parity is not claimed. Follow-up: regenerate 0010/metadata from one DDL
  source in Phase 3/4.
- **Phase 2 status:** closed on the approved fresh-rebuild path. Real-data checks/backfill are waived
  by user decision; C-03..C-13 and C-18..C-21, writer population, posted-immutability triggers,
  scheduler wiring and non-C-14 FKs remain Phase 3/deferred and are not claimed. No commit/push.
- Reports: [review 10](../verification/10-phase2-slice3-exit-review.md) ·
  [post-fix verification 10a](../verification/10a-phase2-postfix-verification.md).

**Review 10 status (CHANGES REQUIRED — 0 BLOCKER / 1 MAJOR / 2 MINOR):** MAJOR-1 is **fixed**: the
negative-`snapshot_qty` preflight now queries `counts.inventory_count_line` (the table that receives the
`snapshot_qty >= 0` check) and a dedicated 0034→head regression test seeds a negative **count-line** row
and asserts the clear preflight error with no DDL (and no raw `CheckViolationError`). MINOR-1 is
addressed by qualifying the exit row and expanding §3 #7 with the exact 0010/0009 metadata↔DDL drift;
MINOR-2 is addressed by fixing the check count wording and completing the stale-doc and residual FK
lists. Re-verified after the fix: 0035 tests **21 passed**; full migration suite **76 passed**; oracle
`ORACLE MATCH`; baseline unit/integration/platform live **96 passed**; baseline tool 86/86 tables,
57/57 partitions, 43/43 migration-only FKs, 294/294 FKs, 38 ok / 0 unavailable probes; chain guard 36,
feature_sets, parallel-plan, ruff green. **The lead accepted the I-05 drift exception in §3 #7 on
2026-12-24 (§0); post-fix verification 10a is PASS (0 open BLOCKER/MAJOR/MINOR).**

## 1. Plan Phase 2 exit criteria → evidence

| Criterion (GAP plan §Phase 2 exit, review 06/08/09) | Status | Evidence |
|---|---|---|
| Migrations apply to fresh DB | **Met** | `alembic upgrade head` from empty → `0036_default_partitions`: fresh migration tests 76 passed; fresh head in oracle test; baseline tool ran on clean `inv_p2_s3_baseline`. |
| Migrations apply on dirty/previous revision (copy waived) | **Met via rewind/downgrade path** | fresh head → `downgrade 0034` → legacy shape asserted (261 FKs, tautology, old identity/indexes, no defaults/functions) → violating fixture rows → `upgrade head` preflight fails with no DDL → cleaned → upgrade head succeeds (294 FKs). 0036 downgrade preflight blocks when DEFAULT holds rows and succeeds after moving them; re-upgrade restores defaults/functions. A restored real 0034 copy was waived (disposable data). |
| Installed expected schema/FKs match | **Met for the 0033–0036 additions + FK/unique/PK/index semantics; exact-name/column-order metadata↔DDL parity NOT met** | Fresh head: 287 metadata tables and column **sets** match; **251 metadata FKs + 43 migration-only core FKs = 294** installed core FKs; all-schema 815 metadata semantics + 44 migration-only = 859 local FKs; metadata FK semantics ⊆ installed, extras exactly the 44; unique/PK semantics 827 exact; metadata explicit indexes all installed, extras exactly the 28 known platform/pricing migration-only indexes; all 11 new checks + replaced count-line check in both; frozen oracle `expected-head-catalog.json` matches (287 tables, 859 FKs, 827 unique/PK, 551 checks, 1257 indexes). Baseline tool: 86/86 tables, 57/57 partitions, 43/43 migration-only, 294/294 FKs. **Not met:** pre-existing I-05 0010/0009 metadata↔DDL drift (missing/extra balance & commitment checks, generated `qty_available`, 4 FK names + 6 PK/unique names, 19/20 check-name mismatches, 2 column-order diffs) — see §3 #7; lead-accepted Phase 2 closure exception 2026-12-24 (follow-up: regenerate 0010/metadata from one source). |
| C-01 header totals = sum(lines) | **Met on minimal fixture** | `test_phase2_exit_gates`: fixture (physical + value-only lines + matching details) → 0 mismatches; header with totals and no lines → 1. Not run on production data (waived). |
| C-02a physical line detail qty equality / no missing detail | **Met on minimal fixture** | Fixture (physical lines with matching details; value-only line excluded) → 0; a physical line without detail → 1. Value detail not compared (C-02b remains report-only / Phase 3). |
| C-14 orphan checks / missing FKs | **Met** | 33 new validated FKs exist in metadata + catalog (covers C-14 list + systematic extras); 0 orphan rows on fixture for all 33; existing line→item/location/status/uom + detail→line FKs remain; no `posted_transaction_id` FK. Orphan checks not run on production rows (waived). |
| C-16 partition bounds | **Met** | 57 core partitions: 48 costing months (2026-01..2027-12, bounds verified), 6 contiguous serial months annotated this run **2026-12..2027-05** (bounds verified), 3 DEFAULT partitions; rows route to correct month/DEFAULT; maintenance auto-move verified; `ensure_month_partitions` + script idempotent. |
| Schema/metadata tests + oracle green | **Met** | `tools/phase2_oracle.py --check` → ORACLE MATCH; metadata reconciliation test passes; metadata/guard tests; chain guard 36, feature_sets, parallel-plan, ruff green. |
| Existing invariant/schema tests audited (G-16) | **Partially / existing suite** | Full unit with DB: 860 passed, 1 skipped. Full integration: 433 passed, 7 failed, 4 skipped — the 7 are the same pre-existing unrelated class noted in slice 1 (outbox partition boundaries and 400-vs-422 validation expectations; none touch the changed tables). Full migration suite: 76 passed. No new invariant failures from the 33 FKs/checks. |
| Posted-immutability triggers (plan: after Phase 3 repair) | **Explicitly deferred** | Not enabled (plan: do not enable before Phase 3 status/link corrections). Only existing append-only fact-table triggers remain; no audited reset exception added. |

## 2. Structural inventory after slice 3

* **Tables:** 287 metadata tables / non-partition relations; 86 core tables unchanged; 57 core partitions
  (was 54) including 3 DEFAULT.
* **FKs:** core metadata **251** (was 218, +33), core migration-only **43** (unchanged), core installed
  **294** (was 261). All-schema: 815 metadata, 44 migration-only (43 core + manufacturing routing),
  859 installed local FKs (was 826). `posted_transaction_id` FKs: 0 (Phase 3/M-04).
* **Constraints/indexes added:** **11 new checks** (line non-zero, 8 status, worksheet ownership, snapshot
  qty_class) **+ 1 replaced check** (counts snapshot tautology → `snapshot_qty >= 0`); 3 costing doc-number partial unique indexes; allocation
  PK `pk_alloc`; `uq_alloc_active_serial` + `uq_commitment_active_source` declared in metadata (already
  installed); `uq_alloc_serial` and `uq_commitment_source` dropped.
* **Fields added:** snapshot `uom_id`, `qty_class` (ON_HAND for new rows; old rows NULL; no backfill);
  worksheet line `uom_id`, `ownership` (OWNED default).
* **Partitions/maintenance:** 3 DEFAULT partitions + `costing.ensure_month_partitions`,
  `traceability.ensure_month_partitions` (+ internal helpers) + `tools/ensure_partitions.py`.
* **Oracle:** `phase2/expected-head-catalog.json` frozen from clean fresh head; `tools/phase2_oracle.py`
  regenerates/checks it; serial-history months validated dynamically (migration-anchored window).

## 3. Explicit deferrals (not done, intentionally)

1. **Posted-immutability / audited 403/409 reset triggers** — deferred until Phase 3 status/link repairs
   (plan instruction). No safe audited approach was attempted; default defer.
2. **Real-copy measurement/rehearsal and R-03 data repair** — waived by user (disposable data; fresh
   rebuild). No backfill/cleanup was executed.
3. **Writer-side population / Phase 3:** snapshot `uom_id` and counts-writer `qty_class` population
   (M-17/M-07); worksheet `uom_id` / explicit ownership population; revaluation/COGS/landed-cost posting
   (R-02); allocation writer/reallocate (M-10); WIP/commitment arithmetic; count approval/qty_class
   semantics; import/transfer/M-14 stage links; posted-link FKs; source registry/DocumentLink; fiscal
   period gate; cost versions; serial `current_bin_id`. All remain Phase 3.
4. **FKs outside C-14** — not added (list is not exhaustive): `inventory_transfer_line` (uom/bin/status),
   `transfer_order_line` (uom/bin), `inventory_adjustment_line` (location/status/bin/uom/reason),
   `inventory_distribution_line` (to_location/status/bin), `inventory_transaction_line.reason_code_id`,
   `inventory_adjustment.reason_code_id`, `inventory_transfer`/`transfer_order` from/to locations, and
   costing links (`cost_ledger_entry.{inventory_transaction_id, inventory_transaction_line_id, ...}`,
   `cost_layer.source_inventory_transaction_line_id`, `cost_layer_consumption.
   {consuming_transaction_line_id, cost_ledger_entry_id}`, etc.). Recorded residual; no semantic claim.
5. **Allocation writer shape** — PK/active-source/duplicate-index schema cleanup done because safe without
   a writer; allocator/reallocate writer semantics and any row-level allocation index decisions remain
   Phase 3.
6. **Partition maintenance scheduling** — SQL functions + CLI provided and tested; not wired to a job
   handler/cron in the app (existing `ledger.partition.maintenance` job row has no handler).
7. **Metadata↔DDL exact-name/column-order drift — pre-existing I-05 (0010/0009); lead-accepted Phase 2
   closure exception (2026-12-24, §0).** FKs/unique/PK/index **semantics** and the 0033–0036 additions match exactly,
   but literal metadata↔installed parity is **not** met:
   * `inventory_balance.qty_available` is `GENERATED ALWAYS AS (GREATEST(qty_on_hand - qty_committed, 0))
     STORED` in `0010_ledger_balances.py:39`, while metadata declares a plain `NUMERIC` default `0`.
   * metadata `ck_balance_on_hand` (`qty_on_hand >= 0`) is **absent from 0010 DDL**; installed
     `ck_balance_lot_committed` (`0010:96`) and `ck_commitment_released_qty` (`0009:46`) are **absent from
     metadata**.
   * names differ on 4 metadata FKs (3 `inventory_balance*_tenant_id_fkey` from 0010 vs
     `fk_inventory_balance*_tenant`; 1 truncated `fk_consignment_ownership_transfer_consignment_ownership_transfe`),
     6 PK/unique constraints on the three balance tables (`inventory_balance_pkey`/`uq_inventory_balance_key`
     etc. vs `pk_inventory_balance`/`uq_balance_key` etc.), and 19 metadata check names are absent while 20
     installed check names are not in metadata (expressions match after canonicalisation except the
     balance/commitment checks above).
   * column **order** differs for `platform.app_user` and `inventory_ledger.inventory_balance` (sets match).
   The oracle pins installed names, and the metadata reconciliation test compares FK/unique/PK/index
   **semantics** (plus new check names) only — it cannot detect this name/column-order/generated-expression/
   check-expression drift. 0010's hand-written balance DDL is unchanged; closing I-05 needs a follow-up
   that regenerates 0010/metadata from one source. Lead acceptance of this exception is the remaining
   exit decision — **accepted by the lead on 2026-12-24 as an explicit closure exception; follow-up to
   regenerate 0010/metadata from one DDL source is recorded.**
8. **Other Phase 2/3 gates** — C-03..C-13, C-18..C-21, full-data invariant zero checks, target
   baseline/freeze activation are not claimed here.

## 4. Stale count references for lead to refresh (not edited — historical or broad docs)

These still state pre-slice-3 counts (218/43/261, 54 partitions) or old head references; they were left
untouched per scope/history:

* `inventory-data-model/GAP-REMEDIATION-PLAN.md:25, :209, :249` (218+43=261; 54 partitions) — plan text
  is the revision-2 baseline; a short "after Phase 2" note or new revision would be needed if kept current.
* `inventory-data-model/API-REVIEW.md:15, :119, :141` (218/43/261; 43 migration-only; 0010 drift).
* `inventory-data-model/INVENTORY-DATA-MODEL.md:103, :157-158, :536-537` (218+43=261; 43 migration-only).
* `inventory-data-model/README.md:139` (261 = 218 + 43). `README.md:30` also still describes
  `PHASE2-STATUS.md` as "accepted slice 1 …" only (needs a slice-2/slice-3 refresh).
* `inventory-data-model/verification/00-CONSOLIDATED.md:61` ("261 statically installed (218 + 43)") and
  `inventory-data-model/STATUS.md:54` ("43 migration-only FKs / 261 static installed") — historical/status docs.
* `inventory-data-model/PHASE0-1-STATUS.md:24` (Phase 0 historical run at 0032: 54/54 partitions,
  261/261 FKs — historical, not current).
* `inventory-data-model/phase0/BASELINE.md` rows 47/215 and `phase0/audit.before.json` (historical 0032
  snapshot; intentionally not rewritten).
* `inventory-data-model/verification/08-*.md`, `09-*.md` and `phase2/SLICE-1.md`, `SLICE-2.md` (review /
  slice history: 261/54/2 unavailable refer to those points in time).
* `inventory-data-model/inventory-data-model.json` non-count narrative (`as_built_notes`/cross-entity
  edge list) still describes the 8058075 baseline; only the approved count fields
  (`metadata_fk_total_all_targets` 251, `installed_fk_total_expected` 294) were updated. `build_model.py`
  narrative notes were not rewritten.
* `deployment/MCP.md` / other reachability docs may still mention old migration counts; only
  `HEADLESS-READINESS.md` was updated to 36/`0036_default_partitions`.

## 5. Bottom line

The Phase 2 **structural** slice is complete for a fresh rebuild: guarded/idempotent migrations 0033–0036,
fields/checks/identity cleanup, 33 validated C-14/systematic FKs (251 + 43 = 294 core), default
partitions + maintenance, installed oracle, metadata reconciliation, and C-01/C-02a/C-14/C-16 fixture
gates. Deferred items above are explicit and none is silently passed.

Review 10 raised **1 MAJOR** (wrong table in the negative-`snapshot_qty` preflight) and **2 MINOR**
(exit-table overstatement of metadata↔DDL parity; check-count/stale-doc/residual lists). MAJOR-1 is
fixed and re-verified in 10a (PASS, 0 open BLOCKER/MAJOR/MINOR); MINOR-1/2 are addressed in this
revision. The structural gate is **closed for the approved fresh-rebuild path**; the lead explicitly
accepted the pre-existing I-05 0010/0009 metadata drift as a deferred exception on 2026-12-24 (§0, §3
#7). Phase 3 remains not started; its checks are not claimed.
