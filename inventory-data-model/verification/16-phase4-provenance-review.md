# 16 — Phase 4 P4-3 first-slice review: source-document registry + ledger DocumentLink provenance

**Reviewer:** `p3-reviewer` (independent of `p4-provenance`; author of reviews 11/11a/12/13/14/14a/15)
**Date:** 2026-12-27 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0–4 tree
**Head:** `0042_source_document_registry` (42 revisions; single chain `0001`→`0042`)
**Scope:** P4-3 first slice (D-09): `platform.source_document_type` registry (migration 0042),
`app/core/document_links.py`, `LedgerService.post` provenance edges (`LEDGER_SOURCE` / `LEDGER_REVERSAL`),
compatibility/deprecation, tests, counts/model/contracts/regression; per [`../phase4/provenance.md`](../phase4/provenance.md),
[`../phase4/PHASE4-STATUS.md`](../phase4/PHASE4-STATUS.md), [`../phase4/PHASE4-PLAN.md`](../phase4/PHASE4-PLAN.md).
**Write scope:** this file only. No edits/fixes, no commit/push, no production DB; `inv-s0-gate` untouched.
Disposable container `inv-p43rev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55468`) + probe DBs
`inv_p16_probe`/`inv_p16_fresh`/temp migration DB; removed after. Probes/scratch in `/tmp` only.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | No product/runtime defect found. |
| MAJOR | **0** | Registry, migration, provenance edges, reversals, validation and compatibility all reproduce independently; existing boundary links/API and contracts intact. |
| **MINOR** | **2** | **M1** legacy pass-through has a whitespace edge: a pre-0042 row whose stored `source_doc_type` has leading/trailing whitespace (or empty string) cannot be reversed — `validate_command` strips while `inherited_source` compares the raw original, so the reversal is rejected 422 instead of passing through. **M2** the new-posting registry rule is an immediate tightening for callers using custom free-text source labels (422) — columns/read/replay/reversal are preserved and the change is documented in provenance.md §4, but the Phase 4 "no break without a deprecation window" guardrail should explicitly accept this or provide a transition path. Both are legacy/caller-compat edges, not fresh-rebuild blockers. |

**P4-3 first slice: PASS WITH MINOR — accepted.** The registry is complete against app code (35/35), the table
shape/seed/idempotency/RLS/grant are verified, migration 0042 fresh/dirty/downgrade/re-upgrade is sound, and every
new ledger posting carrying a registered source + id writes typed, idempotent edges with the documented semantics;
reversals, compensating value documents, retired codes and legacy pass-through work. No `source_doc_type`/
`source_doc_id` column, API DTO, route, contract or boundary link writer was removed/changed.
**Phase 4 is not complete:** P4-3b (boundary/free-text writers, backfill/repair, registry read API, provenance
completeness gate, posted-transaction FK/validated links, legacy-column removal after the deprecation window),
P4-4 and P4-5 remain. Phase 3 release readiness stays **0040-conditional** and was not regressed.

---

## 1. NetSuite reference / decision

Fetched `section_N2308766.html` ("Inventory Transfer Orders"): the quoted sentences are present — "Transfer orders
you create and process are **linked to any related item fulfillments and to item receipts**"; "Lines on transfer
orders cannot be partially fulfilled or partially received"; a basic inventory transfer "changes the item count in
both locations in one step"; approval commits source stock; in-transit value leaves Inventory Asset / enters
Inventory in Transit. The handoff correctly labels `DocumentLink` as a **repo extension** (D-09: NetSuite has no
generic `DocumentLink` record; explicit transaction families remain; no generic stock-document rewrite). No parity
claim is made; the reference is used only for the transfer-order linkage rationale. Decision is made and the
slice is explicitly scoped as "first slice" (vocabulary + ledger path); boundary/free-text migration and column
removal are deferred to P4-3b with an open-ended window (§4 of the handoff) — correct: no premature free-text
removal.

---

## 2. Source-document registry — verified (own disposable 0042 DB)

