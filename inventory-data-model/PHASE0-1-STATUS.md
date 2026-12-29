# Phase 0 + Phase 1 — implementation status

**Date:** 2026-12-23 (America/New_York) · **Baseline:** `main` @ `8058075` working tree; no commit/push
**Authority:** [GAP-REMEDIATION-PLAN.md](GAP-REMEDIATION-PLAN.md) Revision 2 (as amended after review 06) — Phase 0 and Phase 1 only. **No Phase 2/3 schema/data migration was started.**

This is an honest checkpoint: **Phase 0 tooling + freeze control are implemented and tested** (target-DB run still pending); the **Phase 1 implementation pass is complete for review** (contract bodies, MCP, security, metadata, scope, slug, CYCLE, If-Match/ETag, required Idempotency-Key, Problem/SuperAdminToken, paging, UoM/currency, alias deprecation, reachability docs). **Residual follow-ups remain and are not claimed complete** — see §2.2/§2.3.

---

## 1. Phase 0 — installed baseline + effective freeze

### 1.1 Delivered

| Work | Files | Evidence |
|---|---|---|
| Read-only baseline/audit CLI | [`../tools/inventory_baseline.py`](../tools/inventory_baseline.py); tests [`../app/tests/unit/tools/`](../app/tests/unit/tools) | [phase0/BASELINE.md](phase0/BASELINE.md); demo [phase0/audit.before.json](phase0/audit.before.json) (1.4 MB, labelled `demo-clean-migrated`); [phase0/probe-smoke.seeded.json](phase0/probe-smoke.seeded.json) |
| Scoped posting freeze/kill switches | [`../app/core/posting_freeze.py`](../app/core/posting_freeze.py), `app/core/config.py`, `app/api/main.py`, `app/core/jobs/handlers.py`; tests [`../app/tests/unit/phase0/`](../app/tests/unit/phase0) | [phase0/KILL-SWITCHES.md](phase0/KILL-SWITCHES.md) |
| Regression tests | `app/tests/unit/tools`, `app/tests/unit/phase0` | **279 passed, 1 skipped** (the integration test skips without a DSN); 90 unit + 1 integration baseline, 189 phase0 |

### 1.2 Baseline: what the demo proves (and does not)

A **new, disposable** PostgreSQL container was created on a non-default port with the repo's own `alembic -c alembic.ini upgrade head` (32 revisions at that time, head `0032_currency_global_writes`; Phase 2 slices 1–3 later add 0033, 0034, 0035 and 0036); no existing stack/container, production DB, or credentials were touched. The container was removed. Results:

- **86/86 core tables**, **54/54 partitions** (bounds match), **43/43 migration-only FKs**, **261/261 local core FKs** (218 metadata + 43 migration), Alembic head matches. `unknown=[]`; extras outside the 86-table model counted separately.
- Installed catalog captured: 374 user relations across 15 schemas; 1,018 core constraints, 696 core indexes, 160 triggers, 172 core RLS policies; 86/86 core tables RLS enabled; no PUBLIC grants.
- **38 baseline probes**: 36 executed with **0 flagged rows** on the clean DB, 2 `unavailable` (`inventory_count_snapshot.uom_id` / `qty_class` do not exist at 0032 — recorded as missing columns, not false zeros), 0 errors.
- A separate synthetic seeded DB proved the probes can fire: all 36 executable probes flagged seeded rows (42 rows total), matching the seed plan.
- Read-only was enforced (`transaction_read_only=on`, REPEATABLE READ READ ONLY, only SELECT/catalog SQL, runtime refusal if not observed; `writes_issued=false`). `--strict` exits 1 on the clean/as-built DB because of the two unavailable probes; exit 2 on connection/args failure, no report written.
- The tool is **observational only**; it is not the corrected C-01..C-21 reconciliation suite and does not prove invariants.

### 1.3 Freeze: what is ready and what is not

Default-OFF, process-wide `POSTING_FREEZE` env (comma list or `all_posting`), parsed/validated at app creation. Nine explicit scopes:

