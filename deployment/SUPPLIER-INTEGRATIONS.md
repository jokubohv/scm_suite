# Operating the SCM supplier integration

This is an opt-in SCM REST integration for JLCPCB component orders. It does not pay invoices, upload inventory, order fabricated boards or subscribe to carrier webhooks. A separate worker polls the four supported carriers for physical packages. A component preorder supplies assembly at JLCPCB. Treat the shipping address as confidential account configuration. Keep independent deliveries to a local warehouse on their own physical purchase orders.

## Configure a read-only account first

1. Apply Alembic through `0051_receiving_requirements` before routing traffic, including when tracking is disabled. Keep procurement enabled. Prepare an active vendor in the correct company and currency. Use the same SCM database, signing configuration and credential profile for the API and its worker.
2. Inject `SCM_JLCPCB_CREDENTIALS` from the deployment secret manager as one JSON object. The outer key is the company UUID. The next key is an opaque credential reference such as `lab-v1`. Its value contains `account_ref`, `app_id`, `access_key` and `secret_key`. Each account reference must identify one supplier account. Never reuse it for a different account. The only host is `open.jlcpcb.com`. Omit purchasing flags for reads. Never put credentials in API requests, logs, tickets or source control.
3. Use an authenticated user session and a unique `Idempotency-Key` per POST or PATCH. Reuse a key for a repeat of that exact request only. API keys are denied. All paths below use `/api/v1/supplier-integrations`. Connection management and imports require `procurement.vendor.write`. Catalog and sync reads require `procurement.vendor.read`.
4. POST `/connections` with `vendor_id`, `account_ref` and `credential_ref`. The new record is inactive. POST `/connections/{id}/test` with a known component such as `{"code":"C8734"}`. This checks lookup only. Confirm the returned part and account holdings directly with an authorized buyer. PATCH `/connections/{id}` with the latest `version` and `"status":"ENABLED"`. Omit `allow_orders`. Use GET `/connections` for versions.
5. GET `/connections/{id}/parts/{code}` and `/connections/{id}/balances?page=1&page_size=100`. Follow `next_page`. An absent observation or permission error cannot establish zero stock. Keep private holdings, purchase availability and on-hand stock distinct.

## Select items and synchronize

See [receiving purchased items](ASSEMBLY-RECEIVING.md) for the five mapping choices, industry specifications, frozen PO revisions and physical receipt controls.

POST `/connections/{id}/imports/preview` with up to 100 unique codes in `lines`. Each line takes a `code` and either an existing `item_id` or a `new_item_number`. Review the part identity, package and pricing. POST the same selection plus the returned `preview` to `/connections/{id}/imports/apply`. Creating an inventory item requires `items.create`. Reviewed observations are separate from approved prices. GET `/connections/{id}/offers` with the returned cursor for subsequent pages.

Run one supervised process per enabled company from the same application image. Omit `--once` for continuous polling every ten seconds. Each poll may send a confirmed order and process a slice of a sync job. Do not use this as a dry run on a purchasing account.

```sh
python -m app.workers.supplier --tenant "$COMPANY_UUID" --once
```

POST `/connections/{id}/syncs` with `operation` set to `OFFERS`, `BALANCES`, `ORDERS` or `ALL`. Inspect GET `/syncs/{id}`. Set `sync_minutes` to 15–10080 on an enabled connection to schedule all three, or null to stop scheduling. Choose a cadence within verified account quotas. The database is the queue. Each poll processes up to eight pages and checkpoints progress. A failed job preserves committed pages. Examine the stage and error, fix the cause and request the affected read again. Check each offer's timestamps. Omitted holdings retain their last observation. Treat stale values as unknown.

## Inventory ownership and supplier ordering

Supplier availability, price tiers and private component balances are purchasing references. Linking a listing, ordering, paying, completing a supplier batch or receiving a carrier scan adds no owned stock. For goods purchased for our warehouse, SCM recognizes only quantities on a posted purchase receipt. For example, if 100 boards were ordered and staff post receipt of 58, on-hand increases by 58. Inspection or hold status can restrict availability.

JLCPCB component preorders remain at the supplier for assembly. They have zero local quantity to receive and are excluded from local replenishment. A user with `procurement.po.close` may use the existing `POST /api/v1/purchase-orders/{po_id}/close` with an idempotency key after the batch matches the order and all its lines have finished. Unknown, incomplete and mismatched outcomes remain blocked. Closing only finishes the ordering record. It leaves receipt, billing and inventory quantities unchanged, creates no settlement entry and stops polling that batch. Catalog and balance updates continue. Receive finished goods shipped here against their own physical PO.