**Shape/DB (fresh head):** `platform.source_document_type` has 9 columns (`code` text PK, `label`, `domain`,
`description` nullable, `is_active` default true, `created_at`/`updated_at`, `version`), 2 CHECKs
(`ck_source_document_type_code_format`, `ck_source_document_type_domain`), the PK index + `ix_source_document_type_domain`
(2 indexes), `trg_source_document_type_touch`; **no `tenant_id`, no RLS** (`relrowsecurity=false`), 0 policies, 0 FKs —
global reference data like `platform.currency`; 35 rows, **all 35 active**, 8 domains:
INVENTORY 8, PROCUREMENT 9, COSTING 6, MANUFACTURING 3, WMS 6, QUALITY 1 (`quality.inspection` exact dotted
lower-case), CONSIGNED 1, SALES 1. `IMPORT` and `STANDARD` are correctly absent. PK/domain-format violations are
rejected (my probe: duplicate `ITEM_RECEIPT` → unique violation; `domain='NOPE'` and `code='bad code!'` → CHECK
violations); touch trigger updates `updated_at` (probe). `platform_app` grant verified with a temporary role:
**SELECT = true; INSERT/UPDATE/DELETE = false**; rows readable (35); role/DB removed afterwards.

**Seed completeness (independent scan):** I scanned all non-test `app/**/*.py` (excluding migrations/contracts/
tests) for quoted source-document codes used around `source_doc_type`, including ternaries/tuple-unpacking/SQL
predicates: exactly **35 distinct codes**, the set is **identical** to the seeded 35 — none unregistered, none of
the 35 unused as a literal. This covers quality.inspection, the six WMS_* codes, procurement labels
(`VENDOR_BILL_LANDED_COST_VARIANCE`, `VENDOR_BILL_VARIANCE`, `VENDOR_CREDIT`, `VENDOR_RETURN`, `PURCHASE_ORDER`,
`STANDALONE`, `SPECIAL_ORDER_LINK`, `ITEM_RECEIPT`, `VENDOR_BILL`), manufacturing (`ASSEMBLY_BUILD/UNBUILD`,
`WIP_TRANSACTION`), costing (all `*_REVERSAL`), inventory (`INVENTORY_*`, `TRANSFER_ORDER`, `ORDER_*`,
`CONSIGNMENT_TRANSFER`, `SALES_ORDER`). Boundary open-demand source labels are free text and are **not** ledger
posting sources (P4-3b residual); ledger writers all use literals from the 35.

**Migration 0042 — own `inv_p16_mig` probe + committed tests:**
- Fresh `upgrade head` → version `0042_source_document_registry`; registry 35 rows; legacy
  `inventory_transaction.source_doc_type/source_doc_id` columns still present.
- **Downgrade to 0041**: registry table dropped; a legacy transaction (`LEGACY_CUSTOM`) and an existing
  non-ledger `document_link` row survive untouched.
- **Re-upgrade**: registry recreated/re-seeded with the same 35 active rows; legacy row/link preserved; **0**
  `LEDGER_*` edges backfilled for the legacy row.
- `test_0042_source_document_registry.py` (4 tests, inside migrations **98 passed**) covers fresh shape/seed/
  CHECKs/touch/conditional grant/downgrade/re-upgrade and the dirty 0041→0042 path; my probe agrees.
- `0001_platform_core` does not create the table (not in `REVISION_0001_TABLES`); 0042 is the only creator — fresh
  build and dirty path share it. No data migration/preflight needed (new table).

---

## 3. Ledger provenance (`LEDGER_SOURCE` / `LEDGER_REVERSAL`) — verified