| Scope | HTTP commands (mutating only) | Job guarded |
|---|---|---|
| `imports.post` | POST `/imports/{id}/post`, `/retry` | `ledger.import.process` |
| `costing.revaluation.post` | POST `/cost-revaluations/{id}/post`, `/reverse` | `costing.standards.revalue` |
| `costing.cogs_adjustment.post` | POST `/cogs-adjustments/{id}/post`, `/reverse` | `costing.cogs.true_up` |
| `landed_cost.direct_post` | POST `/landed-costs/{id}/post`, `/reverse` | `costing.landedcost.allocate` |
| `manufacturing.post` | all mutating `/work-orders*`, `/assembly-builds*`, `/assembly-unbuilds*`, `/wip-transactions*` | — |
| `wms.post` | POST putaway / replenishment / status-change task `/complete` | — |
| `quality.post` | POST quality inspection `/hold`, `/release-hold` | — |
| `distribution.post` | POST `/inventory/distributions/{id}/post`, `/reverse` | — |
| `cost_version.activate` | POST `/cost-versions/{id}/activate` | — |

- Blocked HTTP returns **409 `application/problem+json`** with `code=POSTING_FROZEN`, `scope`, method/path, correlation/trace ids, **before auth/validation/DB**. Reads, health/ready, pre-posting transitions and unrelated writes pass. Unknown tokens fail app creation loudly; `all_posting` is the explicit umbrella (not "all writes").
- Four posting job handlers raise `PostingFrozenError` at entry; worker retries then fails the job (not skipped/succeeded). Changing the env requires restarting **API + worker** processes.
- Operational state: **switches are not enabled anywhere**; target freeze + target baseline remain for the real stack.

**Still required for the Phase 0 exit on the target:** backup/snapshot + run `inventory_baseline.py` with a read-only target role, save target `audit.before.json`, triage flagged rows into review queues, assign DBA/data/release/finance/security owners and D-01..D-15 owners, set `POSTING_FREEZE` per runbook and verify, and run the corrected C-01..C-21/fixture suite. **Not covered by the freeze:** procurement's landed-cost bridge through item-receipt/vendor-bill/vendor-credit posting, counts/adjustments/transfers/consignment, direct service/script/SQL writes, unguarded other jobs, MCP proxies (inherit the ASGI middleware but not directly tested). See [KILL-SWITCHES.md](phase0/KILL-SWITCHES.md) §6.

---

## 2. Phase 1 — API contract hardening (in progress)

### 2.1 Delivered