## Enable purchasing separately

Ordering remains off by default. Verify live read access, address, price currency, quantity rules, fees and purchasing rights before activation. The component lookup is indicative. The create operation does not lock the quoted price. Manage payment with the supplier. The adapter points to the real provider and offers no dry-run flag.

- Set the profile's verified `currency` and integer `multiple`. Only use a profile where this increment is valid for the selected parts. Set `ordering_enabled` and `stock_fee_policy_verified` to true only for confirmed stock-only terms. Provide `shipping_address` with firstName, lastName, country, city, streetAddress and cellOrMobileNumber. Confirm address details out of band. They are bound into the review digest and excluded from REST responses.
- Grant named buyers through `SCM_SUPPLIER_BUYERS`, a JSON object mapping company UUIDs to arrays of SCM app-user UUIDs. Reload both services after changing environment settings. Explicitly set `allow_orders` on the versioned active connection. Restrict vendor administration to trusted staff.
- POST `/connections/{id}/po-drafts` with e.g. `{"lines":[{"code":"C8734","quantity":10}]}` under `procurement.po.write`. Save both the supplier intent ID and purchase order ID. Submit and approve through ordinary SCM procurement. Approval alone never sends the order.
- POST `/orders/preview` with `order_id` under `procurement.po.read`. Check the exact items, component prices, quantity, currency, total and account. POST `order_id`, `preview` and `expires_at` to `/orders/confirm` as the same buyer with `procurement.po.approve`. The ten-minute window also applies at claim. The worker checks current company membership, effective approval rights, the buyer grant and the order again before committing `SENDING`. Changed terms require a fresh review. Cancel a rejected unsent PO before creating a replacement.
- GET `/orders/{id}` and `/orders/{id}/fulfillment` for the supplier batch and outcomes. `ACKNOWLEDGED` records a batch reference. Payment and actual fulfillment remain separate. Refresh `ORDERS` for updated lines. Escalate `PARTIAL` for discrepancies or cancellation. An interrupted send becomes `UNKNOWN` after five minutes. Never retry or create a replacement while acceptance is uncertain. Resolve directly with the supplier using the account, lines, time and any batch evidence. Preserve the audit trail. There is no automatic lookup by client reference or automated clearance of an unknown purchase.

## Receive a physical delivery

For a separate approved PO shipping to an active WMS location, POST `/purchase-orders/{po_id}/packages` with `package_id`, `location_id`, and `lines` containing `purchase_order_line_id` and `qty_expected`. Include verified carrier_code, tracking_number, expected_arrival_date and in_transit when known. Use a different package ID for each split shipment. This needs both `wms.receive` and `procurement.po.read`. Use ordinary WMS arrival, count, posting and reversal operations. GET `/purchase-orders/{po_id}/fulfillment` with PO and receipt read permissions for line totals, discrepancies, packages and receipt evidence. Posted status is historical. Query inventory balances for current availability.

## Stop and rotate a JLCPCB account

Pause using PATCH with the current version and `"status":"PAUSED"`. Stop the worker and reconcile in-flight sends. Pausing cannot recall an order already sent. For rotation, supply only `version` and a new `credential_ref`. This deactivates the connection and clears ordering permission. Test again before enabling. Preserve the database history across application rollback. Do not automatically downgrade the migration.

## Automatic carrier tracking for inbound packages

Use this independently of JLCPCB purchasing. The carrier worker only reads tracking APIs. It never dispatches a supplier order or posts warehouse inventory. Keep the supplier worker off if all you need is package tracking.

### Enable the account

Apply migration `0050_carrier_tracking` and use the existing application database role. Enable procurement and WMS for the company. Before activating a carrier, verify its account entitlements, permitted tracking numbers, request limits, display and retention terms. Confirm these separately for each company. The code uses production endpoints. Test only with an authorized package.

