# Industry attribute libraries

## Decision and boundary

Approved for local implementation and Penpot design. Main at 4739aea is also origin/master. The checkout contains a FastAPI service and PostgreSQL, with no tracked web client or /dev/specimen. The design specimen is the existing SCM Suite inventory file. Preserve its navy and cobalt layout, plain labels, one page per feature and fewer than 100 boards per page. No deployment.

## Assumptions checked

- Technical attributes belong to manufacturing.compat_attribute_def and compat_attribute_value. The separate platform custom fields are entity-wide and cannot impose category-specific requirements. Reuse the technical store for typed item specifications and engineering rules. A storage class describes an item. It cannot authorize dispensing, record a temperature excursion or replace a lot, serial or work order.
- The primary category on item_master.item follows edits. The membership join can retain the initial assignment. Resolve the current primary ID and its tenant-local ancestors dynamically. Support several libraries on the same category. Item types are existing catalog codes.
- Creating a master and writing technical values are separate permissions and requests. Keep item creation possible, expose missing requirements and check completeness at technical save and component use. No retroactive edits. Don't change the semantics of unrelated freeform attributes or existing rules.
- Customers already own categories. Bind selected template groups to existing category IDs, including descendants, using the category API for new categories. Never infer matches from translated labels. Maintain explicit version history. Reject incompatible redefinitions and preserve old assignments, custom fields and values on additive upgrades.
- Main's compatibility path tests pass on an isolated PostgreSQL 17 database at migration 0047. This is local evidence. The previous design branch and its untracked assets remain separate.

## Architecture and data flow

A. The catalog provides built-in definitions for computing, pharmacy, medical equipment, industrial manufacturing, additive manufacturing and agriculture. Tenant-authored manifests add private libraries. Inspect a version, select groups, bind each to a category and optionally adjust labels and required flags. Preview compares the tenant's installed revision to the requested version. Confirm against a fresh preview token under a transaction lock. Store the next tenant revision and category bindings atomically alongside new managed definitions. Keep the previous revision for audit. Explicit customizations survive upgrades. Only additive or compatible changes may publish. Reject destructive replacements.

B. Effective specifications flow from primary category up the tree through current bindings, combine requirements and apply item type restrictions. Return definition, inherited origin and missing codes. Use the existing typed value API. Compatibility evaluation uses the same saved item values. Require complete valid specifications for bound components during configuration checks, work-order creation/release and direct assembly build creation. No automatic creation of business-specific manufacturing policies.

## Failure handling and authorization

Use existing manufacturing.compat.manage for installation, private authoring and item specification access, existing scopes for manufacturing commands. Authenticate through the current dependency and retain idempotency. Use tenant predicates, composite FKs and row-level policies. Prevent cross-tenant references, stale previews, duplicate codes, freeform collisions, invalid inputs and partial writes. Keep errors structured, log no tokens or private values. Record actor and version on revisions. Apply the additive migration before enabling the new service. Stop new writes before rollback, preserve history and definitions, prefer forward repair. An older writer does not enforce new requirements.

## Phase map and acceptance

1. Verified discovery. Manager checked baseline and auth, storage and workflow specialists inspected schema, category and compatibility consumers independently. A separate local PostgreSQL 17 cluster provides the API test boundary.
2. Completed locally. Freeze the HTTP journey and failure tests before changes. Storage specialist owns 0048, migration verification, table and head manifests. Workflow specialist owns the resolver, technical write validation and manufacturing service integration. Manager owns built-in catalog, private authoring, install planner, endpoints, API acceptance and contract generation. No shared file writes without coordination. Integrate schema before running dependent journeys. Verify the primary API path with real PostgreSQL, denial and recovery, inheritance, multi-library use, upgrade and preservation. Check migration, existing compatibility behavior, changed route and OpenAPI contracts, lint and type checks. Bound fixes to observed failures.
3. Completed independent review after automated checks. Address material findings with regression evidence. Only then design the Penpot journeys and verify Play, links, board limits and handoff. Record commands and remaining gaps here.

## API reference and integration order

Use the [runtime OpenAPI](../deployment/runtime.openapi.json) for exact fields. All five operations are under `/api/v1/manufacturing/attribute-libraries` and require `manufacturing.compat.manage`. This follows the existing technical catalog access policy. Item creation permissions alone do not grant attribute access.

