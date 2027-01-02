# Contract changelog

All provided contracts are semver'd; changes are additive within a major version (framework §5).

## FS-09 industry attribute libraries (migration 0048)

- Five additional operations under `/api/v1/manufacturing/attribute-libraries` require
  `manufacturing.compat.manage`. Catalog, effective specifications and revision history are reads.
  Preview is read-only. Apply requires an idempotency key and the current preview token.
- Only installed fields add category and type checks on technical saves and mandatory component
  checks in configuration validation, work order creation or release and direct build creation.
  See [the rollout and compatibility notes](../design/ATTRIBUTE-LIBRARIES.md).
- The aggregate now covers 1,017 paths and 1,305 operations, with 756 keyed operations and 21 exemptions.

## Post-E2E follow-ups — 2026-12-30 (F6 vendor-credit explicit location; migration 0047)

- **FS-08 vendor credits (F6 — additive):** `POST /api/v1/vendor-credits` line input
  (`VendorCreditLineCreate`, inlined in the request `lines` items) gains optional
  `location_id` (UUID|null). `VendorCreditOut.lines` is now declared as
  `list[VendorCreditLineOut] | None` and each credit line output carries optional
  `location_id`, exposed on create, GET detail and post/apply responses. Existing callers that
  omit `location_id` keep the linked return/receipt/PO/bill resolution and the
  non-UNALLOCATED fallback; an explicit line location must be an active, non-UNALLOCATED location
  of the caller's tenant (unknown/cross-tenant 404 `NOT_FOUND`, inactive/UNALLOCATED 422
  `VALIDATION_FAILED`) and wins over linked documents. No paths or operations added/removed and
  no required fields added; paths/operations unchanged at **995 / 1,282**, contract/runtime drift
  0. Regenerated the `procurement` fragment/aggregate and `deployment/runtime.openapi.json`.
- **Migration 0047 (`0047_vendor_credit_location`):** nullable
  `procurement.vendor_credit_line.location_id` with tenant-scoped composite FK
  `fk_location_location_id` to `traceability.location (tenant_id, id)`; guarded upgrade/downgrade.
  Migration head **0047_vendor_credit_location (47 revisions; after 0046_outbox_relay)**.

## Production E2E remediation — 2026-12-29 (migration 0045; approval rounds, defaults, FS-04 availability filter, FS-01 schema fixes)

- **FS-00 provenance links (BUG-029):** document-link writes (`POST /api/v1/document-links`,
  `DELETE /api/v1/document-links/{link_id}` and `/admin` aliases) now require `platform.admin`; reads keep
  `platform.documentlink.read`. The FS-00 spec table row for DELETE is aligned with the mounted runtime
  path `/api/v1/document-links/{link_id}` (previously documented as `{id}`, which generated a
  contract-only skeleton operation). Rebuilt platform fragment: POST operationId is
  `fs00_post_api-v1-document-links` and DELETE is
  `delete_document_link_api_v1_document_links__link_id__delete`; both write rows declare
  `Idempotency-Key` required. No wire path or parameter change; SDK consumers should regenerate for
  the operationId update.
- **FS-04 availability (BUG-023):** `GET /api/v1/inventory/availability` gains optional
  `include_non_available` (boolean, default false). By default availability honours
  `inventory_status.is_available_for_allocation` and the location's `allow_commit_from_non_available`
  (committable statuses only); `include_non_available=true` opts non-available statuses back in.
  Regenerated `inventory_balances`, `FS-04`, aggregate and runtime OpenAPI.
- **FS-01 schema fixes (BUG-037/042):** `POST /api/v1/uom-types` nested `base_uom`/`units` no longer
  require `uom_type_id` (`UomTypeUnitCreate`; the service supplies the new parent type id), and
  `ItemKitMemberCreate.uom_id` is now required in the contract (explicit 422 validation instead of a
  mis-mapped NOT NULL/duplicate error). Regenerated the `item_master` fragment/aggregate/runtime.
- **Migration 0045 (`0045_defaults_approval_rounds`):** partial unique active approval-round index,
  tenant default backfills (cloned 59-job catalogue, 4 default approval definitions, pricing
  base-currency fallback false), and legacy setting normalisation. Totals unchanged at
  **995 paths / 1,282 operations**, 0 skeletons, 0 contract/runtime drift; migration head
  **0045_defaults_approval_rounds (45 revisions)**. Event/HTTP schemas otherwise unchanged.

