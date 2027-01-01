# SCM supplier integrations with JLCPCB first

**Execution SI1 · REST API only · Local implementation authorized**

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

- **SCM owns the business workflow.** The integration service validates the company, vendor, requested capability, permissions, quote freshness, unit conversions and order state. Reuse procurement and item services for business writes. Add narrow facade operations if needed. No provider network I/O inside a database transaction.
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
3. **External custody.** Public stock means available to buy. A private balance describes stock held for that customer. Neither creates a warehouse receipt. JLCPCB [restricts preordered parts to its assembly service](https://jlcpcb.com/help/article/what-is-jlcpcb-parts-pre-order-service). Confirm how to account for purchases held there before enabling writes.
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

1. **Parts held by JLCPCB.** Track the component batch and [private library](https://api.jlcpcb.com/docs/api-list). A [component preorder](https://jlcpcb.com/help/article/how-to-build-your-own-parts-library-in-jlcpcb) is for assembly there. A supplier shipment to JLCPCB is not an inbound delivery to our warehouse. A reliable account credit can reconcile a supplier-held quantity. Without linked transaction details leave the PO match unresolved. Do not post a local item receipt, infer component consumption or close a PO from a balance delta. Verify external-custody accounting before enabling these purchases.
2. **Physical goods shipped to us.** Link the finished board or other deliverable to its own SCM item and eligible PO line. A component order must never manufacture a finished-board receipt. For orders placed outside SCM, require an explicit match to a verified provider order, account and destination before importing tracking. Creating a board fabrication or assembly order remains separate scope. Confirm the actual logistics fields and permissions for each order type. [JLCPCB shipment tracking](https://jlcpcb.com/help/article/shipment-tracking) in the customer portal does not establish API access to every carrier scan.

### Data flow and safeguards

- Maintain provider order and line IDs, shipment and package identities, per-line quantity allocations, normalized events and links to SCM inbound and receipt lines. One PO can have several packages and a package can contain several lines. Keep package tracking at package level. Never assume a tracking number uniquely identifies a PO or distribute a shipment quantity across lines without evidence.
- Use a checkpoint per tenant, connection, operation and filter. Commit updates and the cursor together. Deduplicate by provider event ID or stable source revision. Treat snapshots as replacements, never cumulative receipts. Handle late events, carrier corrections, duplicate notifications and missing pages without regressing confirmed warehouse facts. Alert on overdue shipments, stale feeds, rejected lines, mismatches and delivery without a confirmed count.
- Reuse the [WMS inbound and receiving service](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/wms/service.py#L1000) when enabled. Keep supplier tracking updates in the integration record. Add a narrow WMS update operation if expected details must change. For locations without WMS use the standard PO receipt workflow. Never post the same physical delivery through both paths.
- **Known gap.** [WMS completion](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/wms/service.py#L1244) marks the inbound header received even when receipt posting is deferred. The header alone cannot establish full receipt. Verify line-level aggregation, partial completion and reversal before automatic inbound creation. Show expected, counted, posted, held for inspection, damaged, short and outstanding quantities independently. Prevent new receipts for already-counted goods awaiting posting.
- [Procurement posting](https://github.com/jokubohv/scm_suite/blob/0950566/app/modules/procurement/service.py#L2617) owns the ledger movement and PO quantity update. Compute remaining PO quantity from ordered less cancelled and net posted receipts in the same unit. Reversals reopen the appropriate balance. Apply existing inventory status and quality rules for availability. Retain a record of returns and require an explicit replacement decision. No supplier sync job can post, reverse or release goods.

**Acceptance example.** Order 100 finished boards across packages of 60 and 40. The carrier marks the first delivered. On-hand increases by zero. Staff count 58, flag two missing and defer posting. Show 58 counted, zero posted, two short and 40 in transit. Posting 58 leaves 42 open on the PO. Receiving and posting the second 40 leaves two unresolved. Replaying the tracking feed changes no posted quantities. A separate component preorder updates only the supplier-held view. None of these events should trigger another purchase.

## Authentication, errors and operations

Use tenant-scoped foreign keys and row policies, existing domain permissions and distinct connection administration, supplier read, import and purchase-confirmation scopes. Verify authentication type in the REST service. Require an authorized user session for account administration and final confirmation. The current [MCP fallback](https://github.com/jokubohv/scm_suite/blob/0950566/app/api/routers/platform/mcp.py#L457) can forward business requests with an API key. Keep these new operations user-session-only initially so that an existing agent key cannot acquire new access. User sessions authorize the schedule. The worker runs under a tenant-specific, revocable read grant limited to the approved connection, filters and operations. The sync job holds no user session, receipt posting or purchasing authority. A separate, explicit warehouse permission is required to prepare inbound records. No gateway changes are needed.

Resolve credentials in an approved secret store under company and environment restrictions. Authorize handles server-side. Restrict external traffic to the provider's reviewed HTTPS destinations. Never send an SCM credential to the supplier. Audit changes, imports and purchase decisions. Log correlation ID, tenant, connection, operation, attempt, latency and safe error code. Exclude keys, signed requests, raw provider payloads and personal addresses.

Report missing permissions, account rejection, unsupported operations, throttling, stale quotes and unknown submission outcomes separately. Pause on revoked credentials. Retry transient reads with bounded backoff and provider limits. Alert the buyer on an uncertain purchase. Record the last successful refresh and never present old quantities as current.

## Implementation sequence and acceptance

| Phase | Exit criterion | Status |
| --- | --- | --- |
| A · Connect and read | A user binds JLCPCB, tests credentials and retrieves one known C-code through SCM REST. Verify against the approved account. No item, PO or inventory changes. | Pending |
| B · Match and import | Compare public and private quantities, match a package, import selected records twice without duplicates, and show zero ledger change. | Pending |
| C · Draft and approve | Produce a correctly priced draft with traceable offer selections. Existing approval still works. Zero supplier purchase requests. | Pending |
| D · Send and reconcile | Explicit buyer confirmation dispatches once. Exercise lost acknowledgment and partial acceptance against a controlled supplier. Enable live ordering only once provider terms and recovery are verified. | Pending |
| E · Sync and track | On a configured schedule refresh linked items, holdings and open orders. Verify split shipments, duplicate and out-of-order updates, manual fallback and stale data. A confirmed external order may be linked for read-only tracking before live sending is enabled. | Pending |
| F · Receive and reconcile | Exercise the 100-board example with actual WMS, procurement and ledger paths, deferred posting, reversal and duplicate prevention. Cover non-WMS receipt and external custody separately. Verify lot or serial capture for tracked items. No stock posting from a carrier event. | Pending |

### First implementation packet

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