**Helper read:** `app/core/document_links.py` validates against the registry (registered + active; malformed/absent
→ `SourceDocumentTypeNotFound`/`Unknown`, retired → `SourceDocumentTypeInactive`), validates payload through the
public API's `normalize_document_link_payload`, inserts with `ON CONFLICT (tenant_id, link_type, from_type, from_id,
to_type, to_id) DO NOTHING` (matches `uq_document_link_key`), returns `None` on replay. `record_ledger_provenance`
writes `LEDGER_SOURCE` (from registered source type/id → `INVENTORY_TRANSACTION`/txn) when both source type and id
exist, and `LEDGER_REVERSAL` (`INVENTORY_TRANSACTION`/original → `INVENTORY_TRANSACTION`/reversal) when
`reversal_of_transaction_id` is set; `qty`/`amount_base` = `abs(total_qty_base)` / `abs(total_value_base)`.
`LedgerService.post` validates the source type / untyped id **after idempotency replay, before fiscal-period
resolution/valuation/insert**; it calls `record_ledger_provenance` after header/lines insert in the same
transaction; legacy header columns are stored as validated.

**Independent probe** (fresh 0042 tenant, real `LedgerService.post`, 16 posting categories; each verified against
the header + the `platform.document_link` row):

| Probe posting (source code → transaction) | Edge observed (link_type, from → to, qty, amount_base) |
|---|---|
| T-01 receipt, `ITEM_RECEIPT` | `LEDGER_SOURCE`, ITEM_RECEIPT/… → INVENTORY_TRANSACTION/txn, **5 / 20** |
| T-07 adjustment, `INVENTORY_ADJUSTMENT` | `LEDGER_SOURCE` 6 / 24 |
| T-09 one-step transfer (balanced), `INVENTORY_TRANSFER` | `LEDGER_SOURCE` **0 / 0** (real balances moved) |
| T-10 + T-11 TO legs, same `TRANSFER_ORDER` id | one `LEDGER_SOURCE` per leg, **0 / 0** each |
| T-20 owned count variance, `INVENTORY_COUNT` | `LEDGER_SOURCE` **2 / 10** |
| T-23 consigned count adj, `INVENTORY_COUNT` | `LEDGER_SOURCE` **1 / 5** |
| T-17 WIP issue / T-18 completion / T-19 close, `WIP_TRANSACTION` | `LEDGER_SOURCE` **1/5**, **1/7**, **0/2** |
| T-24 `COST_REVALUATION`, T-25 `COGS_ADJUSTMENT`, T-26 `LANDED_COST`, T-27 `LANDED_COST` | `LEDGER_SOURCE` **0/6**, **0/4**, **0/2**, **0/3** |
| WMS T-07 `WMS_INVENTORY_CREATE` | `LEDGER_SOURCE` **1 / 4** |
| Quality T-30 status change, `quality.inspection` (dotted lower-case) | `LEDGER_SOURCE` **0 / 0** |

All 16 cases: header `source_doc_type`/`source_doc_id` retained; exactly one `LEDGER_SOURCE`; `to_type =
INVENTORY_TRANSACTION`; `qty`/`amount_base` non-negative as documented; `created_by` null; `link_type`/`from_type`
patterns accepted (including `quality.inspection`). **Nothing unregistered was needed.**

**Reversal / idempotency (own probe):**
- Sourced receipt reverse: reversal header `T-02`, inherits `ITEM_RECEIPT` + same source id, totals −5/−20; reversal
  has **2** edges — `LEDGER_SOURCE` (source→reversal, abs 5/20) and `LEDGER_REVERSAL` (original txn→reversal, 5/20);
  original keeps its single `LEDGER_SOURCE`; re-calling `reverse()` returns the same reversal with no new edge.
- Sourceless T-07: no edge; reverse → **only** `LEDGER_REVERSAL` (2/8).
- Compensating value document: T-24 reversal posted with `COST_REVALUATION_REVERSAL` + same doc id → **one**
  `LEDGER_SOURCE` (from `COST_REVALUATION_REVERSAL`, 0/6), **no** `LEDGER_REVERSAL` (documented §3.3).
- Retired code: post T-01 with `SPECIAL_ORDER_LINK` → edge; set `is_active=false`; a new T-07 with that code is
  rejected 422 `SOURCE_DOCUMENT_TYPE_INACTIVE` with no txn/link; reversing the old row passes through (header
  keeps code/id) and writes **only `LEDGER_REVERSAL`** (4/20); reactivating restores new-posting ability.
- Legacy unregistered label: cloned a posted T-07 header/line with `LEGACY_CUSTOM`; reverse → header retains
  `LEGACY_CUSTOM`/id, **only `LEDGER_REVERSAL`**; a new posting with `LEGACY_CUSTOM` is rejected
  `UNKNOWN_SOURCE_DOCUMENT_TYPE`. Untyped legacy row (NULL type + source id) reverse → header NULL/id, only
  `LEDGER_REVERSAL`. (The whitespace edge is M1 below.)
- Replay: same idempotency key returns same transaction, `replayed=True`, links unchanged (1); no duplicate natural
  keys (0 duplicates in probe tenant).
- Rejections (422, before any write — txn/link counts unchanged): unknown code + id → `UNKNOWN_SOURCE_DOCUMENT_TYPE`
  (message names `platform.source_document_type`); unknown code without id → same; `source_doc_id` without type →
  `SOURCE_DOCUMENT_TYPE_REQUIRED`; inactive code → `SOURCE_DOCUMENT_TYPE_INACTIVE`. A registered type **without**
  an id stays a valid label (header stored, **no edge**). Existing `inventory_transaction` rows with
  unregistered labels replay by key without re-validation (tested by committed test; code path returns before
  validation).

**Committed tests / existing boundary links:** the 9 real-Postgres `test_provenance_links.py` tests pass in the
full integration run, covering receipt/adjustment/transfer/TO/import/reversal/validation/legacy/global-registry
and the `/api/v1/document-links` list/detail/filter read of ledger edges; provenance assertions were added to
counts/import C-12/WIP/revaluation/landed-bridge/quality-hold tests; existing `test_document_links_api.py` remains
green; full integration **570 passed / 7 known / 4 skipped** (581 collected; +9 provenance tests vs 561). No
`source_doc_type` column/API removal; header/filter columns retained; contract suite 158 passed, runtime/OpenAPI
artifacts byte-identical to review 15 (985/1263; aggregate 995/1274; diff ok), so no API/DTO break.

---

## 4. Compatibility / deprecation — assessment

- **Columns/read/replay:** `inventory_transaction.source_doc_type`/`source_doc_id` remain (verified in catalog and
  via headers), existing rows are readable and replay under their idempotency key; no backfill of `LEDGER_*`
  edges; old rows without edges are not claimed as linked; reversal of legacy/unregistered/retired rows is
  supported except M1. Boundary `document_link` writers, link types, `/api/v1/document-links` API, append-only
  trigger and RLS are unchanged; ledger edges are ordinary rows readable through it (committed test).
- **New postings (M2):** a new posting with an unknown/inactive source code or a source id without a type now
  returns 422; previously arbitrary free-text labels were accepted. This is the necessary registry enforcement and
  is documented in provenance.md §4 ("callers ... must switch to a registered code"), while columns and old rows
  stay. The Phase 4 plan's guardrail "no break without a deprecation window" should explicitly accept this
  tightening (or add a transition/opt-in allow-list); the decision record says the removal window is for the
  columns, not that unknown new labels remain accepted. Flagged as MINOR, not a blocker: fresh rebuild has no
  legacy callers, columns/DTO/routes are intact, and the behaviour is deliberate.
- **M1 (whitespace legacy edge):** `validate_command` strips `source_doc_type` (`service.py:285-290`), while
  `post()` compares the raw original label to the stripped validated label for `inherited_source`
  (`service.py:690-700`). My probe: a legacy row with stored `source_doc_type=' LEGACY_CUSTOM '` → `reverse()`
  raises 422 `UNKNOWN_SOURCE_DOCUMENT_TYPE` (message shows the stripped label) instead of passing through. An
  empty-string label with a source id hits `SOURCE_DOCUMENT_TYPE_REQUIRED` for the same raw-vs-stripped reason;
  with no id it succeeds but the reversal header is normalised `""`→NULL. Pre-0042 rows written with padded/empty
  labels are rare and only affect legacy compatibility; fresh rebuild is unaffected. Fix: normalise
  `original_source_type = original_source_type.strip() or None` before the inherited comparison (and compare
  `source_doc_id` as now), then add a whitespace/empty legacy reversal test. Exact-label legacy (including
  inactivated codes and NULL type + id) works as claimed.
- **No premature free-text removal:** no column/API removal, no boundary-writer migration, no backfill, no
  provenance completeness gate (22 gates unchanged), no registry read endpoint, no posted-transaction FK/validated
  link — all correctly deferred to P4-3b (provenance.md §9).

---

## 5. Regression, counts, contracts, static gates

| Check (my runs, head 0042, own container) | Result |
|---|---|
| Oracle / baseline / validate / chain / manifests | **288 tables / 865 FKs / 828 unique-PK / 561 checks / 1,260 indexes / 48+3 partitions**; baseline **86/86, 57/57, 43/43, 300/300** (257 metadata + 43 migration-only), **35/35 probes ok**, RLS 86/0/172; `validate_model` **52/52**, coverage 86/86; chain **42**; parallel plan migrations=42; features 16/16; head 0042 registered in feature-sets/parallel/DATA-MODEL/expected-head-catalog/oracle |
| `pytest app/tests/migrations app/tests/contracts app/tests/unit` (all DSNs, default xdist) | **1155 passed, 1 skipped, 0 failed** (98+158+900=1156) — the skip is the known xdist temp-DB `CREATE DATABASE` transient in `test_0001_0002_0003.py`; **migrations alone sequential: 98 passed**; unit 900 pass / 0 skip; contracts 158 pass |
| Full `app/tests/integration` (`-n 4 --dist loadfile`, all DSNs) | **570 passed, 7 failed, 4 skipped** (581 collected) — exactly the 7 known unrelated failures (platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1); +9 provenance tests vs review 15 |
| `app/tests/invariants` | **135 passed, 1 skipped** (pre-existing platform-roles skip) |
| Fresh 0042 DB `tools/phase3_checks.py` | **22/22 gates PASS**, exit 0, `not_evaluated=[]`, read-only enforced (gate count unchanged; no provenance gate yet) |
| Contracts | hashes of runtime OpenAPI / openapi json+yaml / contract-runtime-diff **identical to review 15**; export current; generate fresh; lint 0/0; diff `ok:true` (live 1263, aggregate 1274; 0 mounted-not-declared); contract suite 158 pass |
| `ruff check app` / `mypy app` | **All checks passed**; **Success: no issues found in 292 source files** |

**Test integrity:** new tests are strong: 4 migration tests (fresh/dirty/downgrade + 35-code vocabulary), 6 pure
helper/seed/scan/validation tests, 9 real-Postgres provenance tests (receipt/adjustment/transfer/TO/import/reversal/
validation/legacy/global registry + document-link API read), provenance assertions added to counts, imports C-12,
WIP, revaluation/COGS, landed bridge and quality-hold tests. Test-only unregistered fixture labels were replaced
with registered codes (`TEST_RECEIPT`→`ITEM_RECEIPT`, etc.) without changing assertions; the registry-seed scan
test is a lower-bound regex (tuple/ternary literals not matched by the regex), but my broader independent scan
found the same 35 codes; no test was removed/weakened/skipped to hide a failure (the one skip is the xdist temp-DB
transient; 4 integration skips unchanged from previous reviews). The review-15 stale baseline-integration counts
were fixed (86/300) and now pass.

**Phase 3 release readiness:** remains the **0040-conditional** record (not rewritten by P4-3). No Phase 3
regression at 0042: fresh 22/22 gates, oracle/baseline refreshed and matching, chain 0040→0041→0042 intact,
phase3 tests pass inside the 570-pass integration run, contracts 158, `validate_model` 52/52; ruff/mypy pass.
Commit/PR/CI, PG16/UAT/ops sign-off remain release-manager/user items. Phase 4 completion is not claimed.

---

## 6. Findings / remaining

**MINOR**
- **M1 (legacy whitespace/empty label reversal):** pre-0042 row with padded/empty `source_doc_type` cannot be
  reversed (422) because raw original vs stripped validated label breaks `inherited_source`; normalise the
  original before comparison + test. (Fails only for legacy labels with surrounding whitespace/empty; exact
  labels, retired codes and NULL type + id pass through correctly.)
- **M2 (new-posting tightening vs deprecation guardrail):** unregistered custom labels are now rejected on new
  postings with no transition flag; columns/read/replay/reversal preserved and behaviour documented — explicitly
  accept in the decision record or provide a transition path.

**Declared P4-3b / Phase 4 remaining (not findings):**
- Boundary/free-text writers not migrated (quality, counts, WMS, manufacturing, consignment, procurement, pricing,
  item master; `serial_ids[]`, bare lot/FK refs); registry validates the ledger path only.
- Legacy columns retained; no backfill/repair; removal only after the deprecation window and a signed decision;
  registry read API, tenant-specific codes/extensions; provenance completeness gate (C-22 candidate; legacy/direct
  inserts need a scope/exception list); posted-transaction FK/validated-link enforcement; `LEDGER_REVERSAL` for
  compensating value docs if ever wanted; edge qty/amount = abs header totals (0 for balanced T-09/T-10/T-11/T-30
  and qty 0 for value-only — signed lines remain truth).
- P4-4 partition/volume, P4-5 worksheet-vs-count usage audit remain planned; generic stock-document model no-go.
- Phase 3/D-13 residual items from reviews 14/15 unchanged (other 20 reports untyped, no summary export, etc.).

**Hygiene:** container `inv-p43rev-pg-2026` + probe DBs removed; scratch in `/tmp` only; `HEAD` `8058075`;
`git status --short` 213 entries before/after (report inside untracked tree); **no commit/push**, no production DB,
`inv-s0-gate`/`audit.before.json` untouched; contract hashes verified unchanged after diff; only this file written
by me.

**Bottom line:** the P4-3 first slice is correctly implemented and independently reproduced: registry 35/35 matches
app literals, global schema/seed/RLS/grant and reversible 0042 are sound, and real ledger postings across receipts,
adjustments, transfers, TO legs, counts, WIP, value documents, WMS and quality write typed idempotent
`LEDGER_SOURCE` edges; reversals write `LEDGER_SOURCE` + `LEDGER_REVERSAL` (or only `LEDGER_REVERSAL` for
sourceless/legacy rows); unknown/inactive/untyped are rejected before writes; existing document-link API, boundary
writers and contract remain intact. Only two legacy/caller-compat minor edges remain (whitespace labels; new-posting
tightening vs deprecation wording); no blocker/major. P4-3b/P4-4/P4-5 and the D-13 follow-ups remain.
