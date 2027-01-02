# SCM supplier integrations with JLCPCB first

**SI1 and SI2 · SCM REST, supplier and carrier workers · Local implementation**

[Operations, configuration and recovery](../deployment/SUPPLIER-INTEGRATIONS.md) describe the delivered release. The design below records intended capabilities and follow-on work. The acceptance table and execution record distinguish tested behavior from external gates.

The first milestone is a working read from JLCPCB through SCM. Add one supplier integration module inside the existing SCM service and implement the JLCPCB adapter alongside it. Keep internal procurement, inventory posting and approvals authoritative. No plugin, MCP tools, agent runtime, new frontend or general-purpose connector designer is required for this release.

**Buyer outcome.** Connect an approved JLCPCB account to an existing vendor, match selected items, monitor availability and private holdings, and prepare a priced PO. After separately enabling order submission, follow each line through supplier fulfillment, shipment tracking, receiving and reconciliation. Show what is ordered, held at the supplier, in transit, counted, posted and available without adding those different quantities together.

## What changes in SCM

| Keep | Add |
| --- | --- |
| Existing company, user, vendor and permission models | Company-scoped supplier account connections, secret references and allowed operations |
| Item master, technical attributes and item-vendor links | External listings, package variants, timestamped offers and separately recorded supplier-held quantities |
| Existing draft PO, internal submission and approval | Selected quote and offer per PO line, separate supplier send and reconciliation records |
| Existing PostgreSQL, RQ worker, audit, request idempotency and OpenAPI generation | Typed supplier routes and jobs, safe network access, provider-specific translation and durable purchase intent |

