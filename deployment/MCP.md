# MCP gateway (API-key only)

The MCP server is exposed as **Streamable HTTP JSON-RPC 2.0** at:

```text
POST /api/v1/mcp
```

It is **API-key only**: `X-API-Key` is required and JWT bearer tokens are rejected.

## Discovery

```bash
curl -H "X-API-Key: $SCM_API_KEY" https://scm.k1hub.com/api/v1/mcp
```

The discovery response contains the protocol version, auth contract, tool count, tools with input
schemas, resources and prompts.

## Protocol methods

- `initialize` / `notifications/initialized`
- `ping`
- `tools/list` / `tools/call`
- `resources/list` / `resources/read`
- `prompts/list` / `prompts/get`

## Tool catalogue

The server derives a **255-tool** curated catalogue from the runtime OpenAPI document (995 paths /
1,282 operations; 276 legacy aliases deprecated, 1,263 ops with `x-required-scopes`):

- CRUD tools for items, UOMs, locations, bins, inventory statuses, lots, adjustments, transfers,
  counts, fulfilments, inventory transactions, vendors, purchase orders, receipts, bills, warehouses,
  inbound shipments, receiving, putaway, waves, pick/put tasks, assemblies, BOMs, work orders,
  routings, work centers, quality, consignment, warranty, UPC registry, pricing, allocation runs and
  reports
- named lifecycle tools such as submit/post/approve/release/complete/capture/cancel/reverse
- `scm_api_request` fallback for any remaining `/api/v1/` business endpoint (including the two
  no-argument list reads `GET /reports` and `GET /work-centers`, which are intentionally not curated
  because their only input is the empty JSON object)
- resources: `scm://openapi`, `scm://mcp/info`, `scm://mcp/tools`
- prompts: `inventory_adjustment`, `procure_to_pay`, `cycle_count`

Every tool input schema is generated from the runtime OpenAPI contract. All request bodies are typed in
the runtime API contract (0 opaque body operations), so all **144 body-bearing MCP tools** expose real
fields, required flags, enums and nested line schemas. Every tool inherits the caller's tenant and
API-key scopes. Every mutating REST call requires an `Idempotency-Key` (R-11 full policy); write calls automatically receive one and approval tools require a key
with the relevant approval scope.

## Examples

```bash
# tools/list
curl -s https://scm.k1hub.com/api/v1/mcp \
  -H "X-API-Key: $SCM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# call a tool
curl -s https://scm.k1hub.com/api/v1/mcp \
  -H "X-API-Key: $SCM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call",
       "params":{"name":"items_list","arguments":{}}}'
```

## Security rules

- MCP path rejects JWT credentials
- tools cannot call auth/me/admin/platform/bootstrap/internal/MCP paths
- `scm_api_request` is limited to `/api/v1/` business paths
- resource/read responses never include secrets
- approval segregation is preserved by the underlying REST scopes