| Method and suffix | Effect |
| --- | --- |
| GET base | Lists the six available starter templates and current company installations, including private templates. No automatic installation. |
| POST `/preview` | Read-only. Resolve template and category selections, local overrides, affected item count, definitions to create or reuse, proposed revision and a preview token. |
| POST `/apply` | Submit the same selection with its token and a new `Idempotency-Key`. Reuse the key and identical body on lost acknowledgement. The response identifies the revision and fields created or reused. |
| GET `/{code}/history` | Shows the current and previous manifests with actor, timestamp and revision. |
| GET `/effective` | Pass `category_id` with optional `item_type_code` for a new item, or `item_id` alone for an existing one. Returns fields, inherited sources, missing requirements and invalid codes. |

### Install processors

Choose or create the destination through `/api/v1/item-categories`. Replace the example UUID with the active category's ID. Send this selection to preview.

```json
{
  "code": "computing",
  "selections": [{
    "group_code": "cpu",
    "category_id": "00000000-0000-4000-8000-000000000001",
    "overrides": {"server_socket": {"label": "Socket family", "is_required": true}}
  }]
}
```

Use the returned manifest to display defaults and local settings. The affected count covers distinct items in selected categories and descendants that match at least one field's applicable item types. It is a point-in-time count, not a frozen list of affected IDs. Future items inherit automatically. A disabled apply action for `unchanged` avoids redundant revisions. A 412 requires a new preview. A 409 indicates a policy conflict such as code ownership, remapping or incompatible upgrade. A 404 can mean that a selected category is unavailable in the company. A 422 indicates a malformed definition, invalid field or incomplete save. A 403 requires a user with the right scope.

Write the master with its primary category first. Read `/effective` for the fields and `GET /api/v1/items/{item_id}/compat-attributes` for values. Join by code. Only render active fields in the library section. Historical values outside the effective set are retained and excluded from component checks. A partial update through the existing item PUT merges with stored values and validates all applicable requirements before updating managed values. Standalone legacy codes remain usable on incomplete items. Supply exact fractional quantities as decimal strings to avoid client floating-point rounding.

```json
{"values":[{"code":"server_socket","value":"SP5"},{"code":"server_cores","value":"64"}]}
```

Only the data owner can establish actual compatibility policy. Configure the existing rule engine with the installed codes. For example, an assembly rule can test `server_socket` against a specific socket. The field library alone does not determine whether a CPU and a motherboard match. Required specifications are independent of optional compatibility rules. A component that lacks required data returns a 409 before a manufacturing request can commit. Reload its effective fields, correct the item and retry the manufacturing command. The existing BOM activation path passes a BOM ID where the checker expects an assembly ID. Treat activation as insufficient evidence of compatibility. The change leaves that separate issue outside this feature.

### Author a private library

A new private code includes a `custom` manifest on preview and apply. Example for a second library on the same category follows.

```json
{
  "code": "shop",
  "custom": {
    "name": "Shop",
    "version": 1,
    "groups": [{
      "code": "hardware", "name": "Hardware",
      "fields": [{"code": "finish", "name": "Finish", "data_type": "SELECT", "choices": ["Black", "Silver"]}]
    }]
  },
  "selections": [{"group_code": "hardware", "category_id": "00000000-0000-4000-8000-000000000001"}]
}
```

There are two version numbers. The template author increments `version` on additive changes. SCM creates a company `revision` for every accepted install, upgrade or settings change. Send the full next custom template with a higher version to add fields. Omitted selections and overrides persist. An explicit null on an override restores the template default.

**Inactive category recovery.** Preview validates all retained category roots, even on an upgrade that adds a different group. If a retained root is inactive, its requirements still apply to assigned items. A preview returns 404. Compare installation history with the category directory including inactive entries. An authorized category administrator can reactivate the same root and then request a fresh preview. Never auto-reactivate a category or silently move an assignment. If the category must stay retired, keep the current installation and defer the upgrade.

Field codes are tenant-wide and may belong to only one library or a standalone definition. A group maps to one category root per installation. Bind several groups to the same root to install the whole template. Reassigning installed roots, deleting fields, changing stored types and removing libraries with historical data are unsupported. Add a new distinct field or library for new meanings. Raw PATCH is blocked for managed definitions.

## Verification log

