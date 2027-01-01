# Operating the SCM supplier integration

This is an opt-in SCM REST integration for JLCPCB component orders. It does not pay invoices, upload inventory, order fabricated boards or subscribe to carrier events. A component preorder supplies assembly at JLCPCB. Treat the shipping address as confidential account configuration. Keep independent deliveries to a local warehouse on their own physical purchase orders.

## Configure a read-only account first

1. Apply Alembic revision `0049_supplier_integrations` before routing traffic. Keep procurement enabled. Prepare an active vendor in the correct company and currency. Use the same SCM database, signing configuration and credential profile for the API and its worker.
2. Inject `SCM_JLCPCB_CREDENTIALS` from the deployment secret manager as one JSON object. The outer key is the company UUID. The next key is an opaque credential reference such as `lab-v1`. Its value contains `account_ref`, `app_id`, `access_key` and `secret_key`. Each account reference must identify one supplier account. Never reuse it for a different account. The only host is `open.jlcpcb.com`. Omit purchasing flags for reads. Never put credentials in API requests, logs, tickets or source control.
3. Use an authenticated user session and a unique `Idempotency-Key` per POST or PATCH. Reuse a key for a repeat of that exact request only. API keys are denied. All paths below use `/api/v1/supplier-integrations`. Connection management and imports require `procurement.vendor.write`. Catalog and sync reads require `procurement.vendor.read`.
4. POST `/connections` with `vendor_id`, `account_ref` and `credential_ref`. The new record is inactive. POST `/connections/{id}/test` with a known component such as `{"code":"C8734"}`. This checks lookup only. Confirm the returned part and account holdings directly with an authorized buyer. PATCH `/connections/{id}` with the latest `version` and `"status":"ENABLED"`. Omit `allow_orders`. Use GET `/connections` for versions.
5. GET `/connections/{id}/parts/{code}` and `/connections/{id}/balances?page=1&page_size=100`. Follow `next_page`. An absent observation or permission error cannot establish zero stock. Keep private holdings, purchase availability and on-hand stock distinct.

## Select items and synchronize

POST `/connections/{id}/imports/preview` with up to 100 unique codes in `lines`. Each line takes a `code` and either an existing `item_id` or a `new_item_number`. Review the part identity, package and pricing. POST the same selection plus the returned `preview` to `/connections/{id}/imports/apply`. Creating an inventory item requires `items.create`. Reviewed observations are separate from approved prices. GET `/connections/{id}/offers` with the returned cursor for subsequent pages.

Run one supervised process per enabled company from the same application image. Omit `--once` for continuous polling every ten seconds. Each poll may send a confirmed order and process a slice of a sync job. Do not use this as a dry run on a purchasing account.

```sh
python -m app.workers.supplier --tenant "$COMPANY_UUID" --once
```

POST `/connections/{id}/syncs` with `operation` set to `OFFERS`, `BALANCES`, `ORDERS` or `ALL`. Inspect GET `/syncs/{id}`. Set `sync_minutes` to 15–10080 on an enabled connection to schedule all three, or null to stop scheduling. Choose a cadence within verified account quotas. The database is the queue. Each poll processes up to eight pages and checkpoints progress. A failed job preserves committed pages. Examine the stage and error, fix the cause and request the affected read again. Check each offer's timestamps. Omitted holdings retain their last observation. Treat stale values as unknown.

## Purchasing remains disabled for live use

**Release limitation.** A matched `COMPLETED` batch stays open in SCM with `EXTERNAL_SETTLEMENT_REQUIRED` on close. It is excluded from local replenishment. Do not receive it into a warehouse. A separate settlement and closure path requires approval of the accounting evidence, billing rules and treatment of supplier-held inventory. Keep live purchasing disabled until that work is complete. The settings below describe controlled testing with a simulated supplier. The deployed adapter points to the real provider and offers no dry-run flag.

Keep ordering disabled until live read access, custody accounting, address, price currency, quantity rules, fees and purchasing rights have been independently verified. The component lookup is indicative. The create operation does not lock the quoted price. Confirm settlement in the supplier account.

- Set the profile's verified `currency` and integer `multiple`. Only use a profile where this increment is valid for the selected parts. Set `ordering_enabled` and `stock_fee_policy_verified` to true only for confirmed stock-only terms. Provide `shipping_address` with firstName, lastName, country, city, streetAddress and cellOrMobileNumber. Confirm address details out of band. They are bound into the review digest and excluded from REST responses.
- Grant named buyers through `SCM_SUPPLIER_BUYERS`, a JSON object mapping company UUIDs to arrays of SCM app-user UUIDs. Reload both services after changing environment settings. Explicitly set `allow_orders` on the versioned active connection. Restrict vendor administration to trusted staff.
- POST `/connections/{id}/po-drafts` with e.g. `{"lines":[{"code":"C8734","quantity":10}]}` under `procurement.po.write`. Save both the supplier intent ID and purchase order ID. Submit and approve through ordinary SCM procurement. Approval alone never sends the order.
- POST `/orders/preview` with `order_id` under `procurement.po.read`. Check the exact items, component prices, quantity, currency, total and account. POST `order_id`, `preview` and `expires_at` to `/orders/confirm` as the same buyer with `procurement.po.approve`. The ten-minute window also applies at claim. The worker checks current company membership, effective approval rights, the buyer grant and the order again before committing `SENDING`. Changed terms require a fresh review. Cancel a rejected unsent PO before creating a replacement.
- GET `/orders/{id}` and `/orders/{id}/fulfillment` for the supplier batch and outcomes. `ACKNOWLEDGED` records a batch reference. Payment and actual fulfillment remain separate. Refresh `ORDERS` for updated lines. Escalate `PARTIAL` for discrepancies or cancellation. An interrupted send becomes `UNKNOWN` after five minutes. Never retry or create a replacement while acceptance is uncertain. Resolve directly with the supplier using the account, lines, time and any batch evidence. Preserve the audit trail. There is no automatic lookup by client reference or automated clearance of an unknown purchase.

## Receive a physical delivery

For a separate approved PO shipping to an active WMS location, POST `/purchase-orders/{po_id}/packages` with `package_id`, `location_id`, and `lines` containing `purchase_order_line_id` and `qty_expected`. Include verified carrier_code, tracking_number, expected_arrival_date and in_transit when known. Use a different package ID for each split shipment. This needs both `wms.receive` and `procurement.po.read`. Use ordinary WMS arrival, count, posting and reversal operations. GET `/purchase-orders/{po_id}/fulfillment` with PO and receipt read permissions for line totals, discrepancies, packages and receipt evidence. Posted status is historical. Query inventory balances for current availability.

## Stop and rotate

Pause using PATCH with the current version and `"status":"PAUSED"`. Stop the worker and reconcile in-flight sends. Pausing cannot recall an order already sent. For rotation, supply only `version` and a new `credential_ref`. This deactivates the connection and clears ordering permission. Test again before enabling. Preserve the database history across application rollback. Do not automatically downgrade the migration.