| Work | Result |
|---|---|
| **Mounted skeleton closure** | Added builders for `item_master` (FS-01, 62 mounted ops), `reporting` (FS-15, 24), `inventory_balances` (FS-04, 5); shared `app/contracts/mounted_builders.py`. **x-skeleton 99 → 11; mounted skeletons 88 → 0**; mounted ops missing requestBody **31 → 0**; target ops now carry real bodies, `security`, one catalogued scope, `x-implemented`. |
| **Security in contract** | Explicit no-`security` ops **110 → 11** (all 11 are unmounted x-skeleton rows; they inherit the top-level default). Runtime-mounted ops without security **99 → 0**. 8 public/allowlisted platform ops carry explicit `security: []`; 91 target ops + MCP now carry runtime security; `SuperAdminToken` is defined. |
| **Stock-ledger cost scope** | `GET /api/v1/reports/stock-ledger` now requires `reporting.cost.view` in `ENDPOINTS`/handler/code (contract builder emits the single scope). |
| **Report catalogue slug** | `ReportCatalogueEntry.slug` added; all 21 views have a slug; verified round-trips to `REPORT_ALIASES` (export endpoint). |
| **Count `CYCLE` create** | `CountCreate.count_type` accepts `CYCLE`; fragment + aggregate regenerated (contract `CountCreate` enum confirms CYCLE). |
| **Item-master If-Match + error convention** | All eight handlers that discarded `If-Match` now enforce `expected_version` (category, uom type, uom, purchasing, sales, accounting, barcode, kit member). Error convention unified with ledger/traceability/WMS: malformed header → **422 `VALIDATION_FAILED`**, stale version → **412 `STALE_VERSION`** (item-master previously used 412 `PRECONDITION_FAILED`); missing required If-Match remains 428 `PRECONDITION_REQUIRED` on tenant configuration. |
| **Required Idempotency-Key declarations** | Item-master `Idempotency-Key` is now a required header (26 writes) and all ledger write dependencies are required (FS-04/05); OpenAPI/runtime/contract regenerated. Missing header now returns the stable **400 `IDEMPOTENCY_KEY_REQUIRED`** problem+json (mapped from FastAPI validation) instead of 422/optional drift; present key reaches the handler. Runtime write headers: **278 required / 198 optional / 284 absent** (was 214/262/284); remaining optional/absent modules not yet normalized. |
| **Problem schema, SuperAdminToken, top-level security** | Contract `Problem` aligned to the runtime shape (`status/code/message` required; `title/type/details/correlation_id/trace_id`); `SuperAdminToken` scheme defined for the 3 bootstrap ops; runtime default top-level `BearerAuth \| ApiKeyAuth` added, while public/allowlisted operations keep explicit `security: []` (MCP stays API-key-only). |
| **Tests / gates** | `contracts/lint.sh` PASS; `generate --check` exit 0; real-DB integration checks on disposable Postgres: `test_ledger_api.py` **11 passed** (incl. new balance/commitment paging) and `test_counts_api.py` **12 passed**; all checked builders (`item_master`, `reporting`, `inventory_balances`, `counts`, `inventory_ledger`, `platform`) `--check` exit 0; targeted suites **479+ passed, 6 skipped**; contract suite **158 passed**; new 18 contract tests pin skeleton closure/security/request bodies/scopes/slug/MCP/Problem; full unit regression with `TEST_DB_PROFILE=skip` **819 passed, 41 skipped** after paging/idempotency/security/UoM/runtime-scope/alias-deprecation/ETag changes. (`TEST_DB_PROFILE=skip` is needed locally because the default local Postgres is reachable but unmigrated; those skipped/failing tests are DB integration tests.) |
| **Paging (balances, commitments, counts)** | Added `limit` + opaque `cursor` to GET `/inventory/balances`, `/balances/by-bin`, `/balances/by-lot`, `/in-transit`, `/inventory/commitments` and `/inventory-counts`; returns `next_cursor` while more rows exist. Cursors are base64url `{"offset":N}` tokens (documented in `app/core/pagination.py`; not snapshot-consistent). Counts list `count` is now the **total**, not page length; ordering has stable id tiebreakers; malformed cursor → 422; contracts/OpenAPI/builder fragments regenerated. |
| **CountLineOut UoM** | `CountLineOut.uom_id` restored in the API DTO (and runtime/contract response schema) after the DB column was present but hidden; `test_count_line_out_exposes_capture_uom` covers the schema. |
| **Balance/availability UoM & currency** | `base_uom_id` (from `item_master.item`) and `value_currency` (tenant base currency) added to `BalanceOut`, `BalanceBinOut`, `BalanceLotOut`, `AvailabilityOut`, `InTransitOut`; read SQL joins item/tenant; no schema change. Integration assertions added and verified on disposable Postgres. |
| **ETag on versioned GETs** | `SCMAPIRoute` now adds `ETag: "<version>"` to successful GET responses whose JSON object has an integer top-level `version` (existing tenant-config ETag preserved via `setdefault`; lists/errors/streams untouched). Makes the existing optional `If-Match` usable for reads; 2 unit tests added. Not every mutable resource exposes `version`/`If-Match`, so optionality remains. |
| **Reachability docs refreshed** | `deployment/HEADLESS-READINESS.md` and `deployment/MCP.md` updated to 983 paths / 1,261 ops, then-current 32 migrations/head 0032 (now 36/head 0036 after Phase 2 slices 1–3), 0 runtime x-skeleton/x-todo, 1,242 x-required-scopes, 11 public/6 self-service/2 api-key allowlists, 279 deprecated aliases, and the 11 aggregate skeleton rows. Added the live hidden admin alias caveat (8 admin attachment/document-link routes + hidden `/openapi.json`; 1,271 live route entries vs 1,261 documented ops). |
| **Ignored fields dropped** | `CommitmentCreate` no longer accepts the never-persisted `expires_at` / `source_ref` fields (accepted-and-ignored contract removed; `source_line_ref` remains the required source reference). Runtime/contract regenerated; contract test asserts the fields are absent. |
| **Alias deprecation** | Legacy alias routes (`*_alias` endpoints and generated `*_canonical` wrappers) are now **`deprecated: true`** in runtime OpenAPI and contract: **279 deprecated operations** (deprecation propagated through all builder fragments; `SCMAPIRoute` flags by endpoint naming). Alias routes remain mounted/shadowed for compatibility; removal/duplicate-shape cleanup is follow-up. |
| **Runtime scope/allowlist metadata** | Runtime `app.openapi()` now publishes `x-required-scopes` for all **1,242** scoped mounted ops (from real `require_scope` dependency closures; FastAPI 0.138 `_IncludedRouter` flattened). It also publishes `x-allowlist` for **11 public, 6 self-service and 2 api-key (MCP)** ops. Contract and runtime metadata agree for every mounted operation (contract test); only contract-only `/openapi.json` has no runtime counterpart. `deployment/runtime.openapi.json` re-exported. |
| **`/mcp` contract closure** | Added `GET/POST /api/v1/mcp` to the FS-00 platform fragment with explicit `x-allowlist: "api-key"` (no invented catalogue scope; per-proxied-call tenant scopes remain runtime-enforced). `contract_runtime_diff.py` now **ok: true**, `mounted_not_declared: []`; contract aggregate **993 paths / 1,272 ops**, implemented 1,261, 11 unmounted skeletons. |
| **Runtime OpenAPI** | `deployment/runtime.openapi.json` re-exported for the current runtime (same 983 paths / 1,261 ops; current schemas). |