- The original API acceptance request failed with HTTP 404 before implementation. The existing compatibility suite passed before and after the value-reader extraction in `06c31e0`. Migration `6c94c66` and workflow integration `73b50f8` separate storage and item behavior. First-run negative tests exposed missing validation and an exact-decimal edge case. The shared validator rejects nonrepresentable bounds and item values.
- PostgreSQL 17 migration checks covered upgrading 0047 with seeded rows, clean downgrade, nonempty downgrade refusal, history, uniqueness, composite tenant references and row-level access. The schema parity check used a fresh UTC cluster after an initial mismatch from local time zone partition boundaries. A separate non-owner smoke test on a fresh database exercised the install service, label revision and technical value write as `platform_app`.
- For local reproduction use an isolated migrated database with the normal app roles provisioned before migration. Set `TEST_DB_PROFILE=url`, `TEST_DATABASE_URL` and `ALEMBIC_DATABASE_URL` to disposable PostgreSQL databases following the repository test guide. Migration tests need database and role creation privileges. Use UTC and Python 3.12. No production system is required.
- The API journey uses the repository's manufacturing ASGI fixture with signed tokens, the real router, service and PostgreSQL. The session uses rollback isolation and the stock posting/balance ports are fixtures. The test makes no stock posting or external HTTP request. The production session rolls back exceptions in `app/db/session.py`. No live web client or deployment is claimed.

```sh
python3 -m alembic upgrade head
python3 -m pytest -n0 -q app/tests/migrations/test_0048_attribute_libraries.py
python3 -m pytest -n0 -o addopts='' -q -rs app/tests/{unit,integration}/manufacturing app/tests/contracts/test_{fs09_provider_contract,idempotency_residual_regression,phase1_contract_hardening}.py
python3 -m app.contracts.manufacturing.build_from_app --check
python3 -m app.contracts.cli generate --check
python3 -m app.contracts.cli lint
python3 tools/export_runtime_openapi.py --check
ruff check app
mypy app
```

The first integrated run caught two stale contract expectations for named response schemas and scoped route counts. The tests now require each new typed schema and all 1,268 scoped operations. The integrated rerun passed all 122 tests. Contract generation, lint, runtime export, Ruff and mypy passed. Comparing decoded runtime JSON with main showed no changes to the original 995 paths or 934 schemas. The candidate adds five operations. Phase 2 passed locally. Independent review followed this verification.

### Independent review and design entry

An independent agent reviewed commit `7de992a6b900d807c58a96428e7ff9f752cb8062` against `4739aea` after the automated gate. It found no blockers and relied on the recorded test runs. Its nonblocking inactive-root finding is addressed by the recovery guidance above and a specific design state. No behavior changed after the review.

## Penpot handoff

[Start in Play](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc9975d0&zoom=fit) · [Edit the page](https://penpot.k1hub.com/?screen=workspace&team-id=666b13f0-626b-8097-8009-2b39b07539a0&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751) · [Screen index and click paths](penpot/attribute-libraries/handoff.md)

The Attribute libraries page has 28 editable desktop boards. The navy and cobalt shell uses plain menu names. The catalog uses the six starter templates, 32 groups and 85 field definitions in the API. Computing is the worked installation example. The other five starters show a group directory and sample fields.

| Start | Try it |
| --- | --- |
| [Computing](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc97dbcd&zoom=fit) | Select Processors, customize the socket label, inspect the impact, install, then open a sample item. |
| [Private library](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc84b3ec&zoom=fit) | Review Shop, install on the same category, add one optional field and check revision history. The demo applies a local override to make Finish required and display it as Finish color. |
| [Build checks](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc8b1c9c&zoom=fit) | Follow the hold to the component, enter SP5, save and retry. The example assumes a separate engineering rule and an existing motherboard specification. |
| [Changed preview](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc7ac68f&zoom=fit) · [Field conflict](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc74abe2&zoom=fit) · [Inactive root](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc7939ef&zoom=fit) · [Permission required](https://penpot.k1hub.com/?screen=viewer&file-id=666b13f0-626b-8097-8009-2f21f95117b8&page-id=50f0cc48-74c8-8067-8009-2f39c7ec2751&frame-id=50f0cc48-74c8-8067-8009-2f39cc76b880&zoom=fit) | Recover without silently replacing an installation or granting access. The persona switch is a demo shortcut. |

The prototype uses independent snapshots with fixed sample items, dates and counts. The final installed overview shows both libraries after upgrade. The component exercise starts earlier with Computing alone. A real client must fetch effective fields and use the API for all previews, mutations and authorization. No browser client is included on this branch.

All eight journeys passed in Play, with 52 observed transitions covering 44 distinct interactions. The Penpot readbacks verified all 214 destinations and hit areas. The remaining 170 links comprise 155 navigation shortcuts and 15 alternate actions checked structurally. The text bounds check found no overflow among 1,454 text layers. The eight named flow starts were confirmed after reopening the viewer. The [walk definitions](penpot/attribute-libraries/flow.json) and [saved interaction inventories](penpot/attribute-libraries/readbacks) accompany the handoff.
