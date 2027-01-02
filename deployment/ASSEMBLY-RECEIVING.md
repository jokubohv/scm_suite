# Receiving purchased items with acceptance checks

This guide covers the SCM API at Alembic revision `0051_receiving_requirements`. All paths are under `/api/v1`. Use a tenant user session. Send a unique `Idempotency-Key` for each POST. Retry the same request with its original key if the response was lost. Use a fresh key for corrections.

## Activation and recovery

1. Back up the database and apply `alembic upgrade head` before starting the new application. Use the existing seed loader for the target tenant to synchronize the permission catalogue. Existing orders have no snapshot backfill. No integration credentials are needed for local receipts.
2. Upgrade every API and worker that writes purchases, inventory or quality records before enabling adoption. Leave items unconfigured during rollout. Verify a regular PO, receipt and reversal first. Keep procurement enabled. Use the existing numbered inventory, manufacturing and quality feature flags only for the capabilities in use.
3. Restrict `procurement.receiving.manage` and `manufacturing.compat.manage` to the people who can publish engineering decisions. Both are required to read, preview or publish an item policy. A published revision applies to subsequent approvals for that item in that company across procurement channels. Simply linking a listing does not publish one.
4. To pause adoption, withhold publishing and tracked item creation privileges. Preserve approved commitments and complete or void pending counts using a compatible writer. A new revision changes future approvals. There is no unpublish operation. Downgrade to 0050 is allowed only with all five new tables empty. Once populated, keep the schema and deploy a forward fix. An older application cannot enforce these controls.

## Map the listing

Use [supplier preview and apply](SUPPLIER-INTEGRATIONS.md) with `procurement.vendor.write`. Link an existing item with `item_id`, or specify `new_item_number` and optionally `item_type_code` for creation. The default remains INVENTORY. SERIALIZED requires numbered inventory. ASSEMBLY and OUTSOURCED create the corresponding manufacturing definition in the same transaction. Creation requires `items.create` and assembly creation also requires `manufacturing.write`. Optionally select `item_category_id` for inherited library fields. Never send creation fields to change an existing link.

Example body for `POST /supplier-integrations/connections/{connection_id}/imports/preview` with an illustrative supplier code

```json
{"lines":[{"code":"C8734","choice":"CREATE","new_item_number":"PART-8734","item_type_code":"INVENTORY"}]}
```

Review `allowed_choices` and each proposed item's `missing_setup`. Repeat the body with the returned `preview` at `/imports/apply`. Start over on `STALE_PREVIEW`. The response includes the linked offers and item identifiers. For a new assembly, choose `tracking_mode` of NONE, SERIAL, LOT or BOTH at creation. Direct item creation uses `inventory.assembly_tracking_mode`. Once created, tracking cannot be changed in place.

Supplier availability, supplier-held balances, order status and carrier delivery are reference data. JLCPCB component preorders remain supplier-held. They cannot be received into stock. Use a physical purchase order for delivered goods.

## Publish a policy and approve a PO

Read `GET /items/{item_id}/receiving-requirements`. Revision zero means no policy. Send the current revision to `POST /items/{item_id}/receiving-requirements/preview`. The following example assumes a recorded server socket in the item's effective library.

```json
{
  "revision": 0,
  "attribute_codes": ["server_socket"],
  "checks": [{"key":"power","unit":"W","minimum":"475","maximum":"525","scope":"LINE"}],
  "certificates": ["Conformity"]
}
```

Review resolved values, units and limits. POST the original inputs with the returned `preview` to the sibling `/publish` route. Do not replace the original revision with the proposed revision. Publish a new revision after a change to the relevant configuration. A library binding alone does not turn every field into a receiving check.

For a serialized assembly, provide `bom_revision_id` and `components` together. Each position has a unique `slot`, `item_id`, `quantity` and optional `require_serial`. Use the exact direct components of the active revision. Phantom expansion, substitutes and waivers are outside this flow. To request inspection, set `inspection_plan_id` to an active, item-specific FULL incoming plan with one result per criterion and all mandatory specification lines.

Use `GET /purchase-orders/{po_id}/receiving-requirements` with `procurement.po.read`. Draft and pending orders preview the applicable published rules by PO line. Approval, including automatic approval, revalidates the current published rules against engineering data. A stale policy requires engineering review. Once approved, each partial delivery uses the same frozen revision. Blanket orders use their standard releases. A physical special order follows the same checks. A controlled drop-ship line cannot create local stock. An existing standalone count can still post after the first policy is published. New counts for that item require an approved PO line.

## Count, check and post

1. Count through the matching warehouse package or `POST /item-receipts` with the PO and line identifiers, approved destination, base units and owned inventory details. Keep one destination per receipt. Split counts by location if SCM returns MIXED_RECEIPT_DESTINATIONS. Supply one distinct owned serial per unit when required, plus the correct active lot and bin. Consigned serials cannot change custody through this flow. Numbered inventory must stay enabled through posting. Include zero-count lines only where the warehouse workflow supports them. A controlled count reserves the open PO quantity. Stock and putaway wait for posting.
2. Read `GET /item-receipts/{receipt_id}/checks` with `procurement.receipt.read`. Record the returned receipt version and line or detail IDs. POST to the same path with `procurement.receipt.write`, one line or detail at a time. Use the latest version from each response. For example, substitute the actual receipt line UUID and version below.

```json
{
  "version": 1,
  "line_id": "11111111-1111-4111-8111-111111111111",
  "observations": [{"key":"power","value":"500","unit":"W"},{"key":"server_socket","value":"SP5"}]
}
```

3. For an installed position, add `detail_id` and submit `installed` entries with the actual slot, component item ID, quantity, serial and lot as applicable. They describe the parent unit. No child stock is created. Use the linked quality inspection for results. A reviewer with `quality.inspect` may request reinspection or submit `certificates` with key, issuer, reference, SHA-256 digest and valid_until. The original stays in the external document system. SCM records the review and checks expiry.
4. Correct failed checks using the new version. Reload after a version conflict. Once accepted, use the existing `/post` action with `procurement.receipt.post`. SCM checks again and posts T-01 for the received parent quantity. The generic inventory API cannot post or reverse on behalf of the controlled receipt. Requested warehouse putaway can now begin.
5. To correct the physical count before posting, use `POST /item-receipts/{receipt_id}/void` with a nonempty `reason` and `procurement.receipt.reverse`, then recount. After posting, use the normal receipt reversal. A controlled warehouse reversal also requires the procurement reversal grant. Historical evidence stays in the database. The checklist returns current evidence only.

## Contract manufacturing

For an operation producing a tracked assembly or an output with a published policy, order a SERVICE or OTHER_CHARGE line and receive through manufacturing. Linked orders cannot create a second physical receipt. Separate legacy operations from controlled ones when consolidating orders. Existing unlinked orders retain their prior flow. Operations with a published output policy remain blocked at manufacturing receipt pending equivalent inspection and evidence support. Do not enable this policy on an output that must be received through an outsourced operation. A finished assembly bought outright from a vendor uses the physical PO flow above.