### 2.2 Residual Phase 1 items (not yet done; do not call Phase 1 complete)

1. **Remaining Idempotency-Key declaration drift** — item-master (26) and ledger (FS-04/05) write headers are now required and error-mapped; runtime totals are **278 required / 198 optional / 284 absent**. Other modules' optional/absent write headers (and 7 item-master writes with no header: PATCH/DELETE/action endpoints) are not normalized; the broader matrix remains.
2. **279 aliases still mounted/shadowed** — now **deprecated: true** in runtime+contract (279 ops), but not removed; duplicate path shapes and reachability docs still need cleanup.
3. **DTO permissiveness/typed rows** — built contract schemas now all carry real property shapes (no loose top-level request/response), and count/balance UoM/currency are fixed; many DTOs remain permissive (`additionalProperties`, optional required flags) and report rows remain generic objects (#5).
4. **If-Match optionality remainder** — error codes are unified (`VALIDATION_FAILED` 422 / `STALE_VERSION` 412), required-missing is 428 on tenant config, and versioned GETs now emit ETag. Most advertised If-Match headers remain optional, and not every mutable resource exposes `version`/`If-Match`; making If-Match mandatory/consistent availability is still open.
5. **Report DTO/typed rows**, report catalogue mapping done for slug only; report views/period semantics not changed.
6. **Old malformed/unmounted skeletons (11)** left as contract-first rows (not invented as runtime routes); `/openapi.json` is deliberately not a runtime operation (hidden root route exists but is not in the runtime artifact).

### 2.3 Phase 1 exit gate status

- `contracts/lint.sh` PASS (993 paths / 1,272 ops / 16 FS / 21 contracts), `generate --check` PASS, all builders `--check` PASS, contract suite 158 tests PASS — **green**.
- "contract/runtime diff clean": **YES** — `tools/contract_runtime_diff.py` `ok:true`, `mounted_not_declared:[]`; 11 intentional unmounted skeletons remain and are clearly labelled x-skeleton.
- "generated-SDK smoke": not run.
- "no duplicate shapes": **not yet** — 279 aliases are deprecated but still mounted/shadowed.
- "query/headers enforced": partially — stock-ledger cost scope, item-master If-Match, required Idempotency-Key on item-master/ledger writes, and paging on balances/commitments/counts; other modules/DTOs not.

**Therefore: the Phase 1 implementation pass is complete for code review/handoff; the exit gate is not fully met and the residual follow-ups in §2.2 are not claimed complete.** Phase 2/3 remain unstarted as required.

---

## 3. How to run / verify

```bash
# Phase 0 unit suite (no DB)
python3 -m pytest app/tests/unit/tools app/tests/unit/phase0 -q -o addopts=''   # 279 passed, 1 skipped (here)
# Phase 0 baseline against a target read-only role
DATABASE_URL='postgresql://<ro>:<pw>@<host>:5432/<db>' \
  python3 tools/inventory_baseline.py --output <audit.before.json> --label target-before --pretty
# Freeze (then restart API + worker)
POSTING_FREEZE=imports.post,costing.revaluation.post,costing.cogs_adjustment.post,landed_cost.direct_post
# Contract gates
python3 -m app.contracts.cli generate --check && ./contracts/lint.sh
python3 -m pytest app/tests/contracts -q -o addopts=''
python3 tools/contract_runtime_diff.py   # expected ok:true (mounted_not_declared=[]; 11 contract-only x-skeleton rows remain)
```
See [phase0/BASELINE.md](phase0/BASELINE.md) and [phase0/KILL-SWITCHES.md](phase0/KILL-SWITCHES.md) for exact commands and limitations.
