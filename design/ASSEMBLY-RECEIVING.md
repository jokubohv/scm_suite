# Supplier items and assembly receiving

R2 · SCM API implemented locally · Review findings addressed · Local acceptance passed · No deployment

The R1 decisions below describe the design baseline. See [the operating guide](../deployment/ASSEMBLY-RECEIVING.md) for the implemented contract and limits, and the qualification journal below for local evidence.

Baseline reviewed at `feat/scm-supplier-integrations` / `b02a7c797a7cb43303a4e11ef745741cfce682aa`. The original review used source and contracts. The R2 journal records subsequent local PostgreSQL results. Keep the separate design checkout intact. The delivery target is the existing FastAPI modular monolith, PostgreSQL and v1 contracts. No plugin, additional supplier connector, account settlement, new storefront or live orders in scope.

## Outcome and decisions

A buyer adopts a listing once. Engineering sets requirements once per item. Approval freezes what was ordered. Receiving records what arrived against that version. Quality decides where required. Only a posted physical receipt increases purchased stock. A carrier scan, supplier balance, catalog link, approval or completed warehouse count contributes zero.

For example, order three AX4 servers, receive two and leave one open. Record each chassis and its installed parts. A missing certificate keeps this receipt pending. After acceptance post two chassis, zero additional CPUs and zero additional RAM. A retry returns the same result. A separate arrival can use the remaining line quantity.

| Business case | Source of quantity | Rule |
| --- | --- | --- |
| Supplier-held components, including current JLCPCB preorders | Supplier observation only | No local packages, receipts, inventory, payable settlement or manufacturing consumption from that balance. A matched batch can close using existing rules. |
| Buy a finished assembly, including a board assembled entirely from supplier materials | Physical PO and procurement T-01 | Receive only the finished SKU. A BOM is optional unless the item policy requires it. Installed parts describe the unit. |
| Buy components for our own build | Component PO receipts, then manufacturing build | Receive parts separately. The build consumes owned parts and produces output. |
| Contract operation using our components | Existing outsourced operation and manufacturing build | Order the service. Accept output through the operation once. Never post a second finished goods receipt. Require a real charge item and operation link. No route selection based on item type or supplier name alone. |

The latter two flows retain their separate posting owners. Before enabling a controlled outsourced operation, provide equivalent evidence against the operation, verify component custody, charge linkage and manufacturing output dimensions. Block unsupported combinations explicitly. Never infer that an outsourced item import authorizes a production operation.

## Assumptions checked against source