**Baseline.** Reviewed [SCM 0950566](https://github.com/jokubohv/scm_suite/tree/0950566988c15f6114bccde32c1fe8028d151b0c), migration 0048. The [procurement schema](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/procurement/tables.py) has one vendor relationship per company, item and vendor. The [procurement facade](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/procurement/facade.py) can draft POs. [PO submission](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/procurement/service.py#L1940) can auto-approve. Neither action transmits an order. Recheck current head, role grants and schema before coding. Preserve the design checkout and its unrelated untracked work.

## Architecture and data flow

```mermaid
flowchart LR
  Client[Authorized REST client] --> API[SCM supplier API]
  API --> Service[Supplier integration service]
  Service --> DB[(Connections, offers and order intents)]
  Service --> Domain[Item master and procurement]
  Service --> Adapter[JLCPCB adapter]
  DB --> Worker[SCM worker]
  Worker --> Adapter
  Adapter --> Provider[JLCPCB API]
  Adapter --> Secrets[Scoped secret store]
  Worker --> DB
```

- **SCM owns the business workflow.** The integration service validates the company, vendor, requested capability, permissions, quote freshness, unit conversions and order state. Reuse procurement and item services for business writes. Add narrow facade operations if needed. Run scheduled work and supplier purchase calls outside database transactions. A synchronous lookup uses the existing request transaction as described in the recorded tradeoffs.
- **The adapter owns the supplier protocol.** Keep signing, endpoint paths, pagination, C-codes, provider errors and response conversions in one adapter. Implement only operations confirmed for this account. Normalize identifiers, units, decimal quantities and currency in the adapter response. Keep unknown quantities explicitly unknown.
- **Keep the reusable boundary small.** Begin with a connection test and part lookup. Add account balances, quotes, order submission and order lookup as supported. Advertise capabilities per connection. A later supplier implements the same operations. A later plugin may call the published API. Adding a second supplier in this first design may still require an adapter release.
- **Separate short reads from jobs.** Use bounded direct reads for a single lookup. Use existing workers for larger imports, purchase delivery and scheduled refresh of linked items, external balances and open orders. Persist durable requests before queueing work and recover unqueued requests. Limit each schedule by connection, operation, acceptable data age and supplier quota. Allow manual refresh and pause. Start with polling. Use authenticated webhooks only where documented and supported.

## Proposed API

All new paths below are relative to `/api/v1/supplier-integrations`. These are SCM routes, not asserted JLCPCB endpoint names. Describe them with typed FastAPI models and generated OpenAPI, stable operation IDs, examples, per-route scopes and structured errors. Require the existing `Idempotency-Key` convention on writes, version checks on edits and opaque cursors for paged results.

| Phase | Operation | Expected result |
| --- | --- | --- |
| A | POST /connections | Bind an existing vendor, provider, approved account and opaque secret reference. Starts inactive. |
| A | POST /connections/{id}/test | Run a bounded authenticated read, report identity if available and verified capabilities. Never create an order. |
| A | PATCH /connections/{id} | Enable permitted reads, rotate the credential reference or pause. Ordering stays disabled. |
| A | GET /connections/{id}/parts/{code} | Normalized listing, C-code, manufacturer part, package, unit, price breaks, public availability, currency and observation time when provided. |
| B | GET /connections/{id}/balances | Private holdings by code with reservation and usability details where known. Denied access is distinct from zero. |
| B | POST /connections/{id}/imports/preview and POST /imports/apply | Preview duplicate and missing matches. Apply only selected item, vendor and price changes against a fresh preview. |
| C | POST /connections/{id}/po-drafts | Revalidate the selected offers, then create a single-vendor draft and line bindings atomically. |
| D | POST /orders/preview | Prepare the final supplier request from an approved PO. Return the account, lines, destination, fees, total, expiry and exact review reference. |
| D | POST /orders/confirm | Authorized buyer confirms that review. Queue a durable purchase intent once. |
| D | GET /orders/{id} | Return local delivery state, supplier batch reference, latest outcomes and recovery instructions. |
| E | POST /connections/{id}/syncs and GET /syncs/{id} | Refresh authorized linked records on demand. Return per-source freshness, changes, conflicts and retry state. Use the same job for scheduled runs. |
| E | GET /orders/{id}/fulfillment | Show supplier lines, package allocations, carrier events, ETA, external custody, expected inbound quantities, linked receipts, posting status and unresolved differences. |

Continue using existing `/api/v1/purchase-orders/{id}/submit` and approval operations for internal decisions. Existing vendor and PO clients need no supplier configuration.

## Data rules and worked example

1. **Connection.** Bind a tenant-local vendor to an account and environment. Store an opaque secret handle, credential generation, enabled operations, connection version and last successful test. Allow multiple accounts per vendor. Never accept arbitrary base URLs or expose credentials in SCM responses.
2. **Offer.** Identify by connection, supplier SKU and package variant. Keep source unit, pack quantity, minimum, order increment, decimal price tiers, currency, availability and timestamps. Match many offers to an existing item-vendor link without overwriting the preferred SKU. Keep price observations separate from approved purchasing prices.
3. **External custody.** Public stock means available to buy. A private balance describes stock held for that customer. Neither creates a warehouse receipt. JLCPCB [restricts preordered parts to its assembly service](https://jlcpcb.com/help/article/what-is-jlcpcb-parts-pre-order-service). Supplier-held balances are purchasing references only. Local inventory starts with the posted receipt of purchased goods.
4. **Example.** A job at JLCPCB needs 100 pieces. The private account has 30, including 10 reserved elsewhere. If those quantities are verified, 20 are usable and the shortage is 80. A hypothetical order multiple of 50 gives a proposed purchase of 100 and an excess of 20. Public availability only constrains whether the purchase is possible. Never subtract stock twice or assume local stock is available at the assembler.
5. **PO selection.** Pin the offer, quantity conversion, price, currency, expiry and custody mode to each line. Reject ambiguous package matches, incompatible units, unsupported lines or inconsistent vendor and currency. Draft creation cannot send an order. Reprice before confirmation and invalidate stale reviews. Route material changes through procurement approval again.
6. **Order delivery.** Keep one durable intent per PO in v1, with an immutable request digest, buyer, connection revision, attempt history and supplier references. Duplicate confirmation or worker delivery cannot start a second purchase. Recheck PO edits, cancellation and permissions at claim time. If acknowledgment is lost, mark the order unknown and reconcile before any retry. Stop on partial acceptance. Local cancellation does not cancel supplier orders.

## Synchronization, tracking and receiving

**One source for each fact.** Enable sync per connection and capability. Pull supplier facts into SCM and push only explicitly authorized supplier operations. No automatic upload of local item changes, inventory levels or receiving events to JLCPCB. Record source, observation time, last successful refresh and any manual override. Display unavailable or stale data explicitly.

| Record | Automatic behavior once enabled | Decision held by SCM |
| --- | --- | --- |
| Linked item and offer | Refresh supplier SKU, description, specifications, availability, price tiers, lead time and pack details when provided. | Review new items, conflicting identity, package, unit and technical changes. Preserve local SKU, approved costs and user edits. |
| JLCPCB private component library | Reconcile balances by account and C-code. Show reserved or usable quantities only when supported. | Keep separate from public listings and local stock. Require source evidence before attributing a balance change to a particular PO or build. |
| Supplier order | Refresh reference, supplier status, accepted or rejected quantities and production progress where supported. | Preserve internal approval, local cancellation and receipt history. Flag conflicting or unrecognized updates. |
| Shipment | Import verified package IDs, line quantities, carrier, tracking number, ETA, shipment events and delivery evidence where supplied. | Missing fields remain unknown. Support manual tracking entry or a separate carrier integration for missing events. |
| Warehouse receiving | Prepare the expected inbound shipment for matching physical goods. Pre-fill item and PO references, expected quantities and destination. | Authorized staff confirm actual quantities, condition, warehouse, bin and required lot or serial data. Only a posted receipt updates on-hand and PO quantities. |

### Two fulfillment paths

1. **Parts held by JLCPCB.** Track the component batch and [private library](https://api.jlcpcb.com/docs/api-list). A [component preorder](https://jlcpcb.com/help/article/how-to-build-your-own-parts-library-in-jlcpcb) is for assembly there. A supplier shipment to JLCPCB is not an inbound delivery to our warehouse. A reliable account credit can reconcile a supplier-held quantity. Without linked transaction details leave the PO match unresolved. Do not post a local item receipt, infer component consumption or close a PO from a balance delta. Close a fully reconciled component order separately from warehouse receiving.
2. **Physical goods shipped to us.** Link the finished board or other deliverable to its own SCM item and eligible PO line. A component order must never manufacture a finished-board receipt. For orders placed outside SCM, require an explicit match to a verified provider order, account and destination before importing tracking. Creating a board fabrication or assembly order remains separate scope. Confirm the actual logistics fields and permissions for each order type. [JLCPCB shipment tracking](https://jlcpcb.com/help/article/shipment-tracking) in the customer portal does not establish API access to every carrier scan.

### Data flow and safeguards

- Maintain provider order and line IDs, shipment and package identities, per-line quantity allocations, normalized events and links to SCM inbound and receipt lines. One PO can have several packages and a package can contain several lines. Keep package tracking at package level. Never assume a tracking number uniquely identifies a PO or distribute a shipment quantity across lines without evidence.
- Use a checkpoint per tenant, connection, operation and filter. Commit updates and the cursor together. Deduplicate by provider event ID or stable source revision. Treat snapshots as replacements, never cumulative receipts. Handle late events, carrier corrections, duplicate notifications and missing pages without regressing confirmed warehouse facts. Alert on overdue shipments, stale feeds, rejected lines, mismatches and delivery without a confirmed count.
- Reuse the [WMS inbound and receiving service](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/wms/service.py#L1000) when enabled. Keep supplier tracking updates in the integration record. Add a narrow WMS update operation if expected details must change. For locations without WMS use the standard PO receipt workflow. Never post the same physical delivery through both paths.
- **Receiving constraint addressed in SI1.** [WMS completion](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/wms/service.py#L1244) marks the inbound header received even when receipt posting is deferred. The header alone cannot establish full receipt. SI1 reconciles line quantities, partial completion and reversal for manually entered packages. Show expected, counted, posted, held for inspection, damaged, short and outstanding quantities independently. Prevent new receipts for already-counted goods awaiting posting.
- [Procurement posting](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/procurement/service.py#L2617) owns the ledger movement and PO quantity update. Compute remaining PO quantity from ordered less cancelled and net posted receipts in the same unit. Reversals reopen the appropriate balance. Apply existing inventory status and quality rules for availability. Retain a record of returns and require an explicit replacement decision. No supplier sync job can post, reverse or release goods.

**Acceptance example.** Order 100 finished boards across packages of 60 and 40. The carrier marks the first delivered. On-hand increases by zero. Staff count 58, flag two missing and defer posting. Show 58 counted, zero posted, two short and 40 in transit. Posting 58 leaves 42 open on the PO. Receiving and posting the second 40 leaves two unresolved. Replaying the tracking feed changes no posted quantities. A separate component preorder updates only the supplier-held view. None of these events should trigger another purchase.

## Authentication, errors and operations

Use tenant-scoped foreign keys and row policies, existing domain permissions and distinct connection administration, supplier read, import and purchase-confirmation scopes. Verify authentication type in the REST service. Require an authorized user session for account administration and final confirmation. The current [MCP fallback](https://github.com/jokubohv/scm_suite/blob/0950566/app/api/routers/platform/mcp.py#L457) can forward business requests with an API key. Keep these new operations user-session-only initially so that an existing agent key cannot acquire new access. User sessions authorize the schedule. The worker runs under a tenant-specific, revocable read grant limited to the approved connection, filters and operations. The sync job holds no user session, receipt posting or purchasing authority. A separate, explicit warehouse permission is required to prepare inbound records. No gateway changes are needed.

Resolve credentials in an approved secret store under company and environment restrictions. Authorize handles server-side. Restrict external traffic to the provider's reviewed HTTPS destinations. Never send an SCM credential to the supplier. Audit changes, imports and purchase decisions. Log correlation ID, tenant, connection, operation, attempt, latency and safe error code. Exclude keys, signed requests, raw provider payloads and personal addresses.

Report missing permissions, account rejection, unsupported operations, throttling, stale quotes and unknown submission outcomes separately. Pause on revoked credentials. Retry transient reads with bounded backoff and provider limits. Alert the buyer on an uncertain purchase. Record the last successful refresh and never present old quantities as current.

## Implementation sequence and acceptance

| Phase | Exit criterion | Status |
| --- | --- | --- |
| A · Connect and read | A user binds JLCPCB, tests credentials and retrieves one known C-code through SCM REST. Verify against the approved account. No item, PO or inventory changes. | Local pass with simulated supplier. Account entitlement and live read pending. |
| B · Match and import | Compare public and private quantities, match a package, import selected records twice without duplicates, and show zero ledger change. | Local pass. Existing or new item, reviewed mapping and separate observations. |
| C · Draft and approve | Produce a correctly priced draft with traceable offer selections. Existing approval still works. Zero supplier purchase requests. | Local pass. Stock-only component lines in pieces and verified vendor currency. |
| D · Send and reconcile | Explicit buyer confirmation dispatches once. Exercise lost acknowledgment and partial acceptance against a controlled supplier. Enable live ordering only once provider terms and recovery are verified. | Local pass with simulated supplier. Ambiguous purchases require out-of-band reconciliation. No automatic resubmission or payment. |
| E · Sync and track | On a configured schedule refresh linked items, holdings and open orders. Verify split shipments, duplicate and out-of-order updates, manual fallback and stale data. A confirmed external order may be linked for read-only tracking before live sending is enabled. | Local pass for polling, changed identity, pagination, manual package tracking and supplier status. SI2 adds carrier polling for verified physical packages. Outside order matching and notifications remain deferred. |
| F · Receive and reconcile | Exercise the 100-board example with actual WMS, procurement and ledger paths, deferred posting, reversal and duplicate prevention. Cover non-WMS receipt and external custody separately. Verify lot or serial capture for tracked items. No stock posting from a carrier event. | Local pass. WMS and standard receipts, holds, serials, partial counts, replay and reversal. |

### Initial implementation brief (historical)

- **Entry.** Verify [JLCPCB API access](https://jlcpcb.com/help/article/jlcpcb-online-api-available-now), [supported operations](https://api.jlcpcb.com/docs/api-list), signing requirements, account scopes and a sanitized part response. Confirm the existing secret store or select one before live access. No assumed sandbox, rate limit, ordering permission or client-reference lookup. Missing partner access blocks live proof only.
- **Test first.** Use the existing FastAPI and PostgreSQL harness with two tenants, a controlled supplier endpoint and a known component. Observe the missing REST journey. Assert the second tenant, an API key, a disabled connection and a revoked credential cannot read the account. Check safe logs and unchanged procurement and stock records.
- **Build together.** The SCM service owner defines the typed read contract. The data owner adds only connection storage and role grants for A. The provider owner implements signed read and mapping. Keep shared changes under one integration owner. Defer offer storage, import jobs and order tables to the phases that use them.
- **Verify.** Run the new REST journey, existing procurement and MCP regressions, migration and role checks, OpenAPI drift checks, Ruff and mypy. Record revision, environment, commands, redacted inputs and results. Compare one live read against the supplier account when authorized. Keep simulated and live evidence separate. Complete one independent integrated review after automated checks.
- **Rollout.** Add migrations before enabling routes. Default all connections to disabled. Enable one approved account for reads first. To stop, pause the connection and new job claims, preserve evidence and reconcile outstanding orders before rolling back. No automatic downgrades or purchase replay.

## Local execution SI1

The current instruction authorizes local development and independent review only. Worktree feat/scm-supplier-integrations starts at 0950566, fetched origin/master and local main. The original checkout remains untouched. No plugin, MCP changes, deployment, live supplier credentials, real order, automatic payment or data migration outside isolated databases. No UI specimen applies to this API. Preserve existing drafts, API clients, receipt semantics and ordinary WMS workflows.

**Assumptions checked.** The official [JLCPCB CLI](https://api.jlcpcb.com/docs/cli-ai-skill) package @jlcpcb-api/openapi-cli 0.5.1 contains the signing protocol and operation documents. Its lookup returns componentCode, priceRanges, stockCount and canPresaleNumber. Currency, per-account purchase increments, authorization, fee policy and delivery terms need separate confirmation. A private balance does not prove usable quantity or local receipt. Component batch details show status and lines, not a guaranteed physical shipment or tracking feed. Keep physical package preparation separate. No credential profile supplied here. Live read and real purchase evidence remain external gates separate from local acceptance.

**Local integration gate.** Develop one vertical REST release with parallel independent foundational packets for storage, protocol and the existing warehouse path. Join the connection, import, draft, delivery, sync and fulfillment stages in order. Manager owns routes, domain orchestration, jobs, contracts, documentation and integration. Storage owner controls 0049, table metadata, migrations, manifests and parity checks. Provider owner controls jlcpcb client and its wire tests. Receiving owner controls supplier_receiving, targeted receiving corrections and WMS coverage. No child dispatch. All specialists use inherited settings and repository conventions. Handoff to independent read-only reviewer on the integrated candidate once automated checks pass.

Each packet begins with a failing behavioral test reviewed by the manager. Checkpoint after 20 active minutes, two integrated recovery attempts per outcome before reassessing evidence. Frozen checks use Python 3.12, PostgreSQL 17 in UTC on a private socket, pytest -n0 -o addopts='' against the new migration, supplier adapter, REST and receiving tests and current procurement, WMS inbound, MCP and affected contract checks. Mock the supplier network only for the signed HTTP journey. Preserve the test harness boundary for stock posting and report it. Verify app/contracts/procurement/build_from_app.py --check, app.contracts.cli generate --check and lint, tools/export_runtime_openapi.py --check, Ruff, mypy and git diff --check. Retain commands and evidence at handoff. The local gate proves no account entitlements or live settlement behavior.

## SI1 execution record

Three implementation agents handled the database and read jobs, the JLCPCB wire protocol and physical receiving. The integration owner assembled the REST operations, catalog, approval flow, delivery worker, operational guide and contracts. Independent review covered the integrated application after the automated checks.

### Delivered boundaries

- Four tenant-scoped tables in migration 0049 hold connections, observed offers and balances, purchase intents and sync checkpoints. The migration denies downgrade with supplier history. The existing approval, WMS and posting services retain their responsibilities.
- The 18 operations are listed in the [generated contract](../contracts/openapi/fragments/FS-08.openapi.json). The operator runbook supersedes the proposed paths above. Component orders and physical warehouse POs have separate fulfillment views. Tracking data is entered for a known physical package. Incoming supplier data never posts a warehouse receipt.
- A PostgreSQL worker uses persisted intents and read checkpoints, eliminating a second queue handoff. The worker commits before supplier I/O. Short synchronous reads keep the existing authenticated request and idempotency transaction open for a bounded call of up to 12 seconds. The tradeoff is a database connection held during the read. The request path acquires mutation locks only after supplier reads. Test pool capacity before wider rollout.
- Connection administrators use existing vendor permissions. Buyers also require an explicit platform-side company grant. Trusted operators inject the credential map and address. The probe verifies component lookup only. Confirm company, account, currency, part multiples, fee terms and order rights externally before enabling ordering. The review total covers components only. The address is bound to the approval digest and verified separately by the operator.
- Sync stores the latest observed values, timestamps, run progress and safe errors. Missing holdings remain last-known. No real-time notifications, automatic balance attribution, historical price feed, automatic settlement, administrative clearance of lost purchases or general connector installation. There is no link from a component batch to an unrelated finished-board shipment.

### Evidence

Base `0950566`, integrated candidate `6678b63738e4f967a06e034da3c852d1ffc07d83`. Isolated PostgreSQL 17, UTC, Python 3.12. Baseline procurement, inbound and MCP checks passed (22). The initial supplier REST call returned 404. Subsequent failures reproduced local cancellation after an ambiguous submission, double receipt through another entry point and missing permission metadata. Regression checks passed after correction.

- 176 tests passed on the review candidate in the integrated procurement, WMS, migration and contract run. A separate 13 MCP tests passed. The 0049 migration also ran with real PostgreSQL role and tenant isolation checks. Supplier responses and credentials were synthetic. The split-package test used live local ledger balances in the rollback-isolated database. Counts of 58 and 40 yielded 98 posted, then 40 after reversal. A supplier-held component order could not enter local receiving.
- A separate full ASGI run used committed requests, two concurrent workers synchronized after both selected the same READY intent and a separate database connection observing SENDING at the simulated send. One create request reached the test transport and the intent was acknowledged. The empty worker CLI poll also exited successfully.
- Ruff, mypy, procurement contract drift, aggregate generation drift, runtime OpenAPI drift, contract lint and diff whitespace checks passed. Both specs retained the definitions of all 1,000 existing paths. All 955 previous runtime schemas were unchanged. There are now 1,017 paths and 1,305 operations.
- No live account, payment, supplier order, carrier events, rollout or production data changes were tested. Verify the read-only connection and account terms first. Keep outgoing orders disabled until buyer controls, recovery and price acceptance are verified for that account.

### Independent review and corrections

The independent reviewer requested changes on `6678b63`. All four findings were reproduced first. Consolidated correction `7895acbb773a877045a4c93287c8cf00f59a4c29` addresses the three implementation defects and makes the external accounting boundary explicit.

| Observation before correction | Verified behavior after correction |
| --- | --- |
| Ten supplier-held pieces reduced local demand. | Two warehouse queries exclude supplier-held POs. An ordinary seven-piece PO still contributes seven. |
| Revoking the buyer role after confirmation allowed the worker to purchase. | The worker checks current effective approval permissions before the quote request and again at claim. No purchase was sent after removing the role. |
| Warehouse completion could assign a second vendor to the first vendor's PO. | A conflicting vendor is rejected before reserving or posting. A valid completion uses the locked PO vendor. |
| External batch completion ran into the local receipt close rule. | SI1 initially blocked closure. The confirmed reference-only policy below supersedes that temporary restriction. |

**Confirmed inventory policy.** Supplier balances, including private component listings, are reference data for ordering. No supplier-held inventory asset or separate settlement process is required. A buyer can close a fully matched supplier-only PO after all component lines finish. Closure has no receipt, billing, payment or stock effect. Incomplete orders and unknown submissions still require reconciliation. Physical purchases keep the ordinary PO and warehouse flow. Only a posted purchase receipt adds the quantity received to owned inventory. A delivery scan, supplier completion and payment cannot substitute for that receipt.

The corrected revision passed the expanded 180-test run, a separate replenishment planning regression, all 13 MCP tests and the concurrent-worker scenario. Contract drift, lint, type and whitespace checks passed. This is automated verification following the independent change request. No second reviewer verdict is implied.

### Reproduce the automated checks

Use an isolated PostgreSQL test profile with access to create temporary migration databases. The test harness supplies synthetic provider responses.

```sh
python3 -m pytest -n0 -o addopts='' -q app/tests/unit/procurement app/tests/integration/procurement \
  app/tests/integration/wms/test_supplier_receiving.py app/tests/integration/wms/test_wms_inbound.py \
  app/tests/migrations/test_0049_supplier_integrations.py app/tests/contracts/test_fs08_provider_contract.py \
  app/tests/contracts/test_idempotency_residual_regression.py app/tests/contracts/test_phase1_contract_hardening.py
python3 -m pytest -n0 -o addopts='' -q app/tests/integration/platform_integrations/test_mcp.py
python3 -m pytest -n0 -o addopts='' -q app/tests/integration/replenishment/test_planning_api.py::test_supply_plan_run_suggestions_and_dry_run_conversion
python3 -m app.contracts.procurement.build_from_app --check
python3 -m app.contracts.cli generate --check
python3 -m app.contracts.cli lint
python3 tools/export_runtime_openapi.py --check
ruff check app
mypy app
git diff --check 0950566..HEAD
```

## SI2 · Automatic inbound carrier tracking

**Entry and scope.** Implementation authorized locally on feat/scm-supplier-integrations from `167b3b6`. The 0049 baseline stores carrier and number on verified WMS packages. Implement one vertical phase for automatic inbound polling from UPS, USPS, FedEx and DHL. No UI, new external routes, outbound labels, plugin, remote deployment, live credentials or supplier purchases. Existing package and receipt workflows remain available. Gated by tenant configuration and a dedicated polling worker. Carrier delivery cannot count stock, create a receipt or edit a PO. No inference of carrier or tracking number from a JLCPCB component batch.

**Assumptions.** Check [USPS Tracking 3.2](https://developers.usps.com/trackingv3r2), [UPS Tracking](https://developer.ups.com/tag/Tracking?loc=en_US), [FedEx Basic Integrated Visibility](https://developer.fedex.com/api/en-us/catalog/track/v1/docs.html) and [DHL Unified](https://developer.dhl.com/api-reference/shipment-tracking) before implementing each adapter. Verify fixed hosts, auth and payload shape. Access, tracking rights, production quotas, data-use terms and live events need account-specific verification. Polling avoids public callback endpoints. Each company explicitly enables only its approved carriers.

**Authentication and errors.** Restrict to approved per-tenant profiles and fixed HTTPS hosts. Authenticate in the worker. Only users with PO and receipt read access get carrier observations via the fulfillment response. Do not retain personal delivery data, raw responses or credential material. A durable lease, bounded retry delays and a safe error code protect the previous observation on failure. Recheck shipment, company and identity after I/O. Deduplicate scans and ignore older updates. Keep WMS and carrier status distinct.

**Dispatch and integration.** Manager owns the common HTTP transport, provider interface, worker, fulfillment read model, contracts, end-to-end gate and runbook. Parallel specialists own additive 0050 storage and schema manifests, USPS/UPS mapping and FedEx/DHL mapping respectively. No child assignments. Use existing PostgreSQL, FastAPI, httpx and pytest conventions. Each specialist validates its source assumptions and submits a failing regression first. Identity is company plus inbound shipment ID. Store a fingerprint of the carrier and number to isolate changed mappings. Use one bounded latest snapshot per package with dated status, ETA, safe recent events and retry metadata.

**Acceptance.** Baseline supplier receiving, then new tests before implementation. Exercise package creation → scheduled polling → signed-in fulfillment → real count and posting. Test missing credentials, cross-company access, replay, stale results, terminal delivery and a failed poll. Use controlled HTTP only. No increase in stock on carrier delivery. Run PostgreSQL 17 in UTC and Python 3.12, pytest -n0 -o addopts='' on the affected WMS, tracking, migration, supplier and API contract suites. Verify the three SI1 schema drift commands, contract lint, Ruff, mypy and git diff --check. Two attempts per integrated outcome before reassessing. One independent read-only review of the green integrated candidate, test-first correction and affected gate rerun. Retain SI2 evidence in the local execution directory. Checkpoint after 20 active minutes.

### SI2 local execution record

The [carrier runbook](../deployment/SUPPLIER-INTEGRATIONS.md#automatic-carrier-tracking-for-inbound-packages) defines configuration, defaults, permission requirements and recovery. The company opts in separately to each provider. Operators supply the parcel number when registering the package. Automatic tracking starts from the known label. Accounts and lookups are independent of the JLCPCB credential and buyer grant. Carrier updates never manufacture receipt or settlement evidence.

| Packet | Integrated result |
| --- | --- |
| Tenant storage | `33e3a2d` adds the 0050 table, a composite WMS foreign key, row policies, lease index and migration checks. |
| Provider boundary | `e383a1d`, `22f4442`, `408275a` and `5224980` add bounded HTTP, per-client OAuth reuse and four validated request and response mappings. |
| Warehouse workflow | `013f33d` adds an independent process, per-company pacing and separated package and line observations. |
| Client compatibility | `c4e9ba1` publishes additive fields on Package and FulfillmentLine and adds CarrierObservation and CarrierScan. All 1,017 paths are retained. |

The isolated PostgreSQL 17 UTC and Python 3.12 baseline passed nine receiving tests. Failing checks first demonstrated the missing migration, missing worker, missing adapters and an old label preventing later refresh. The integrated candidate `c4e9ba109e578c00e3667e630b175dc54ffe090b` passed 171 procurement, receiving, carrier and migration tests plus 31 contract tests. A separate schema parity check verified row policies and application-role isolation. The empty carrier worker CLI poll exited successfully. Contract lint, drift, Ruff, mypy and whitespace checks passed.

Using signed REST requests, the test entered a physical USPS shipment, simulated a 429 and an older scan, and observed a delivery of 60 expected units. The local balance stayed zero until a worker counted and posted 58 units. Other checks covered cancellation during a request, a changed label, expiry and a polling lease. Carrier HTTPS used synthetic credentials and controlled responses. Production permissions, quotas and permitted data retention remain unverified for all four accounts. No production service, callback or paid shipment was configured.

Reproduce in the same isolated database profile as SI1. Use the three schema drift commands, lint, type and diff checks listed under SI1 and run the following.

```sh
python3 -m pytest -n0 -o addopts='' -q app/tests/unit/procurement app/tests/integration/procurement \
  app/tests/integration/wms/test_supplier_receiving.py app/tests/integration/wms/test_wms_inbound.py \
  app/tests/integration/wms/test_carrier_tracking.py app/tests/migrations/test_0050_carrier_tracking.py \
  app/tests/migrations/test_0049_supplier_integrations.py
python3 -m pytest -n0 -o addopts='' -q app/tests/contracts/test_fs08_provider_contract.py \
  app/tests/contracts/test_idempotency_residual_regression.py app/tests/contracts/test_phase1_contract_hardening.py
```

### Review disposition

The independent reviewer requested changes on `c4e9ba1`. Three failing PostgreSQL regressions reproduced the findings. Consolidated correction `a5f4932565f671a9a79b7b1c32430a49da0b4808` preserves the latest dated event time across undated responses, recognizes a changed label after a previous delivery and prevents expired terminal observations from putting goods back in transit. Warehouse confirmation remains authoritative. The four tracking journeys passed after correction.

The corrected candidate passed 172 application and migration tests plus 31 contract tests. Both generated API specifications are current, with no lint warnings, type errors or whitespace failures. The final check is automated verification of the corrections, with no second review. SI2 is complete locally. Carrier setup, live authorized parcel verification, production deployment, notifications and external settlement remain outside this run.

### Reference-only inventory policy verification

The later owner clarification supersedes the SI1 settlement hold. The initial REST regressions detected the obsolete closure block, a misleading fully billed flag and repeat polling after closure. A simulated purchase of ten supplier-only components now closes on an authorized request after full reconciliation. It leaves zero receipts, vendor bills, inventory transactions, balances and finance journal intents. A later refresh reads the private balance without reopening the closed order. A batch with unfinished lines stays open. The physical PO tests still verify partial posting, deferred counts, billing and reversals. No live supplier requests were made.

On the isolated PostgreSQL 17 database, 176 tests passed. Ruff and mypy passed. The response shape and database schema are unchanged.

```sh
python3 -m pytest -n0 -o addopts='' -q app/tests/integration/procurement app/tests/unit/procurement \
  app/tests/integration/wms/test_supplier_receiving.py app/tests/integration/wms/test_carrier_tracking.py \
  app/tests/integration/wms/test_wms_inbound.py app/tests/invariants/test_po_open_qty.py app/tests/invariants/test_receipt_bill_match.py
```