| Carrier code | Tracking product | Secret fields |
| --- | --- | --- |
| `USPS` | [Tracking 3.2](https://developers.usps.com/trackingv3r2) | OAuth client_id and client_secret |
| `UPS` | [UPS Track](https://developer.ups.com/tag/Tracking?loc=en_US) | OAuth client_id and client_secret |
| `FEDEX` | [Basic Integrated Visibility](https://developer.fedex.com/api/en-us/catalog/track/v1/docs.html) | Standard OAuth client_id and client_secret |
| `DHL` | [Shipment Tracking Unified](https://developer.dhl.com/api-reference/shipment-tracking) | api_key |

Inject `SCM_CARRIER_CREDENTIALS` through the worker's secret store. The example shows the JSON shape. Replace the company identifier with its UUID. Omit unused carriers and set `enabled` to true only for verified accounts. Keep credentials outside SCM API requests.

```json
{
  "company-uuid": {
    "USPS":  {"enabled": false, "client_id": "...", "client_secret": "..."},
    "UPS":   {"enabled": false, "client_id": "...", "client_secret": "..."},
    "FEDEX": {"enabled": false, "client_id": "...", "client_secret": "..."},
    "DHL":   {"enabled": false, "api_key": "...", "poll_minutes": 60, "request_interval_seconds": 360}
  }
}
```

Run a supervised process per company with the same database as the API.

```sh
python -m app.workers.carrier_tracking --tenant "$COMPANY_UUID"
```

Add `--once` to perform one sweep. It can contact real carriers. Each sweep checks up to one due package per configured carrier, then waits ten seconds. Successful lookups default to every 60 minutes per package. Set `poll_minutes` from 15 to 1,440. The company-wide minimum interval between starts for each carrier is configurable with `request_interval_seconds` from 10 to 86,400. It defaults to 360 for DHL and 30 for the other three. These are scheduling defaults, not guaranteed provider quotas or update times. Include authentication traffic and other consumers of the same account in your budget.

### Follow a shipment

When creating a physical package, supply `carrier_code` and its individual alphanumeric `tracking_number` through the existing package operation. Do not use a shipment reference that identifies multiple pieces. Enabling a carrier includes pre-existing open supplier packages with matching labels. Only packages created through the supplier flow in DRAFT or IN_TRANSIT on eligible POs are polled. Missing or unsupported carriers keep manual handling. Tracking numbers are supplied by the buyer or shipping system. SCM does not discover them from component orders.

Read `GET /api/v1/supplier-integrations/purchase-orders/{po_id}/fulfillment` using a bearer session with `procurement.po.read` and `procurement.receipt.read`. The new fields are additive. No client migration, new write scope, webhook endpoint or manual refresh command is needed.

- `packages[].status` remains the warehouse state. `packages[].tracking` is null before a result is available. It reports carrier status, event_at, estimated_delivery_date, observed_at, last_attempt_at, next_poll_at, error_code and up to 20 recent scans. Times without a reliable offset stay unknown. Estimated delivery remains separate from the buyer's expected date.
- Carrier states are LABEL_CREATED, IN_TRANSIT, OUT_FOR_DELIVERY, EXCEPTION, DELIVERED, RETURNED and UNKNOWN. DELIVERED and RETURNED stop polling. An exception warrants checking the carrier. A terminal scan does not create a return, proof of quantity or a local arrival. A replacement tracking number starts a separate lookup without inheriting the previous label’s scans.
- For an uncounted package a delivery increments `lines[].delivered_pending_count` and removes its quantity from the in-transit estimate. This is part of the expected quantity. Do not add it to expected stock. Warehouse staff still count, record shortages and post as usual.

### Failure handling, retention and rollback

Lookups have a 20-second overall timeout. A two-minute database lease allows recovery from a crashed worker. Failed attempts retain the last accepted observation and set a safe error code and retry time. RATE_LIMITED and UNAUTHORIZED also delay other requests for the same carrier in that company. Verify credentials or the tracking number for repeated errors. A successful process exit alone does not establish delivery or prove account access.

The worker stores normalized statuses and times. It excludes raw carrier responses, recipient names, signatures, photos and addresses. Fulfillment hides snapshots older than seven days since observation. The worker clears expired snapshots on startup and hourly, including when provider profiles are disabled. The WMS package, original tracking number and receipt history remain separate SCM records. After a terminal observation expires, uncounted goods remain expected and unresolved. They do not revert to in transit. Keep the cleanup sweep running when disabling polling. Review account-specific retention requirements before activation, particularly for DHL.

Disable the affected profile and restart the worker to pause lookups or rotate secrets. Stop the process for immediate shutdown. A request already sent cannot be recalled. If reverting application code, retain migration 0050 and the package history. A populated tracking table has a guarded downgrade.