| Evidence | Finding and consequence |
| --- | --- |
| [Supplier selection](../app/modules/procurement/supplier_catalog.py#L97), [operations](../deployment/SUPPLIER-INTEGRATIONS.md) | Today preview/apply matches an existing item or creates INVENTORY, links item-vendor and saves an offer. Keep existing payloads, each-unit checks, stale-preview rejection and ownership boundaries. JLCPCB currently provides component preorders only. The finished-server example assumes a separate local PO. |
| [Item types](../app/modules/item_master/taxonomy.py#L33), [assembly identity](../app/modules/manufacturing/tables.py#L169), [operation](../app/modules/manufacturing/service.py#L3303) | Item ID and assembly ID differ. One assembly definition per tenant/item. ASSEMBLY and OUTSOURCED are stockable BOM types. The operation checks is_outsourced and posts a build. Audit the PO fallback that passes an assembly ID as an item ID. Use explicit validated charge items even on consolidated orders. |
| [Numbering](../app/modules/traceability_numbered/service.py#L144), [WMS](../app/modules/wms/service.py#L1312), [build posting](../app/modules/manufacturing/service.py#L2889) | Number registration checks the type flag. Serial and lot requirements currently derive from SERIALIZED and LOT_NUMBERED. Checking a box on ASSEMBLY cannot satisfy these rules. Build records carry tracking fields but the output movement shown here omits them. Prove downstream movement and reversal before enabling tracked output. |
| [Libraries](ATTRIBUTE-LIBRARIES.md), [resolver](../app/modules/manufacturing/library_items.py#L122), [compatibility](../app/modules/manufacturing/service.py#L3837) | Effective typed fields follow primary category ancestry and type, across installations. Library requirements describe catalog completeness. They do not specify which values must be measured on arrival. The rules engine has manufacturing contexts, no purchased receipt context. |
| [Approval](../app/modules/procurement/service.py#L1957), [receipts](../app/modules/procurement/service.py#L2440), [warehouse](../app/modules/wms/service.py#L1333) | Submission can auto-approve. WMS counts call procurement, skip zero counts, may defer posting and can generate putaway immediately. Direct receipts can omit a PO line. Today there is no common policy gate. Receipt PATCH is header-only in the service even though the input schema advertises lines. Do not depend on it to correct counts. |
| [Receipt event](../app/modules/procurement/service.py#L2812), [ledger event](../app/modules/inventory_ledger/service.py#L1067), [quality job](../app/core/jobs/handlers.py#L937) | The job requires top-level item and location. Procurement nests items in lines and ledger emits totals. Neither event shape proves inspection coverage. Trigger evaluation after posting is also too late for mandatory acceptance. |
| [Inspection](../app/modules/quality/service.py#L1038), [artifacts](../app/api/routers/platform/artifacts.py#L1) | Reuse existing specs, plans, results and dispositions. A passed inspection alone cannot prove all required checks. An issued SCM COA differs from an incoming supplier certificate. Registration may only store metadata. An attachment ID alone cannot establish authenticity or content availability. |

## Proposed model and ownership

Follow [architecture §1](ARCHITECTURE.md), [receipt schema](DATA-MODEL.md) and [supplier design](SCM-SUPPLIER-INTEGRATIONS.md). Use existing contracts and typed ports wired at composition. Procurement must not import manufacturing or quality internals. Extract the current supplier item creation path behind a contract first and prove legacy behavior unchanged. No circular imports or parallel stock ledger.

| Owner and proposed change | Identity, relationships and invariants |
| --- | --- |
| Item master and traceability | Preserve type codes. Add an optional assembly tracking mode on the inventory extension, limited to none, serial, lot or both. One effective resolver retains existing type defaults. Registration, validation, WMS, ledger ingress and downstream consumers use it. Reject a mode change with history, on-hand or open documents until a separate conversion is supported. Require active same-item lots and distinct serials of quantity one. Combined tracking requires an unambiguous serial-to-lot association. |
| Manufacturing | Import creates the item and, when requested, its unique assembly definition in one transaction. Set STANDARD or OUTSOURCED and the matching flag. Reuse the BOM, dated revision, component lines, approved alternatives, technical definitions and rule sets. No inference from supplier strings. A draft can lack engineering data. Block controlled approval until complete. |
| Procurement receiving policy | Proposed append-only `receiving_requirement_revision` per item with revision, lifecycle, actor and effective time. One current published revision per item. Typed fields name required evidence, capture scope, expected values and units, permitted ranges, compatible configuration, inspection plan, certificate types and tracking policy. Resolve library fields first. Explicit item selections can strengthen defaults. Conflicts or incompatible units block publication. Keep quality test limits on the quality spec. |
| Procurement purchase commitment | Proposed immutable `po_line_receiving_snapshot` per line and approval revision. Pin exact policy, item/type, library revisions, resolved specs, BOM components, rules, inspection criteria, tracking, tolerances and source IDs. Freeze mutable inputs as validated versioned content with a digest. Record an explicit uncontrolled decision for new ordinary lines. No retroactive recomputation on library or catalog edits. |
| Procurement receiving evidence | Proposed `receipt_check` per receipt line, optional receipt detail and frozen requirement key, with attempt history, observed value, unit, source, capture time, actor, disposition and evidence links. One current decision per key and scope. Reuse receipt detail for stock dimensions. Keep receipt-level documents referenced by covered checks. Use a separate operation reference for outsourced checks with exactly one valid parent. |
| Traceability | Proposed installed component observations tied to the parent serial, source check, slot, component item and optional observed serial or lot. Preserve supplier identifier namespace and quantity. Unique active slot positions per parent and unique active serialized child assignment. No cycles, duplicate ownership, stock issue or component valuation. Corrections and reversals end an association with history preserved. |
| Quality and platform | Link a required inspection to a stable check identity. Reuse versioned quality specs, recorded measurements, inspection results and append-only document provenance. Link tenant-owned supplier document metadata, issuer, validity, digest and reviewer evidence. Require verified accessible content or reviewed external evidence under the configured policy. Block an unsupported upload requirement. |

All keys and references include tenant scope. Enforce composite FKs, row policies, natural uniqueness, version checks and indexed access by item, PO line, pending receipt and parent serial. Use owner-controlled links for cross-module facts. Keep quantities and measurements decimal with original units and precision. Unknown differs from zero or pass. Preserve UTC instants and site dates for expiry. Quantity overage follows the existing PO limit, separate from technical acceptance ranges. Reject incompatible or ambiguous conversions. No inferred manufacturing configuration from a matching catalog number.

## Data flow and proposed v1 contract

1. **Adopt a listing.** Extend supplier imports preview/apply with an explicit link or create choice, requested item type, category, SKU and supported tracking. Preserve the old item_id and new_item_number requests and INVENTORY default. Return allowed choices, missing setup and fulfillment limitations. Include choice, normalized inputs, actor, connection, source observations and relevant versions in the preview. Recheck at apply. Create master, assembly if applicable, vendor link and offer atomically. Linking leaves existing classification and specifications intact. No PO or stock side effect.
2. **Configure once.** Add item receiving requirements read, preview and publish operations. Show inherited fields, source, proposed overrides, sample scope, hard failures and affected future orders. Require a specific effective BOM revision for structural checks, parent serial for per-unit installed genealogy and a quality plan for mandatory inspection. Fail closed if dependent features are disabled. Show missing setup on a created draft. Existing non-controlled catalog items retain their behavior.
3. **Approve a physical order.** Preview effective requirements on the PO line. Revalidate under lock on explicit approval and auto-approval, including applicable release paths. Compare with reviewed inputs and require fresh review on change. Persist snapshots with approval. Controlled changes require a new approved version for the remainder. Keep earlier receipts immutable. Previously approved orders stay legacy unless explicitly amended. Distinguish legacy by migration cutoff or explicit marker, never by assuming a missing new snapshot is safe.
4. **Count.** Route the WMS package and direct PO paths through the same procurement checks. Match vendor, PO line, item, unit, location, ownership, bin, status and details. Preserve original WMS line identity across skipped lines. Require a PO line for controlled purchases. Reject standalone, wrong package, held-stock and generic ledger shortcuts for these purchases. Reserve pending quantities under PO locks including other drafts. Short shipments leave the balance open. For controlled counts create a deferred receipt, return its ID and suppress putaway until posting. Warehouse completion describes counting only.
5. **Check evidence.** Read the frozen checklist on the receipt. Save observed specs, installed positions and reviewed certificates by scope. Compare actual parts with the pinned configuration and use the same compatibility evaluator with a defined receipt context. Never validate only expected parts. Create required incoming inspections synchronously through a quality port. Reuse decisions on retries. Deduplicate optional trigger processing against the same source and plan. A failed or missing hard check prevents posting. Permit reinspection with history. Never waive identity, duplicate serials or custody. Any allowed waiver needs quality authority, reason and an audit record.
6. **Post once.** Under the existing receipt and PO locks, recheck quantities, evidence versions, active authorization, inspection coverage and serial conflicts. Post only accepted quantities via procurement and ledger. Keep T-01, PO totals, costing, genealogy, audit and outbox atomic. Generate eligible putaway once from posted status. No split posting within one receipt in R1. Separate receipt batches can pass independently. Track physical discrepancies in the pending work queue outside available and owned balances.
7. **Recover.** Provide an audited void and recount for unposted controlled receipts. Release pending reservations, reconcile the WMS order and package, retain evidence and supersede affected checks. A rejected unit can be excluded from a replacement count and documented for return before stock recognition. After posting use the existing dependent-document restrictions and T-02 reversal or normal vendor return. Reverse associated tasks and end active links exactly once. A stale or delayed event cannot reopen a reversed unit.

Expose read-only snapshot and pending-check views, versioned evidence submission, inspection association, void/recount and existing post/reverse results under the owning v1 resources. Retain current routes and existing response fields. Propose new endpoints only after DTO and permission review. Publish updated runtime OpenAPI, module contracts, scoped errors, pagination, replay examples, setup, recovery and migration notes with implementation. Current change is documentation and prototype only. No API changes shipped.

## Authentication and authorization

Use current tenant-bound sessions and existing supplier restrictions. Enforce vendor write plus items.create for creation, manufacturing.write for assembly creation and manufacturing.compat.manage for technical setup. Give policy publication its own scoped grant. Provide minimal authorized receiving projections without granting library administration. Separate PO approval, wms.receive, procurement.receipt.write, procurement.receipt.post, procurement.receipt.reverse, inspection decisions, attachment access and waiver authority. No implicit permission escalation from scanning, linking or starting a job. Recheck current grants before replay. Gate direct transaction posting and reversal at public entry points for controlled documents. Never trust a source label or client-supplied disposition.

## Error handling and logging

Return stable codes, field paths, permitted expected and observed data, correction steps, correlation ID and retryability. Distinguish stale preview or version, missing setup, wrong custody, duplicate serial, missing document, failed tolerance and pending inspection. Use Idempotency-Key and canonical request hashes for mutations. On timeout retrieve the authoritative record before retrying the identical command. Roll back partial writes. Keep actor, tenant, source and revision in audit history. Redact credentials, document contents, raw serial lists and supplier payloads from logs. Monitor blocked receipts by cause and age, duplicate prevention and failed putaway dispatch.

## Delivery sequence and gates

One manager owns this plan and integrates disjoint assignments. The user authorized local API implementation. Verify the target revision, migration head, generated contracts and existing branch changes at entry. Replan affected assumptions if upstream moved.

| Order | Owner and exclusive work | Exit evidence |
| --- | --- | --- |
| 1 · implemented | Acceptance owner writes tests first. Procurement owner isolates import creation and approval/post boundaries. Schema owner adds policy revisions and snapshots. | Ordinary and held flows unchanged. Two approval paths pin identical decisions. Concurrent edits rejected. |
| 2 · implemented | Traceability owner resolves tracking across registration and movement. Manufacturing owner provides scoped BOM, rules and specs. | Tracked assembly can move, be traced and reversed. Prove actual ledger detail, including serialized build output, before enabling that route. |
| 3 · implemented | Procurement owner enforces receipts. WMS owner handles counts, pending work, recount and putaway. Quality owner links inspection and verified documents. | Same gate on direct, WMS, deferred and replay paths. Missing checks, duplicate IDs, bypass attempts and failed writes create no unintended stock. |
| 4 · implemented | Supplier owner adds the five import paths. Manufacturing owner verifies operation-only receipt. API owner regenerates schemas and operating guides. | All choices authorized and atomic. No supplier custody change. No double posting across finished purchase and service operation. |
| 5 · verified locally | Manager integrates, then one independent read-only reviewer evaluates the exact green candidate. | Repeatable end-to-end proof, migration and rollback rehearsal, consolidated findings addressed, remaining gaps explicit. |

### First implementation slice and verification

Use an isolated migrated PostgreSQL database and the repository HTTP harness with real tenant permissions, posting and balances. Simulate only external suppliers. Freeze this first slice before changes. Write the new journey in `app/tests/integration/procurement/test_receiving_requirements.py` first. Approve one controlled line through each approval path, publish v2, assert both existing lines still show v1 and a later order shows v2. A competing revision must conflict. The expected initial failure is missing policy or snapshot behavior. Establish the ordinary and supplier-held baselines before extracting the item creation adapter. Verify the refactor separately before changing behavior.

```sh
python3 -m pytest -n0 -o addopts='' -q app/tests/integration/procurement/test_receiving_requirements.py
python3 -m pytest -n0 -o addopts='' -q app/tests/integration/procurement/test_p2p_flow.py app/tests/integration/procurement/test_supplier_api.py app/tests/integration/wms/test_supplier_receiving.py app/tests/integration/wms/test_wms_inbound.py
python3 -m app.contracts.procurement.build_from_app --check
python3 -m app.contracts.cli generate --check
python3 -m app.contracts.cli lint
```

Add the additive migration upgrade test for the actual revision once allocated. Verify tenant isolation, rollback and legacy open orders. Review test effort after 30 minutes. For outcome R1, allow two focused correction rounds per packet and two integrated corrections across three qualification runs, including review fixes. No live attempts. See the R2 journal for actual attempts. Record candidate, environment, fixtures, commands, red/green results, balances, audit and contract evidence per run. Stop on exhausted bounds and document the cause before replanning.

Later slices extend the same journey with two serials, one mismatch, corrected evidence, one missing certificate, quality acceptance, simultaneous retry, putaway, a subsequent partial delivery and reversal. Verify remaining PO quantity, exact serial history and zero child stock. Include lot-only and combined mode, denied cross-tenant references, failure between master and assembly creation, no privilege escalation, supplier reference exclusion, direct posting bypass and one outsourced build with real movements. Reuse existing numbered, quality, compatibility, manufacturing and carrier fixtures. Freeze commands for each slice at entry.

Deploy only after explicit authorization. Expand schema first, deploy compatible readers and all writers with the feature off, verify old payloads, then opt in by tenant. On rollback disable new adoption and approval, preserve pending work and fail closed on protected posting. Drain or repair with a compatible writer. Never drop evidence or permit an older writer to bypass active requirements.

## Design scope and verification log

Desktop buyer, engineering and receiving journeys use the existing SCM Suite shell and Forma data-flow guidance. The proposed handheld count is a separate entry. Sample values illustrate decisions only. Each feature has its own Penpot page and viewer start. Page changes are explicit handoffs. No browser client is shipped on this branch. Source review complete. Implementation tests, migration rehearsal, deployment and live supplier acceptance remain pending.


## Penpot handoff

[Open the editable file](https://penpot.k1hub.com/?screen=workspace&team-id=666b13f0-626b-8097-8009-2b39b07539a0&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-3023597fd005). Use a viewer start below for each feature. Native interactions stay on the same page. Each page uses independent sample records and the sidebar opens example states. Menu links do not carry live state, bypass checks or change the active user's authority in SCM.

| Start here | Task | Handoff |
| --- | --- | --- |
| [Supplier item import](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-3023597fd005&frame-id=50f0cc48-74c8-8067-8009-30235db52eb0&zoom=fit) | Choose Create assembly item and confirm the vendor link. Use Supplier stock for the JLCPCB reference example. | [Walkthrough](penpot/supplier-item-import/handoff.md) |
| [Receiving requirements](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-30239d1eab16&frame-id=50f0cc48-74c8-8067-8009-30239ffb7397&zoom=fit) | Review specifications, tracking and evidence. Publish v2, then check PO-1842 still uses v1. | [Walkthrough](penpot/receiving-requirements/handoff.md) |
| [Assembly receiving](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-3023dfcfa0ed&frame-id=50f0cc48-74c8-8067-8009-3023e29bab76&zoom=fit) | Count two servers, correct a misread CPU label, verify the certificate, accept inspection, post and view the installed parts. | [Walkthrough](penpot/assembly-receiving/handoff.md) |
| [Inspection exception](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-3023dfcfa0ed&frame-id=50f0cc48-74c8-8067-8009-3023e273d433&zoom=fit) | Review a failed reading and void the pending count. | [Walkthrough](penpot/assembly-receiving/handoff.md) |
| [Handheld count](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-3023dfcfa0ed&frame-id=50f0cc48-74c8-8067-8009-3023e268c19e&zoom=fit) | Scan the second chassis. Continue with the desktop checks after saving. | [Walkthrough](penpot/assembly-receiving/handoff.md) |
| [Handheld recovery](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-3023dfcfa0ed&frame-id=50f0cc48-74c8-8067-8009-3023e262eab3&zoom=fit) | Find the original count after a lost acknowledgment. | [Walkthrough](penpot/assembly-receiving/handoff.md) |
| [Resume desktop checks](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-3023dfcfa0ed&frame-id=50f0cc48-74c8-8067-8009-3023e297677b&zoom=fit) | Resume IR-2071 after handheld capture. | [Walkthrough](penpot/assembly-receiving/handoff.md) |

### Design evidence

The saved file contains 14 supplier import boards, 9 requirements boards and 20 receiving boards, including 5 handheld states. All 14 named starts were read back. The handoff checker matched the intended walks. Penpot Play showed all 43 boards across 72 transitions, including cancel, correction, stale data, inspection failure and recovery. All 164 native interactions matched the expected destinations and bounds. Of those, 64 distinct controls were exercised in Play. The remaining 83 sidebar shortcuts and 17 alternate actions were checked structurally. The text bounds check found no overflow in 2,272 text layers. Desktop boards are 1400 × 920 and handheld boards are 390 × 844. Play was checked at fit zoom and representative exports inspected. No live devices, uploads, keyboard input or permission enforcement were tested.

The examples use a single server configuration and fixed sample values. The editable document setting demonstrates the revision workflow. Free-form rule authoring, every possible policy combination, actual supplier submission and interactive role authentication are outside the prototype. Use the current item, engineering, quality and receipt contracts plus the proposed additions above when implementing. Do not hardcode sample readings or infer that a viewer link grants permission.

The three handoff folders contain flow.json, per-board readbacks and handoff.md. Recheck each with the Penpot design skill's handoff checker. Compare any future client with penpot-parity using the same initial records and board IDs.

## R2 implementation authorization

Authorized locally by the user following design. One integrated release phase on b02a7c7, with the five steps above as dependent integration gates. Tracking, supplier mapping, quality and WMS can prepare isolated test-first changes behind frozen interfaces while the manager establishes step 1. Integrate only after the prerequisite gates pass. Manager owns 0051, approval, policy, route registration, generic posting protection, final contracts and regression run. Specialist packets I, Q and W own import and tracking, evidence and inspections, and warehouse and receipt lifecycle respectively. One independent reviewer after automated checks. Opt in explicitly for each item by publication. No published requirements means no new steps for existing users. Test default-off behavior with existing PO, supplier and warehouse suites before and after. No changes to existing orders without explicit reapproval. Local implementation and verification complete. No merge or deployment.

### Local qualification journal

R2 red observations included absent preview and tables, a generic posting bypass, early putaway, installed part conflicts, a stale authorization replay and a mismatched assembly serial. The existing procurement and warehouse baseline passed 27 checks. Specialist verification covered I, Q and W. The manager reopened I for one additional legacy-order correction after discovering that old operations had no charge-line record. A reproducer failed before the fix. Eight assembly tests then passed. Tracked or policy-controlled operation orders alone get the charge-line link. Unlinked orders retain their existing path. Mixed automatic consolidation needs separate orders.

A fresh install and a 0050 upgrade initially disagreed on WMS column order. The original 0024 table definition is now frozen. Both migration checks passed. A saved item value inherited from a computing category changed from SP5 to AM5. Reapproval of a new order failed against the stale policy and a partial receipt on the existing order retained SP5. Model validation passed 52/52. Integrated qualification started with the combined API, baseline, upgrade, contract and authorization checks. No live supplier calls.

Integrated run 1 on `d06c864405c7` had 421 passes and one obsolete 34-table assertion. The new procurement head has 37 tables. Additional manager regression checks demonstrated a pending standalone receipt blocked on first publication, a special order accepting stock without evidence, an adjustment claiming a controlled reversal, and a malformed reversal identifier reaching PostgreSQL. The corrected tests passed. Existing counts follow their original approval, special orders pin policies, and generic reversals respect procurement ownership. Run 2 includes the new regressions.

Run 2 on `203afca61b2b` passed 425 tests and the static, model and generated contract gates. A separate two-session HTTP check sent identical posts while a third transaction held the receipt lock. Both calls returned 200 with the same result, one T-01, one unit on hand and one unit received. Eleven registration tests passed. Supplemental platform coverage found five operations with multiple capability dependencies, including two pre-existing supplier routes. Preserve one route capability and all mandatory linked-resource permissions in the same dependency, before replay, with the same published permission lists. Verify the change through denied requests, platform route coverage, supplier and receipt flows and unchanged OpenAPI before independent review.

The supplemental access gate on `bac9f0115923` passed 65 checks including the five route declarations, denied linked-record access, replay, successful WMS and receipt flows, and current runtime and FS-08 contracts. The app-level empty-body guard initially reported 422 before the missing related grant. The request guard and OpenAPI now share the same scope lookup. The guard regression and three related tests passed on `31c555fdf4a8` with Ruff, mypy and whitespace checks. A repeat of the concurrent HTTP posting drill on a fresh database with an application login and row-level security also returned two identical successes and exactly one inventory movement. The independent reviewer evaluated this local candidate against base b02a7c7.

### Repeatable acceptance

Use the repository test environment and a disposable PostgreSQL database migrated through 0051. Set DATABASE_URL and TEST_DATABASE_URL to its asyncpg URL and INVENTORY_BASELINE_TEST_DSN to its PostgreSQL DSN. Migration tests create separate temporary databases and roles. The following commands assume Bash in the repository root.

```bash
python3 -m ruff check app
python3 -m mypy app
git diff --check
python3 tools/refresh_fk_appendix.py --check
python3 inventory-data-model/validate_model.py
python3 -m app.contracts.item_master.build_from_app --check
python3 -m app.contracts.procurement.build_from_app --check
python3 -m app.contracts.cli generate --check
python3 tools/export_runtime_openapi.py --check
python3 -m app.contracts.cli lint
python3 -m pytest -n0 -o addopts="" -q --tb=short app/tests/unit/procurement app/tests/integration/procurement \
 app/tests/integration/wms/test_{supplier_receiving,wms_inbound,controlled_receiving,carrier_tracking}.py \
 app/tests/integration/manufacturing/test_{assembly_tracking,attribute_libraries,compat_paths,manufacturing_flow,assembly_posting_provenance,library_items}.py \
 app/tests/integration/quality/test_{quality_api,waiver_approval}.py app/tests/integration/traceability/numbered/test_numbered_api.py \
 app/tests/integration/item_master/test_{fs01_guards,item_master_api}.py app/tests/integration/inventory_ledger/test_ledger_api.py \
 app/tests/unit/tools/test_{refresh_fk_appendix,inventory_baseline,inventory_baseline_integration}.py \
 app/tests/migrations/test_phase2_exit_gates.py::test_installed_oracle_and_metadata_reconciliation_on_fresh_head \
 app/tests/migrations/test_0035_fields_fks_identity.py::test_fresh_upgrade_catalog_and_allowed_violating_cases \
 app/tests/migrations/test_0046_0047_chain_manifests.py app/tests/migrations/test_0051_receiving_requirements.py \
 app/seed/tests/test_{permissions_catalogue,loader_idempotent,sqlalchemy_live,cli_sqlalchemy_live}.py \
 app/tests/integration/platform_rbac/test_rbac_api.py::test_permissions_catalogue_counts \
 app/tests/contracts/test_{fs01_provider_contract,fs08_provider_contract,fs09_provider_contract,idempotency_residual_regression,phase1_contract_hardening}.py
python3 -m pytest -n0 -o addopts="" -q app/tests/security/test_route_scope_coverage.py \
  app/tests/unit/platform_security/test_scopes.py app/tests/integration/platform/test_rbac_roles.py::test_permissions_catalogue_counts
python3 -m pytest -n0 -o addopts="" -q app/tests/unit/api/test_body_guard_route_aware.py \
  -k 'required_capability_scopes or linked_order or valid_authorized or without_required_scope or unauthenticated'
```

For the two-session drill, seed a unique procurement world using `seed_procurement_world` with the existing ASGI harness on a disposable database. Commit setup and serve each request in a separate transaction under the application role. Publish a required color check, approve three units, receive one, and submit the correct observation. Hold FOR UPDATE on that receipt in a third transaction. Dispatch two POST requests to the receipt post action with the same actor, body and Idempotency-Key. Release the lock after both requests start. Compare response status and transaction ID, count inventory transactions by source_doc_id and verify the item balance and PO line received quantity.

### Independent review and remediation

The independent reviewer requested changes on `31c555fdf4a8`. Six HTTP regressions reproduced the four findings before correction. Both padded receipt references and references using a different item posted an adjustment. A consigned serial passed an owned count. Switching off numbering allowed a count and a separate posting. A count with two destinations could be reserved with the wrong header. All six passed after one remediation set. Source documents are now checked separately from the item, serial custody is validated under the row lock, the numbered inventory flag is checked at count and posting, and mixed destinations require separate receipts before any quantity is reserved. The final run includes the original integrated gate, the supplemental authorization tests and all six regressions.


### Final local result

Run 3 on `0d919af62a74254e42343feb4434a9749ecbfb750924011a9de62cc3b2a0f794` passed 457 tests with no skips in 169.24 seconds. The digest covers changed implementation, test, schema and generated contract files against b02a7c7 and excludes the evolving journal, handoff boards and deployment guides. The start and finish digests matched. Ruff and mypy passed across the application. All 52 model checks passed, including 87 mapped inventory tables. The fresh head matched the 301-table installed oracle. Contract lint reported 1,312 operations on 1,023 paths, zero errors and zero warnings. The runtime and generated contracts were current. The original 1,305 operations retain their parameter and request-body references and required scope lists. Existing input models gained no mandatory fields. Consumers should tolerate additive response fields.

The final application-role concurrency drill on synthetic data returned two identical 200 responses with one T-01 and the expected PO and balance totals. An attempted downgrade after that posting refused to drop 0051 and retained both evidence and the purchase snapshot. An empty-schema downgrade and reupgrade passed in the migration test. The independent review covered the candidate before the six regressions. The post-review changes were verified by the tests.

The implemented scope is described in [the API guide](../deployment/ASSEMBLY-RECEIVING.md). Changes affect future approvals of explicitly configured items, regardless of supplier. Approval uses the current published policy, with a fresh check of engineering data at approval. There is no separate buyer acknowledgment token. Tracking is fixed at creation. Current evidence is readable, but there is no history browser, original document upload, unpublish command, substitute approval, controlled outsourced-operation acceptance or waiver workflow. Production rollout, live suppliers, physical warehouse devices and client implementation remain outside local verification. No plugin or connector expansion was performed.

### Release handoff

The merge preflight corrected the catalogue validator and the procurement domain count for the new grant. The actual grants and role assignments stayed unchanged. The permissions gate and 21 catalogue and scope tests passed.

The saved three-page Penpot prototype now uses required supplier evidence in v2. The item engineer can remove and restore the test report in the draft, review it and publish. The approved v1 order retains its original terms. The receiver sees the open PO quantity, and Quality reviews the external certificate and digest for both units. The supplier previews clarify when tracking is set and where to receive outsourced work. A fresh readback confirmed all 43 board IDs, 164 interactions, 14 named starts and 60 revised labels. All 15 walkthroughs matched their saved controls. The Play evidence above is from the original walkthrough. The revised prototype preserves those destinations.