## Tranche 2 — 2026-12-28 (R-12 If-Match full enforcement, worksheet approval/SoD, D-13 reporting completeness; migration 0044)

- **R-12 If-Match / ETag (optional precondition, 0 required):** optional `If-Match` (integer or quoted/weak
  ETag) is now enforced with atomic version guards on every spec-promised PATCH route across FS-05, FS-07,
  FS-08, FS-09, FS-10, FS-11, FS-12, FS-13 and FS-14 (canonical + aliases), plus FS-04 worksheet refresh,
  reason-code PATCH and bulk worksheet/transfer/transfer-order PATCHes, and all FS-00 admin PATCH routes
  (users, roles, sso-connections, feature-flags/flags, tenant-settings; canonical + runtime aliases).
  Malformed/mismatched body version → 422 `PRECONDITION_INVALID`; stale → 412 `STALE_VERSION` with no
  write/audit/outbox side effect (platform-extras retains 409 `VERSION_CONFLICT`; platform-config retains
  412 `PRECONDITION_FAILED`; item-master retains 422 `VALIDATION_FAILED` for malformed). Declarations:
  `If-Match` operations **39 → 141** (all optional, 0 required), paths with If-Match **38 → 107**.
  All 5 remaining R-12 gap paths are closed (approval-definitions + number-sequences detail GETs,
  item-level and item/location planning-values snapshot GETs, tenant detail top-level `version`):
  gap paths **5 → 0**. GET ops **511 → 517**; schema-declared versioned GET ops **219 → 232** over
  **172** paths; versioned-GET paths without If-Match **126 → 97**; If-Match paths without a versioned
  GET **32** (list-only/action/bulk surfaces documented).
- **Worksheet approval + SoD (FS-04):** `inventory.worksheet.require_approval` (default true) is enforced;
  `POST /api/v1/inventory-worksheets/{id}/submit` creates/reuses an FS-00 `INVENTORY_WORKSHEET` approval
  request linked as `WORKSHEET_APPROVAL_REQUEST`; new `POST /api/v1/inventory-worksheets/{id}/approve`
  and `/reject` (`inventory.worksheet.approve`, HARD SoD pair; reject returns to DRAFT, terminal resubmit
  needs void+recreate; approve supports `auto_post`); new `POST /api/v1/inventory-worksheets/{id}/refresh`
  re-snapshots a DRAFT worksheet (`inventory.worksheet.create`, optional If-Match). When approval is
  required only APPROVED worksheets with an approved linked request may post; setting=false preserves
  direct post. `WorksheetOut.approval_request_id`; `WorksheetLineOut` now exposes `ownership` + `uom_id`
  (populated from the line or item base UoM). New tenants get a default enabled worksheet approval definition
  whose step authorizes role `admin` (the only default role holding `inventory.worksheet.approve`).
  Approve/reject are bound to the authenticated principal: bodies reject `approved_by` (422), so requester≠
  approver HARD SoD and audit attribution cannot be overridden. The pre-existing counts approval endpoint's
  `approved_by` override and the pre-existing count default's `warehouse_operator` step role remain
  documented residual (FS-07 / RESIDUAL-REGISTER §15).
