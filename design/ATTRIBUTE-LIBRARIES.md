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
2. Active, implementation authorized. Freeze the HTTP journey and failure tests before changes. Storage specialist owns 0048, migration verification, table and head manifests. Workflow specialist owns the resolver, technical write validation and manufacturing service integration. Manager owns built-in catalog, private authoring, install planner, endpoints, API acceptance and contract generation. No shared file writes without coordination. Integrate schema before running dependent journeys. Verify the primary API path with real PostgreSQL, denial and recovery, inheritance, multi-library use, upgrade and preservation. Check migration, existing compatibility behavior, changed route and OpenAPI contracts, lint and type checks. Bound fixes to observed failures.
3. Pending independent review of the integrated implementation after automated checks. Address material findings with regression evidence. Only then design the Penpot journeys and verify Play, links, board limits and handoff. Record commands and remaining gaps here.