- **D-13 reporting completeness (FS-15, migration 0044):** first reporting-owned table
  `reporting.revenue_transaction` + internal order-boundary feed
  `PUT /api/v1/internal/order-boundary/revenue-transactions` (and unprefixed alias; `platform.internal`,
  atomic replace/upsert). New reports `GET /api/v1/reports/revenue` (V-22 aggregate) and
  `GET /api/v1/reports/revenue-detail` (V-23 per line); V-12 profitability now uses real `revenue_base`
  + `gross_margin`; V-11/V-12/V-15/V-16/V-18 gain LOCATION dimensions (V-11/V-12/V-18 also line
  class/department/subsidiary); LOCATION data scope is enforceable on all views and CLASS/DEPT/SUBI where
  exposed; turnover/profitability/purchase-history/manufacturing-workbench/serial-history `location_id`
  filters work. Reporting grows to **23 views** (18 plain + 5 materialised). Export settings
  `reporting.export_max_rows` (100000) / `reporting.export_page_size` (10000) are honoured for generic and
  summary exports (default = min(page size, max); explicit limit > max → 422 `REPORT_LIMIT_EXCEEDED`;
  non-export queries keep `MAX_PAGE=500`; cap is per page, no cumulative export-count state). Refresh
  privilege (review 23 BLOCKER-1): migration 0044 defines `reporting.refresh_materialized_views(boolean)`
  and `reporting.refresh_profitability_inputs()` as `SECURITY DEFINER` owned by the migration role with
  locked `search_path = reporting, pg_catalog`, `REVOKE ALL ... FROM PUBLIC` + `GRANT EXECUTE ... TO
  platform_app`; the revenue feed calls the V-12 function (never raw `REFRESH`) and a refresh failure
  rolls back the feed savepoint with 500 `REPORT_REFRESH_FAILED`. A production-like non-owner app-login
  test proves direct REFRESH is denied while the feed refreshes V-12 and persists.
- **Write/idempotency matrix:** new required writes are the 3 worksheet routes + 2 revenue-feed routes:
  **765 writes = 745 required / 0 optional / 20 documented exemptions** (was 760/740/20). Route
  classification: **447 auto-wrapped** (193 upgraded optional + 249 previously absent incl. SSO test + 5
  new tranche-2 writes) + **6 manual own-store** + **292 legacy handler-owned** + **20 exempt** = 765;
  **453 routes covered** by R-11/tranche-2 stored-response replay/409 (448 R-11 + 5 new). Legacy
  inventory-ledger replay gap remains the documented accepted residual (RESIDUAL-REGISTER §14).
- **Totals:** **995 paths / 1,282 operations / 1,263 scoped** (was 988/1,271/1,252; 0 skeletons, 0
  contract/runtime drift); 276 deprecated aliases; 20 exemptions unchanged; migration head
  **0044_reporting_completeness** (44 revisions). DTO T0: 1,265 success responses / 836 addl-true;
  651 request bodies / 319 addl-true / 0 loose / 102 wrapped; components 931 / 929 object / 18,553 props /
  783 required / 330 addl-true. Evidence: `verification/evidence/RESIDUALS/api-residuals.json`,
  `contract-runtime-diff.json`, review 23.

## Phase 1 backlog — 2026-12-28 (R-11 full idempotency policy; pre-release header requirement)

- **R-11 full idempotency policy (user-approved 2026-12-28):** every mutating external write
  (POST/PUT/PATCH/DELETE) now declares `Idempotency-Key` as **required** in runtime and contract;
  GET/HEAD reads take no key. Write matrix: **760 writes = 740 required / 0 optional / 20 absent
  (documented exemptions)** (was 292/198/270): all 198 optional declarations (FS-00 5, FS-08 85,
  FS-11 57, FS-13 24, FS-14 27) were upgraded to required, and 250 of the 270 absent writes gained
  the required header (the remaining 20 are documented exemptions). Paths stay **988**;
  operations **1,271**; scoped operations **1,252** unchanged. Exemptions (no header): read-only
  POSTs (`costs/reconcile`, `uom-conversions/resolve`, `coupons/validate`, `prices/resolve`,
  `price-lists/generate`, `numbered-inventory/validate`, `numbered-inventory/fefo-plan`,
  `assemblies/{assembly_id}/explode` + its `{id}` alias, `available-to-build/calculate`),
  auth/session (`login`, `logout`, `refresh`, `select-tenant`, `switch-tenant`, `sso/start`),
  `POST /mcp`, single-use invitation accept, and pre-tenant `bootstrap/tenants|users`.
  `POST /admin/sso-connections/{connection_id}/test` is **required**: it updates the connection
  row plus audit/outbox, so it is not a read-only exemption (review 22 MAJOR-1). Runtime enforcement
  is the shared route-level guard (`app/api/idempotency.py`): replay, 409 conflict, 400 missing key,
  422 invalid key (malformed keys are now rejected uniformly on required routes, including legacy
  handler-owned stores). **This makes previously optional/absent headers required — a pre-release
  client-facing change** (nothing is committed/released yet). Stored-response replay/409 applies to the 448
  routes newly covered by R-11 (442 auto-wrapped + 6 manual); the 292 pre-R-11 handler-owned required
  routes retain their legacy service/state replay semantics — pre-existing inventory-ledger gaps
  (manual draft creates ignore the key, reason-code replay 409, void retry 500, generic posting
  key-only replay without fingerprint conflict) are recorded as accepted residual in
  `RESIDUAL-REGISTER.md` §14 (review 22 MAJOR-2). Evidence:
  `verification/evidence/RESIDUALS/api-residuals.json` (`idempotency.runtime_totals`,
  `exempt_operations`, `runtime_writes_without_header_are_exempt`).

## Phase 1 backlog — 2026-12-28 (R-12 implement-now subset + R-13 T0; additive)

- R-12 implement-now: added 5 additive FS-01 item-master detail GETs
  (`GET /items/{item_id}/barcodes/{barcode_id}`, `/kit-members/{member_id}`,
  `/locations/{location_id}`, `GET /uom-types/{uom_type_id}`, `GET /uoms/{uom_id}`; `items.read`,
  404 when absent, top-level `version` + `ETag`) and declared the existing top-level row `version`
  on `GET /admin/currencies/{code}` / `GET /admin/custom-fields/{field_def_id}` (narrow
  `VersionedPlatformObject`; shared `PlatformObject` unchanged) and
  `GET /price-rules/{price_rule_id}` (top-level `PriceRuleDetailOut.version`; nested
  `price_rule.version` retained). Paths stay **988**; operations **1,266 -> 1,271**; GET operations
  **506 -> 511**; schema-declared versioned GETs **211 -> 219** on **159** paths; If-Match gap paths
  **13 -> 5**; If-Match declarations stay **39 optional / 0 required**; idempotency totals stay
  **292 required / 198 optional / 270 absent** on 760 writes. The remaining 5 gap paths are
  owner-decision (#1 approval-definitions, #4 number-sequences, #10 platform tenants) or
  cross-path covered (#8/#9 planning-values). Evidence:
  `verification/evidence/RESIDUALS/api-residuals.json`; owner-decision paths not implemented.
- R-13 T0 measurement correction (tool only, no runtime change): `tools/api_residual_report.py`
  unwraps nullable `anyOf`/`oneOf` optional request bodies before classifying them. Request bodies
  are now reported as **647** JSON bodies / **647** object-with-properties / **319**
  `additionalProperties: true` / **0** loose (was reported 546 / 292 / 101); the 101 optional
  wrappers are recorded as `optional_wrapped_request_bodies` and the 27 that wrap permissive
  targets as `wrapped_permissive_targets`.

## Phase 1 backlog — 2026-12-28 (plan 1.5.0, corrective)

- FS-10 idempotency enforcement (R-11): the 7 canonical `PATCH`/`DELETE` operations and their 7
  auto-registered `{id}` aliases now require `Idempotency-Key` in runtime and contract (all 63
  FS-10 write operations are required). The FS-10 builder copies the runtime declaration verbatim;
  the route surface and operation count are unchanged (988 paths / 1,266 operations).
- Write-header matrix is now **292 required / 198 optional / 270 absent** on 760 writes (was
  278/198/284). The remaining FS-05 absent write is `POST /api/v1/costs/reconcile`, a read-only
  reconciliation command classified as exempt from write idempotency (not a missing write header).
  Evidence: `verification/evidence/RESIDUALS/api-residuals.json`
  (`idempotency.read_only_command_exemptions`).

## Phase 4 residual sweep — 2026-12-27 (plan 1.5.0, corrective)

- Removed the **11 never-mounted contract-only `x-skeleton` operations** from the contract surface:
  FS-05 `POST /cogs-adjustments/{id}` (read resource declared with POST), FS-05
  `POST /cost-revaluations/approve`, two duplicated-path `cost-revaluations` submit variants, FS-05
  landed-costs duplicated-path submit, FS-04 `POST /inventory-transfers/post|reverse|void` plus two
  duplicated-path submit variants, and `GET /openapi.json`. The source rows in
  `feature-sets/FS-04.md`, `FS-05.md` and `FS-00.md` were corrected to the mounted runtime spellings
  (or removed for the hidden root document route). No mounted operation was removed or changed.
- Contract aggregate and mounted runtime now describe the same surface: **988 paths / 1,266
  operations**, `x-skeleton: 0`, `declared_not_mounted: 0`, `mounted_not_declared: 0`
  (`tools/contract_runtime_diff.py`). `x-counts.skeleton_operations` is 0.
- Additions since the last entry: `GET /api/v1/source-document-types` and
  `GET /api/v1/source-document-types/{code}` (provenance registry read API, both
  `platform.reference.read`) and `GET /api/v1/reports/stock-ledger-summary/export` (reporting
  export; typed reporting read models are generated by the reporting builder).
- Hidden runtime document routes `/openapi.json` and `/api/v1/openapi.json` remain mounted at
  runtime (allowlisted / API-key guarded) but are intentionally absent from the documented
  contract and runtime artifacts.
- Contract builders copy `Idempotency-Key` (and all other parameters) verbatim from the mounted
  runtime instead of fabricating headers; this removed 131 duplicate header parameters and 173
  contract/runtime declaration mismatches (both sides 278 required / 198 optional / 284 absent on
  760 writes). Runtime enforcement of the remaining absent/optional headers is tracked in
  `inventory-data-model/RESIDUAL-REGISTER.md` (R-11).
- `deprecated` is no longer applied to item-master's item-alias domain endpoints
  (`GET /items/resolve/alias`, `GET/POST /items/{item_id}/aliases`); 276 true route aliases remain
  deprecated (271 shadowed + 5 reachable compatibility), with canonical mapping in
  `verification/evidence/RESIDUALS/api-residuals.json`.

## Phase 1 API-contract hardening — 2026-12-23 (plan 1.5.0, additive)

- Replaced the 88 mounted `x-skeleton` operations with implementation-backed fragments derived from
  the mounted routers: FS-01 `item.master` (59 spec ops + 3 mounted additions), FS-15
  `reporting.readmodels` (24 ops) and FS-04 `inventory.balances` (5 balance reads). Operations now
  carry real request/response schemas, runtime `security` (BearerAuth | ApiKeyAuth) and
  `x-required-scopes` resolved from the router.
- FS-01 writes publish their runtime request bodies (31 previously missing); `Idempotency-Key`
  parameters are copied verbatim from runtime; the 26 item-master write headers and ledger write
  headers are now required (matching handler enforcement) and the 24 pre-existing FS-01
  `x-idempotency` hints are preserved. A missing required header returns 400
  `IDEMPOTENCY_KEY_REQUIRED` (mapped from the framework validation error), not a generic 422.
- FS-15: `GET /reports/stock-ledger` declares the single `reporting.cost.view` scope; the report
  catalogue response exposes the export `slug`.
- Remaining `x-skeleton`: 11 unmounted contract-first rows (5 malformed transfer paths, 5
  unimplemented actions, `GET /openapi.json`).
- Added the API-key-only MCP gateway (`GET/POST /api/v1/mcp`) to the platform fragment with
  `x-allowlist: api-key` (no catalogue scope; per-proxied-call tenant scopes remain enforced by the
  runtime). This closes the previous runtime-only gap; `tools/contract_runtime_diff.py` is now ok.
- Aligned `components.schemas.Problem` with the runtime `Problem` shape (`status/code/message`
  required; `title/type/details/correlation_id/trace_id`) and defined the `SuperAdminToken`
  security scheme referenced by the three bootstrap operations.
- Added the runtime default top-level `security` (`BearerAuth | ApiKeyAuth`); public/allowlisted
  platform operations now preserve the runtime explicit `security: []` instead of omitting it.

## 1.5.0 — S0-04 contract-first scaffold (2026-10-23)

- Initial generated skeleton: 16 feature-set OpenAPI fragments, aggregated OpenAPI 3.1 document,
  21 provided-contract registry entries, event JSON-Schema
  stubs with the final outbox envelope, builder extension points under `app/contracts/<dir>/`.
- No contract is frozen yet: freeze points C0–C5 in `design/parallel-plan.json` apply at their
  feature-set gates. Skeleton operations are not a compatibility promise.
