"""Build the machine-readable inventory data model and Mermaid ERD.

This is the single source for:
  inventory-data-model.json
  inventory-erd.mmd
  physical-coverage.md

Run from the repository root:
    python3 inventory-data-model/build_model.py
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
BASELINE = "8058075"


def _api_counts(relpath: str) -> tuple[int, int]:
    """Return (paths, operations) for a committed OpenAPI document, or (0, 0) if absent."""
    path = ROOT.parent / relpath
    if not path.exists():
        return 0, 0
    document = json.loads(path.read_text(encoding="utf-8"))
    operations = sum(
        1
        for item in (document.get("paths") or {}).values()
        for method in item
        if method in ("get", "post", "put", "patch", "delete")
    )
    return len(document.get("paths") or {}), operations


def A(name: str, typ: str, note: str = "") -> dict:
    return {"name": name, "type": typ, "note": note}


def E(
    *,
    eid: str,
    domain: str,
    kind: str,
    purpose: str,
    tables: list[str],
    api: list[str],
    identity: str,
    natural: list[str],
    attrs: list[dict],
    lifecycle: list[str] | None = None,
    notes: list[str] | None = None,
    erd: bool = True,
) -> dict:
    return {
        "id": eid,
        "domain": domain,
        "kind": kind,
        "purpose": purpose,
        "source_tables": tables,
        "api_surface": api,
        "identity": identity,
        "natural_keys": natural,
        "attributes": attrs,
        "lifecycle": lifecycle or [],
        "notes": notes or [],
        "erd": erd,
    }


DOMAINS = [
    ("catalog", "Item & unit context", "What can be stocked, how it is classified, counted and costed; UoM conversion and per-item/per-location policy."),
    ("storage", "Storage & inventory status", "Where stock sits and how status gates availability/commitment; the dimension registry every position references."),
    ("traceability", "Lot & serial traceability", "Numbered identity for batches and individual units, plus append-only serial movement history."),
    ("ledger", "Inventory ledger facts", "Append-only physical quantity and value facts at header -> line -> detail grain."),
    ("position", "Current positions & commitments", "Materialised balances/availability, in-transit, and reservations with their allocations."),
    ("document", "Stock-control documents", "Editable intent documents that post to the ledger: adjustments, transfers, worksheets, distribution and imports."),
    ("counts", "Counts & cycle counts", "Count plans, count execution, immutable snapshots, recounts and the variance posting."),
    ("costing", "Costing & valuation", "Cost objects, layers, append-only cost journal, standards, landed cost, revaluations and variances."),
    ("consignment", "Consignment", "Vendor consignment agreements and ownership-transfer/consumption evidence on the ownership dimension."),
    ("crosscut", "Cross-cutting links & read models", "Typed provenance between source documents and ledger facts; reporting views are read-only projections."),
]

# --------------------------------------------------------------------------- entities
ENTITIES: list[dict] = [
    # ---- catalog
    E(
        eid="Item", domain="catalog", kind="master",
        purpose="Stockable/non-stockable product identity; aggregates the 1:1 item settings and structure records.",
        tables=[
            "item_master.item", "item_master.assembly_tracking", "item_master.item_accounting", "item_master.item_alias",
            "item_master.item_barcode", "item_master.item_matrix_member",
            "item_master.item_matrix_option", "item_master.item_matrix_option_value",
            "item_master.item_purchasing", "item_master.item_related", "item_master.item_sales",
            "item_master.kit_group_member",
        ],
        api=["/api/v1/items", "/api/v1/items/{item_id}", "/api/v1/items/{item_id}/*"],
        identity="UUID id; tenant-scoped. Unique (tenant_id, id).",
        natural=["(tenant_id, item_number)", "partial unique (tenant_id, upc_code) where set"],
        attrs=[
            A("item_number", "text", "immutable human key; unique per tenant"),
            A("display_name", "text", "display label; required on output"),
            A("item_type_id", "uuid", "posting taxonomy; immutable after save"),
            A("base_uom_id", "uuid", "stock UoM; all ledger quantities are base units"),
            A("units_type_id", "uuid", "UoM family"),
            A("item_category_id", "uuid", "reporting/planning classification"),
            A("matrix_parent_id", "uuid", "self-FK for matrix child"),
            A("external_ref", "text", "opaque external key; no FK"),
            A("is_active / inactive_at", "bool / timestamptz", "master lifecycle; no hard delete"),
            A("created_from", "enum", "MANUAL | IMPORT | MATRIX | BOM"),
        ],
        lifecycle=["ACTIVE", "INACTIVE"],
        notes=["Item carries no stock quantities. `item_inventory` is the 1:1 stock policy; purchasing/sales/accounting settings are part of the item aggregate but not inventory dimensions."],
    ),
    E(
        eid="ItemType", domain="catalog", kind="reference",
        purpose="Posting taxonomy: stockable, numbered, WIP, kit/group, service, charge-only, etc.",
        tables=["item_master.item_type_definition"],
        api=["/api/v1/item-types", "/api/v1/item-types/{code}"],
        identity="UUID id; unique (tenant_id, code).",
        natural=["(tenant_id, code)"],
        attrs=[
            A("code", "text", "e.g. INVENTORY, SERIALIZED, LOT_NUMBERED, ASSEMBLY, KIT, SERVICE"),
            A("can_stock", "bool", "may hold on-hand stock"),
            A("requires_bom / requires_numbering", "bool", "manufacturing / lot-serial obligations"),
            A("is_charge_only", "bool", "not stockable"),
        ],
        notes=["24 seeded types; no CRUD surface (read-only)."],
    ),
    E(
        eid="ItemCategory", domain="catalog", kind="reference",
        purpose="Hierarchical item classification for reporting, pricing and planning scope; many-to-many with a primary flag.",
        tables=["item_master.item_category", "item_master.item_category_member"],
        api=["/api/v1/item-categories", "/api/v1/item-categories/{category_id}"],
        identity="UUID id; unique (tenant_id, code). Membership key (tenant,item,category).",
        natural=["(tenant_id, code)", "partial unique primary membership per item"],
        attrs=[
            A("code / name", "text", "category identity"),
            A("parent_id", "uuid", "self-FK hierarchy"),
            A("is_active", "bool", "no hard delete"),
            A("is_primary", "bool", "membership flag; one primary per item"),
        ],
        erd=False,
    ),
    E(
        eid="UnitOfMeasure", domain="catalog", kind="reference",
        purpose="UoM family, units and exact conversion factors; quantity arithmetic is always normalised to the item's base UoM.",
        tables=["item_master.uom", "item_master.uom_type", "item_master.uom_conversion"],
        api=["/api/v1/uoms", "/api/v1/uom-types", "/api/v1/uom-conversions", "/api/v1/uom-conversions/resolve"],
        identity="UUID id; unique code per family.",
        natural=["uom: (tenant_id, uom_type_id, code)", "uom_type: (tenant_id, code)"],
        attrs=[
            A("uom.code", "text", "EA, KG, L, ..."),
            A("uom.conversion_factor", "numeric(38,12)", "> 0; exact units per base unit"),
            A("uom.is_base / rounding_precision", "bool / int", "one base UoM per family"),
            A("uom_conversion.from_uom_id / to_uom_id / factor", "uuid / uuid / numeric", "explicit override"),
        ],
        notes=["Quantities on the wire are decimal strings; store NUMERIC(38,12)."],
    ),
    E(
        eid="ItemUom", domain="catalog", kind="reference",
        purpose="Per-item UoM assignments and role defaults (STOCK/PURCHASE/SALE/CONSUMPTION/DEFAULT).",
        tables=["item_master.item_uom"],
        api=["/api/v1/items/{item_id}/uoms"],
        identity="Composite primary key (tenant, item, uom, role).",
        natural=["(tenant_id, item_id, uom_id, role)"],
        attrs=[
            A("item_id / uom_id", "uuid", "composite owner"),
            A("role", "enum", "STOCK | PURCHASE | SALE | CONSUMPTION | DEFAULT"),
            A("conversion_override", "numeric", "optional per-item override"),
            A("is_default_for_role", "bool", "partial unique default per role"),
        ],
        erd=False,
    ),
    E(
        eid="ItemInventoryPolicy", domain="catalog", kind="master",
        purpose="1:1 inventory/costing policy for a stockable item: method, bin/status usage, negative-stock and tolerances.",
        tables=["item_master.item_inventory"],
        api=["/api/v1/items/{item_id}/inventory"],
        identity="Primary key (tenant_id, item_id).",
        natural=["(tenant_id, item_id)"],
        attrs=[
            A("costing_method", "enum", "AVERAGE | FIFO | LIFO | GROUP_AVERAGE | STANDARD | SPECIFIC; immutable after save"),
            A("costing_method_locked", "bool", "blocks method change"),
            A("use_bins / bin_required_on_txn", "bool", "bin-capture obligation"),
            A("use_statuses / default_status_id", "bool / uuid", "status-capture obligation"),
            A("allow_negative_inventory", "bool", "item-level negative policy"),
            A("allow_vendor_consignment", "bool", "consignment eligibility"),
            A("is_wip / backflush_default", "bool", "manufacturing policy"),
            A("yield_percent / must_be_whole_base_unit", "numeric / bool", "quantity precision policy"),
            A("reorder_point / preferred_stock_level / safety_stock", "numeric(38,12)", "planning defaults"),
            A("stock_uom_id / initial_cost", "uuid / numeric", "base stock unit and initial cost"),
        ],
        notes=["`costing_method_locked` is not sufficient by itself: the as-built DB also has an immutability trigger; treat method as immutable."],
    ),
    E(
        eid="ItemLocationPolicy", domain="catalog", kind="master",
        purpose="Per-item, per-location overrides and preferred/default bin assignments.",
        tables=["item_master.item_location", "item_master.item_bin"],
        api=["/api/v1/items/{item_id}/locations", "/api/v1/items/{item_id}/locations/{location_id}"],
        identity="Composite primary key (tenant,item,location); item_bin (tenant,item,bin).",
        natural=["one preferred location per item", "one preferred bin per item/location"],
        attrs=[
            A("item_id / location_id", "uuid", "owner and site"),
            A("is_preferred", "bool", "one preferred location per item"),
            A("reorder_point / preferred_stock_level / safety_stock", "numeric(38,12)", "per-site planning"),
            A("lead_time_days / seasonal_demand", "int / numeric", "planning inputs"),
            A("default_bin_id / default_status_id", "uuid", "posting defaults"),
            A("is_consigned_allowed", "bool", "consignment eligibility at site"),
            A("item_bin.is_default_receiving / is_default_picking", "bool", "bin defaults"),
        ],
        erd=False,
    ),
    # ---- storage
    E(
        eid="Location", domain="storage", kind="master",
        purpose="Stocking/financial site in a hierarchy; carries bins/statuses/consignment feature flags and exactly one UNALLOCATED bootstrap sentinel.",
        tables=["traceability.location"],
        api=["/api/v1/locations", "/api/v1/locations/{id}", "/api/v1/locations/{id}/posting-eligibility"],
        identity="UUID id; unique (tenant_id, code).",
        natural=["(tenant_id, code)", "partial unique (tenant_id) WHERE is_unallocated"],
        attrs=[
            A("code / name", "text", "unique site code"),
            A("parent_id", "uuid", "self-FK hierarchy (cycle-guarded)"),
            A("location_type", "enum", "WAREHOUSE | STORE | RECEIVING | TRANSIT | CONSUMPTION | UNALLOCATED"),
            A("is_bins_enabled / is_statuses_enabled", "bool", "dimension obligations"),
            A("is_consignment_allowed", "bool", "consignment gate"),
            A("allow_commit_from_non_available", "bool", "commit exception policy"),
            A("timezone", "text", "civil-day interpretation"),
            A("is_unallocated / is_inactive / inactive_at / inactive_reason", "bool / bool / timestamptz / text", "sentinel and lifecycle"),
        ],
        lifecycle=["ACTIVE", "INACTIVE"],
        notes=["`is_unallocated` is bootstrap-only: after distribution completes no balance may reference it and later postings may not use it."],
    ),
    E(
        eid="Zone", domain="storage", kind="reference",
        purpose="WMS zone grouping bins within a location (priority, type).",
        tables=["traceability.zone"],
        api=["/api/v1/zones", "/api/v1/zones/{id}"],
        identity="UUID id; unique (tenant_id, location_id, code).",
        natural=["(tenant_id, location_id, code)"],
        attrs=[
            A("location_id", "uuid", "owner location"),
            A("code / name", "text", "zone identity"),
            A("zone_type", "enum", "STORAGE | RECEIVING | STAGING | PICKING | SHIPPING"),
            A("priority / is_active", "int / bool", "pick ordering and lifecycle"),
        ],
        erd=False,
    ),
    E(
        eid="Bin", domain="storage", kind="master",
        purpose="Physical storage location within a Location; on-hand-only sub-position, never a cost/commitment key.",
        tables=["traceability.bin"],
        api=["/api/v1/bins", "/api/v1/bins/{id}", "/api/v1/locations/{id}/bins"],
        identity="UUID id; unique (tenant_id, location_id, code).",
        natural=["(tenant_id, location_id, code)"],
        attrs=[
            A("location_id / zone_id", "uuid", "must share the same location"),
            A("code / name", "text", "bin identity"),
            A("bin_type", "enum", "STORAGE | PICKING | STAGING | RECEIVING | DOCK"),
            A("is_pickable / is_active", "bool", "WMS eligibility and lifecycle"),
            A("capacity_qty / capacity_uom_id", "numeric / uuid", "optional capacity constraint"),
            A("coordinates", "jsonb", "optional physical coordinates"),
        ],
        lifecycle=["ACTIVE", "INACTIVE"],
        notes=["NetSuite parity: bin tracks on-hand quantity only. `inventory_commitment_allocation.bin_id` is a repo extension (allocation hint); do not treat bin as a cost or availability dimension."],
    ),
    E(
        eid="InventoryStatus", domain="storage", kind="reference",
        purpose="Single source of availability/commit/sellability/consignment semantics for a stock position.",
        tables=["traceability.inventory_status"],
        api=["/api/v1/inventory-statuses", "/api/v1/inventory-statuses/{id}", "/api/v1/inventory-statuses/{id}/set-default"],
        identity="UUID id; unique (tenant_id, code).",
        natural=["(tenant_id, code)", "partial unique default non-consigned status per tenant"],
        attrs=[
            A("code / name", "text", "e.g. AVAILABLE, HOLD, DAMAGED, RETURNED, CONSIGNED_GOOD"),
            A("is_available_for_allocation", "bool", "eligible for allocation"),
            A("is_committable", "bool", "eligible for commitment"),
            A("is_sellable", "bool", "repo extension for selling"),
            A("is_consigned", "bool", "consignment-owned status"),
            A("is_default / is_system / is_active", "bool", "default is unique and non-consigned; system rows protected"),
        ],
        lifecycle=["ACTIVE", "INACTIVE"],
        notes=["Status flags are locked once used on a pending/completed transaction (NetSuite parity). Status changes are qty-neutral postings (T-30), never direct updates."],
    ),
    # ---- traceability
    E(
        eid="Lot", domain="traceability", kind="master",
        purpose="Literal lot/batch identity for one item; expiry and optional lot-specific cost.",
        tables=["traceability.lot"],
        api=["/api/v1/lots", "/api/v1/lots/{id}", "/api/v1/items/{item_id}/lots"],
        identity="UUID id; unique (tenant_id, item_id, lot_number).",
        natural=["(tenant_id, item_id, lot_number)"],
        attrs=[
            A("item_id", "uuid", "lot belongs to exactly one item"),
            A("lot_number", "text", "literal supplier/batch code; preserve leading zeros"),
            A("manufacture_date / expiry_date", "date", "FEFO inputs; expiry >= manufacture"),
            A("cost_basis", "numeric(38,12)", "specific/lot cost when used"),
            A("is_active / inactive_at / inactive_reason", "bool / timestamptz / text", "no renumbering; new identity instead"),
        ],
        lifecycle=["ACTIVE", "INACTIVE"],
    ),
    E(
        eid="Serial", domain="traceability", kind="master",
        purpose="One physical unit identity with a current-state projection maintained by posting; serial qty is at most one per position.",
        tables=["traceability.serial_number"],
        api=["/api/v1/serials", "/api/v1/serials/{id}", "/api/v1/serials/{id}/history"],
        identity="UUID id; unique (tenant_id, item_id, serial_number).",
        natural=["(tenant_id, item_id, serial_number)"],
        attrs=[
            A("item_id / serial_number", "uuid / text", "identity; never renumber"),
            A("state", "enum", "AVAILABLE | COMMITTED | IN_TRANSIT | FULFILLED | RETURNED | SCRAPPED | UNKNOWN"),
            A("current_location_id / current_bin_id / current_status_id", "uuid", "projection of latest movement"),
            A("ownership", "enum", "OWNED | CONSIGNED"),
            A("specific_cost", "numeric(38,12)", "specific-cost input"),
            A("last_transaction_id / customer_ref", "uuid / text", "projection provenance and boundary reference"),
        ],
        notes=["Projection must equal latest serial history and ledger detail; direct updates are rejected by trigger."],
    ),
    E(
        eid="SerialEvent", domain="traceability", kind="ledger_fact",
        purpose="Append-only serial movement/status history; supports traceability, returns and audit.",
        tables=["traceability.serial_number_history"],
        api=["/api/v1/serials/{serial_id}/history"],
        identity="Append-only; key (id, occurred_at) for range partitioning.",
        natural=["(tenant_id, id, occurred_at) partition PK; (serial_id, occurred_at, event) is a query key, not unique"],
        attrs=[
            A("serial_id", "uuid", "serial identity"),
            A("inventory_transaction_id / inventory_transaction_line_id", "uuid", "logical ledger links"),
            A("event", "enum", "RECEIVED | MOVED | COMMITTED | RELEASED | FULFILLED | RETURNED | ADJUSTED | SCRAPPED"),
            A("from_location_id / from_bin_id / from_status_id", "uuid", "previous projection"),
            A("to_location_id / to_bin_id / to_status_id", "uuid", "next projection"),
            A("ownership / customer_ref / occurred_at", "enum / text / timestamptz", "ownership snapshot and external reference"),
        ],
        erd=False,
        notes=["Partitioned monthly (as-built: six months created at migration; P4-4a/0043 adds a DEFAULT partition, month maintenance function and seeded job)."],
    ),
    # ---- ledger
    E(
        eid="InventoryTransaction", domain="ledger", kind="ledger_fact",
        purpose="Immutable posting header: one posting command = one transaction, with source provenance, dates, totals and idempotency/reversal links.",
        tables=["inventory_ledger.inventory_transaction"],
        api=["/api/v1/inventory-transactions", "/api/v1/inventory-transactions/{id}"],
        identity="UUID id; unique (tenant_id, ledger_sequence); partial unique (tenant_id, reversal_of_transaction_id).",
        natural=["(tenant_id, ledger_sequence)", "partial unique (tenant_id, idempotency_key) when set"],
        attrs=[
            A("transaction_type", "code", "T-01..T-30 posting type; drives GL intent and document provenance"),
            A("transaction_date / posting_at", "date / timestamptz", "business-effective date vs commit instant"),
            A("ledger_sequence", "integer", "monotonic per tenant; costing order is (transaction_date, ledger_sequence)"),
            A("source_doc_type / source_doc_id", "text / uuid", "polymorphic source: validated against platform.source_document_type since 0042 (legacy free-text columns retained during the compatibility window); source_line_ref lives on the line"),
            A("reversal_of_transaction_id / reversal_reason", "uuid / text", "one reversal per transaction; corrections are replacement facts"),
            A("fiscal_period_id", "uuid", "finance-boundary period gate"),
            A("currency_code / exchange_rate", "text / numeric(38,12)", "valuation is base currency; txn currency preserved"),
            A("total_qty_base / total_value_base", "numeric(38,12)", "header totals; must equal line sums"),
            A("is_backdated / backdated_original_date / period_shifted / cost_estimated", "bool / date / bool / bool", "temporal and estimate flags"),
            A("idempotency_key / import_batch_id / correlation_id / memo", "text / uuid / uuid / text", "replay, import, trace"),
        ],
        notes=["Append-only: UPDATE/DELETE denied. Posted document state is held by source doc, not this table."],
    ),
    E(
        eid="InventoryTransactionLine", domain="ledger", kind="ledger_fact",
        purpose="Signed movement per posting dimension key: quantity, value, movement classification, item/location/status/ownership/lot/serial and source line.",
        tables=["inventory_ledger.inventory_transaction_line"],
        api=["/api/v1/inventory-transactions/{id}/lines"],
        identity="UUID id; unique (tenant_id, inventory_transaction_id, line_number).",
        natural=["(tenant_id, inventory_transaction_id, line_number)"],
        attrs=[
            A("inventory_transaction_id / line_number", "uuid / int", "header + order"),
            A("item_id / location_id / inventory_status_id", "uuid", "posting key dimensions"),
            A("ownership", "enum", "canonical: OWNED | CONSIGNED; as-built line CHECK also permits legacy IN_TRANSIT (normalise to qty_class)"),
            A("qty_class", "enum", "ON_HAND | IN_TRANSIT"),
            A("lot_id / serial_id", "uuid", "numbered identity when applicable"),
            A("uom_id / qty_uom / conversion_factor / qty_base", "uuid / numeric / numeric / numeric", "signed base quantity; base UoM is ledger unit"),
            A("value_base / value_txn / unit_cost", "numeric(38,12)", "signed base/txn value and cost"),
            A("movement_type / movement_direction", "enum / enum", "30 movement types; IN | OUT"),
            A("reason_code_id / source_line_ref", "uuid / text", "adjustment reason and source-line trace"),
            A("cost_object_id / cost_estimated / transaction_date", "uuid / bool / date", "cost scope, estimate flag, denormalised date for scans"),
        ],
        notes=["As-built: line ownership CHECK permits IN_TRANSIT; the model normalises in-transit to qty_class. Keep one interpretation in any target."],
    ),
    E(
        eid="InventoryTransactionDetail", domain="ledger", kind="ledger_fact",
        purpose="Physical breakdown of a line by bin/lot/serial/status/ownership. For bin-managed stock, detail sums to the line; detail is the only bin-level movement fact.",
        tables=["inventory_ledger.inventory_transaction_detail"],
        api=["/api/v1/inventory-transactions/{id}/details"],
        identity="UUID id; as-built no natural unique key (target: unique per line + breakdown).",
        natural=["target: (tenant_id, line_id, bin/lot/serial/status/ownership) NULLS NOT DISTINCT"],
        attrs=[
            A("inventory_transaction_line_id / inventory_transaction_id", "uuid", "parent line and header (header link is logical)"),
            A("bin_id / lot_id / serial_id / inventory_status_id / ownership", "uuid / uuid / uuid / uuid / enum", "physical split dimensions"),
            A("qty_base / value_base", "numeric(38,12)", "signed split; sum over details = line"),
            A("transaction_date", "date", "denormalised for partition scans"),
        ],
        notes=["As-built lacks the unique detail key and detail-sum constraint; add both before relying on detail as the physical fact."],
    ),
    # ---- positions
    E(
        eid="InventoryBalance", domain="position", kind="state_projection",
        purpose="Canonical on-hand position per stock key: materialised from ledger; availability and aggregate quantities",
        tables=["inventory_ledger.inventory_balance"],
        api=["/api/v1/inventory/balances", "/api/v1/inventory/availability"],
        identity="UUID id; unique NULLS NOT DISTINCT (tenant,item,location,status,ownership,qty_class,lot,serial).",
        natural=["(tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, lot_id, serial_id)"],
        attrs=[
            A("item_id / location_id / inventory_status_id", "uuid", "stock key dimensions"),
            A("ownership / qty_class / lot_id / serial_id", "enum / enum / uuid / uuid", "position key remainder"),
            A("qty_on_hand", "numeric(38,12)", "signed; negative allowed only by policy (NetSuite warns/estimates)"),
            A("qty_committed / qty_available", "numeric(38,12)", "committed >= 0; available = GREATEST(on_hand - committed, 0), DB-generated"),
            A("qty_on_order / qty_backordered", "numeric(38,12)", "read-model values from documents/commitments"),
            A("value_base / last_ledger_sequence / last_posting_at", "numeric / integer / timestamptz", "value cache; ledger attribution; as-built sequence is INTEGER (target BIGINT)"),
        ],
        notes=["Read model, not source of truth. Rebuild rule: ON_HAND qty = sum(signed ledger lines) for key; committed = sum(qty_committed - qty_fulfilled - released_qty) over ACTIVE/PARTIALLY_FULFILLED commitments."],
    ),
    E(
        eid="InventoryBalanceBin", domain="position", kind="state_projection",
        purpose="Per-bin on-hand projection, quantity only (no value, commitment, availability or cost).",
        tables=["inventory_ledger.inventory_balance_bin"],
        api=["/api/v1/inventory/balances/by-bin"],
        identity="UUID id; unique NULLS NOT DISTINCT (tenant,item,location,bin,status,ownership,lot,serial).",
        natural=["(tenant_id, item_id, location_id, bin_id, inventory_status_id, ownership, lot_id, serial_id)"],
        attrs=[
            A("item_id / location_id / bin_id", "uuid", "bin position"),
            A("inventory_status_id / ownership / lot_id / serial_id", "uuid / enum / uuid / uuid", "remaining dimensions"),
            A("qty_on_hand / last_ledger_sequence", "numeric / integer", "on-hand only; derived from transaction_detail"),
        ],
        notes=["Sum over bins (by non-bin key) must equal the corresponding InventoryBalance on_hand."],
    ),
    E(
        eid="InventoryBalanceLot", domain="position", kind="state_projection",
        purpose="Per-lot quantity projection with expiry and committed qty; supports FEFO/expiry and lot availability reads.",
        tables=["inventory_ledger.inventory_balance_lot"],
        api=["/api/v1/inventory/balances/by-lot", "/api/v1/numbered-inventory/fefo-plan"],
        identity="UUID id; unique (tenant,item,location,lot,status,ownership).",
        natural=["(tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership)"],
        attrs=[
            A("item_id / location_id / lot_id / inventory_status_id / ownership", "uuid / uuid / uuid / uuid / enum", "lot position key"),
            A("qty_on_hand / qty_committed", "numeric(38,12)", "quantity projection"),
            A("expiry_date", "date", "denormalised from lot for FEFO scans"),
        ],
        notes=["As-built qty_committed update is incomplete; make one writer/rebuild rule."],
    ),
    E(
        eid="InventoryInTransit", domain="position", kind="state_projection",
        purpose="Per-transfer-order-line in-transit read model (qty and value between fulfil and receipt).",
        tables=["inventory_ledger.inventory_in_transit"],
        api=["/api/v1/inventory/in-transit", "/api/v1/transfer-orders/{id}"],
        identity="UUID id; unique (tenant, transfer_order_line_id).",
        natural=["(tenant_id, transfer_order_line_id)"],
        attrs=[
            A("transfer_order_line_id", "uuid", "TO line identity"),
            A("item_id / from_location_id / to_location_id", "uuid", "movement context"),
            A("qty_in_transit / value_base", "numeric(38,12)", "must equal TO line fulfilled - received; value moves with stock"),
            A("fulfilled_at / expected_receipt_date / status", "timestamptz / date / enum", "IN_TRANSIT | PARTIALLY_RECEIVED | RECEIVED"),
        ],
        notes=[
            "As-built in-transit is represented both here and as InventoryBalance(qty_class=IN_TRANSIT). Pick one authoritative quantity (recommend ledger balance) and derive this row for TO views.",
            "As-built status writes are IN_TRANSIT and PARTIALLY_RECEIVED; RECEIVED is declared/design-only and is never set by current code.",
        ],
    ),
    E(
        eid="InventoryCommitment", domain="position", kind="state_projection",
        purpose="Reservation of stock to a demand line (sales/work order/transfer/other), with fulfilled/backordered/released quantities.",
        tables=["inventory_ledger.inventory_commitment"],
        api=["/api/v1/inventory/commitments"],
        identity="UUID id; zero or one ACTIVE commitment per (tenant, source_type, source_line_ref).",
        natural=["(tenant_id, source_type, source_line_ref)"],
        attrs=[
            A("source_type / source_line_ref / external_ref", "enum / text / text", "SALES_ORDER | WORK_ORDER | TRANSFER_ORDER | OTHER; source line identity"),
            A("item_id / location_id / inventory_status_id / ownership", "uuid / uuid / uuid / enum", "commitment key"),
            A("qty_committed / qty_fulfilled / qty_backordered / released_qty", "numeric(38,12)", "commit qty > 0; fulfilled <= committed"),
            A("status", "enum", "ACTIVE | PARTIALLY_FULFILLED | FULFILLED | RELEASED"),
            A("priority / required_by_date", "int / date", "allocation order and due date"),
            A("committed_at / released_at", "timestamptz", "commitment timestamps"),
        ],
        notes=["As-built: `expires_at` and `source_ref` are accepted by DTO but not stored. Design before use."],
    ),
    E(
        eid="CommitmentAllocation", domain="position", kind="state_projection",
        purpose="Optional physical allocation of a commitment to bin/lot/serial (picking hint/reservation detail); not a cost or availability dimension.",
        tables=["inventory_ledger.inventory_commitment_allocation"],
        api=["not exposed: internal only"],
        identity="Target primary key (tenant, commitment_id, allocation_seq); as-built this is a unique constraint with no PK.",
        natural=["(tenant_id, commitment_id, allocation_seq)"],
        attrs=[
            A("commitment_id / allocation_seq", "uuid / int", "owner + version of allocation plan"),
            A("bin_id / lot_id / serial_id", "uuid", "optional physical allocation; serial unique while active"),
            A("qty", "numeric(38,12)", "sum of active allocations <= commitment"),
            A("released_at", "timestamptz", "release timestamp"),
        ],
        notes=["NetSuite parity: allocation by bin is an extension. Keep as optional hint unless a documented requirement promotes it to a constrained reservation."],
    ),
    # ---- documents
    E(
        eid="InventoryAdjustment", domain="document", kind="document",
        purpose="Incremental signed adjustment document (T-07) for quantity/value correction or write-off; required path for numbered items.",
        tables=["inventory_ledger.inventory_adjustment", "inventory_ledger.inventory_adjustment_line"],
        api=["/api/v1/inventory-adjustments", "/api/v1/inventory-adjustments/{id}/{submit,post,reverse,void}"],
        identity="Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("header.document_number / status / transaction_date", "text / enum / date", "DRAFT | PENDING_APPROVAL | APPROVED | POSTED | REVERSED | VOID"),
            A("header.posted_transaction_id", "uuid", "one ledger transaction per document (unique in target)"),
            A("header.reason_code_id / adjustment_account_ref / adjustment_source", "uuid / text / enum", "MANUAL | IMPORT | COUNT | CONSIGNED"),
            A("line.item_id / location_id / inventory_status_id / ownership", "uuid / uuid / uuid / enum", "posting key; ownership is OWNED | CONSIGNED"),
            A("line.bin_id / lot_id / serial_id / uom_id", "uuid", "physical split, numbering and UoM"),
            A("line.qty_delta / unit_cost / value_delta", "numeric(38,12)", "signed qty; value computed or entered"),
            A("line.reason_code_id / memo", "uuid / text", "line reason override / audit"),
        ],
        notes=["`qty_delta != 0` should be enforced. Serial/lot items must use incremental adjustments, never worksheets."],
    ),
    E(
        eid="InventoryTransfer", domain="document", kind="document",
        purpose="One-step physical transfer between two locations (T-09), value conserved; no in-transit state.",
        tables=["inventory_ledger.inventory_transfer", "inventory_ledger.inventory_transfer_line"],
        api=["/api/v1/inventory-transfers", "/api/v1/inventory-transfers/{id}/{post,reverse,void}"],
        identity="Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("header.status / transaction_date / posted_transaction_id", "enum / date / uuid", "DRAFT..POSTED..REVERSED..VOID"),
            A("header.from_location_id / to_location_id", "uuid", "distinct locations, same tenant/legal entity"),
            A("line.item_id / uom_id / qty", "uuid / uuid / numeric", "qty > 0"),
            A("line.bin_from_id / bin_to_id", "uuid", "bin move within/at locations"),
            A("line.lot_id / serial_ids / inventory_status_id / ownership", "uuid / uuid[] / uuid / enum", "numbered identity and status"),
        ],
        notes=["A transfer posts offsetting source/destination lines; value nets zero; no COGS."],
    ),
    E(
        eid="TransferOrder", domain="document", kind="document",
        purpose="Multi-step transfer order: approval commits source stock; fulfilment moves to in-transit; receipt moves to destination on-hand; no COGS.",
        tables=["inventory_ledger.transfer_order", "inventory_ledger.transfer_order_line", "inventory_ledger.transfer_order_stage_link"],
        api=["/api/v1/transfer-orders", "/api/v1/transfer-orders/{id}/{submit,approve,fulfil,receive,close}"],
        identity="Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("header.status", "enum", "as-built: DRAFT | PENDING_APPROVAL | APPROVED | FULFILLED | CLOSED | CANCELLED; partial/header RECEIVED states are not written"),
            A("header.fulfilment_status", "enum", "as-built: PENDING -> FULFILLED; PARTIALLY_FULFILLED is design/target only"),
            A("header.receipt_status", "enum", "as-built: PENDING -> PARTIALLY_RECEIVED -> CLOSED; RECEIVED is design/target only"),
            A("header.from_location_id / to_location_id / in_transit_ownership", "uuid / uuid / enum", "SOURCE | DESTINATION"),
            A("header.posted_transaction_id / approved_at / closed_at", "uuid / timestamptz", "column exists but no as-built writer sets posted_transaction_id; stage links must be added (M-14)"),
            A("line.item_id / uom_id / qty_requested", "uuid / uuid / numeric", "requested quantity"),
            A("line.qty_committed / qty_fulfilled / qty_in_transit / qty_received / qty_closed", "numeric(38,12)", "derived progression; in_transit = fulfilled - received"),
            A("line.bin_from_id / bin_to_id / lot_id / serial_ids / required_by_date", "uuid / array / date", "physical identities and due date"),
            A("stage_link.role / line_number / inventory_transaction_id / qty", "link", "M-14/D-09 (0037): one transfer_order_stage_link row per TO line and stage role (FULFILL/RECEIPT), linking the line to its T-10/T-11 transaction; source_doc_type/source_doc_id kept as provenance. Replaces the single posted_transaction_id as the multi-stage authority."),
        ],
        notes=[
            "As-built header status: DRAFT -> PENDING_APPROVAL -> APPROVED -> FULFILLED -> CLOSED; DRAFT or PENDING_APPROVAL -> CANCELLED. Any fulfil call sets header FULFILLED and fulfilment_status FULFILLED; PARTIALLY_FULFILLED is accepted by a guard but never written. Receipt sets receipt_status PARTIALLY_RECEIVED on every call; RECEIVED is never written. close has no status guard (any state -> CLOSED) and receive has no header-state guard either; close can leave in-transit qty > 0.",
            "As-built allows partial line fulfilment/receipt; NetSuite normally requires whole-line processing. Either constrain or record as a deliberate extension.",
            "No as-built writer sets transfer_order.posted_transaction_id; fulfilment and receipt transactions are only discoverable via source_doc_type='TRANSFER_ORDER' + source_doc_id. Add explicit stage links (M-14).",
        ],
    ),
    E(
        eid="InventoryWorksheet", domain="document", kind="document",
        purpose="Absolute quantity reset document (T-08): system_qty vs new_qty; prohibited for numbered, consigned and inactive stock; group-average rejected at post.",
        tables=["inventory_ledger.inventory_worksheet", "inventory_ledger.inventory_worksheet_line"],
        api=["/api/v1/inventory-worksheets", "/api/v1/inventory-worksheets/{id}/{submit,post,reverse,void}"],
        identity="Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("header.status / transaction_date / posted_transaction_id", "enum / date / uuid", "standard document lifecycle"),
            A("header.worksheet_type / default_account_ref / count_date", "text / text / date", "worksheet_type is always ABSOLUTE (validated at create/PATCH/post; invalid -> 422 INVALID_WORKSHEET_TYPE)"),
            A("line.item_id / location_id / inventory_status_id / ownership / uom_id", "uuid / uuid / uuid / text / uuid", "posting key; ownership exists since 0035 (NOT NULL default OWNED; API rejects CONSIGNED/non-OWNED; hidden from DTO); uom_id exists since 0035 (nullable, not populated by writer, omitted from DTO)"),
            A("line.bin_id / lot_id / serial_id", "uuid", "physical identity; lot_id/serial_id must stay null (422 PROHIBITED_WORKSHEET_ITEM); bin_id accepted"),
            A("line.system_qty / new_qty / variance_qty", "numeric(38,12)", "app-computed plain columns (variance_qty is NOT GENERATED STORED); new_qty >= 0; snapshot at line create; post re-reads live on-hand and rejects drift > tolerance (409 WORKSHEET_SNAPSHOT_DRIFT)"),
            A("line.unit_cost / reason_code_id", "numeric / uuid", "valuation input and audit reason"),
        ],
        notes=[
            "Do not treat as an alternative path for counts or serial/lot adjustments. As-built (P4-5a service/ledger guards, no DB trigger/CHECK): lot/serial lines and lot/serial-numbered items, consigned/non-OWNED ownership, inactive items and >1,000 lines are rejected at create/PATCH/post and in every non-reversal T-08 posting (422 PROHIBITED_WORKSHEET_ITEM / 422 WORKSHEET_LINE_LIMIT_EXCEEDED); worksheet_type is validated to ABSOLUTE.",
            "Single-step posting is allowed from DRAFT/PENDING_APPROVAL/APPROVED (submit is informational; no /approve route; inventory.worksheet.approve scope is unused - SoD residual). Post rejects snapshot drift (409 WORKSHEET_SNAPSHOT_DRIFT; optional tolerance default 1e-12; DRAFT refreshes via PATCH lines or void/recreate; no /refresh route).",
            "Group-average items remain rejected only at post (409 COSTING_ERROR); LIFO/FIFO worksheets use normal layer costing (no NetSuite-style averaging; FS-05 multi-layer cost-entry uniqueness limitation recorded). ownership is implicit OWNED in the API and uom_id is unpopulated; both are omitted from WorksheetLineOut (M-15 columns exist since 0035). Every quantity read still needs a UoM under INV-13.",
        ],
    ),
    E(
        eid="InventoryDistribution", domain="document", kind="document",
        purpose="Bootstrap distribution of pre-existing UNALLOCATED stock to real locations; not a recurring transfer.",
        tables=["inventory_ledger.inventory_distribution", "inventory_ledger.inventory_distribution_line"],
        api=["/api/v1/inventory/distributions", "/api/v1/inventory/distributions/{id}/{approve,post,reverse}"],
        identity="Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("header.status / transaction_date / posted_transaction_id / posted_at", "enum / date / uuid / timestamptz", "DRAFT..POSTED..REVERSED"),
            A("header.distribution_mode / bootstrap_mode", "enum / bool", "SIMPLE | MANUAL; bootstrap-only"),
            A("line.item_id / to_location_id / inventory_status_id", "uuid", "destination key (source is UNALLOCATED)"),
            A("line.bin_id / lot_id / serial_id / qty / unit_cost", "uuid / numeric", "destination physical identity, qty > 0"),
        ],
        notes=["After completion, no balance may remain at UNALLOCATED and later postings must not use it."],
    ),
    E(
        eid="ImportBatch", domain="document", kind="document",
        purpose="Bulk import orchestration with per-row state/errors; target: each row produces one idempotent posting command and records its transaction id.",
        tables=["inventory_ledger.import_batch", "inventory_ledger.import_batch_row"],
        api=["/api/v1/imports", "/api/v1/imports/{id}/{validate,post,retry,rows}"],
        identity="Batch UUID id; unique (tenant, idempotency_key); row unique (tenant, batch, row_number).",
        natural=["(tenant_id, idempotency_key)", "(tenant_id, batch_id, row_number)"],
        attrs=[
            A("batch.import_type / status", "enum", "OPENING_BALANCE | ADJUSTMENT | COUNT | ITEM | PRICE | OPENING_SERIAL; UPLOADED..POSTED|PARTIAL|FAILED"),
            A("batch.row_count / success_count / error_count", "int", "progress counters"),
            A("batch.idempotency_key / options / timestamps", "text / jsonb / timestamptz", "replay and audit"),
            A("row.row_number / raw_row / status", "int / jsonb / enum", "PENDING | VALID | INVALID | POSTED | FAILED"),
            A("row.error_code / error_detail / entity_type / entity_id", "text / text / text / uuid", "per-row failure and resolution"),
            A("row.inventory_transaction_id", "uuid", "must point to the row's posted transaction (currently unused)"),
        ],
        notes=["As-built `post_import` marks rows/batch POSTED after creating DRAFT adjustments without posting them. Treat as a must-fix before this entity can claim imported stock."],
    ),
    E(
        eid="InventoryReasonCode", domain="document", kind="reference",
        purpose="Coded adjustment/count/scrap/return/status/transfer reason with optional account reference.",
        tables=["inventory_ledger.inventory_reason_code"],
        api=["/api/v1/inventory-reason-codes"],
        identity="UUID id; unique (tenant, reason_type, code).",
        natural=["(tenant_id, reason_type, code)"],
        attrs=[
            A("code / name", "text", "reason identity"),
            A("reason_type", "enum", "ADJUSTMENT | COUNT | SCRAP | RETURN | STATUS_CHANGE | TRANSFER"),
            A("account_ref", "text", "opaque finance reference snapshotted into intent"),
            A("is_system / is_active", "bool", "seed and lifecycle"),
        ],
        erd=False,
    ),
    # ---- counts
    E(
        eid="CountPlan", domain="counts", kind="document",
        purpose="Recurring count template: cadence, filters, blind/approval flags; generates count executions.",
        tables=["counts.count_plan", "counts.count_plan_filter"],
        api=["/api/v1/count-plans", "/api/v1/count-plans/{id}/{pause,resume,archive,generate}"],
        identity="UUID id; unique (tenant, code).",
        natural=["(tenant_id, code)"],
        attrs=[
            A("code / name / status", "text / enum", "ACTIVE | PAUSED | ARCHIVED"),
            A("frequency / next_run_date / last_run_at", "enum / date / timestamptz", "DAILY | WEEKLY | MONTHLY | QUARTERLY | ADHOC"),
            A("blind_count / approval_required / include_zero_qty", "bool", "execution defaults"),
            A("filter.filter_type / filter_operator / value_text / value_uuid / sort_order", "enum / enum / text / uuid / int", "INCLUDE/EXCLUDE scope filters"),
        ],
        notes=["No time-of-day or work-window fields: plan cadence is date-based. The 11pm-1am / 8am ET instruction was a work-session window, not a count-plan requirement."],
    ),
    E(
        eid="InventoryCount", domain="counts", kind="document",
        purpose="Count execution document: frozen snapshot, capture, review/approval, recount, variance posting.",
        tables=["counts.inventory_count"],
        api=["/api/v1/inventory-counts", "/api/v1/inventory-counts/{count_id}/{start,lines,recount,submit,approve,reject,post,snapshot,variance}"],
        identity="UUID id; unique (tenant, count_number); partial unique posted_transaction_id.",
        natural=["(tenant_id, count_number)"],
        attrs=[
            A("count_number / count_plan_id / count_type", "text / uuid / enum", "MANUAL | CALCULATED | CYCLE (CYCLE generated from plans)"),
            A("status", "enum", "DRAFT | OPEN | COUNTING | PENDING_REVIEW | APPROVED | REJECTED | POSTED | CANCELLED"),
            A("count_date / snapshot_at / count_round", "date / timestamptz / int", "business date, snapshot instant, round"),
            A("blind_count / approval_required", "bool / bool", "review policy (approval_request_id is a derived API field from platform.approval_request, not an inventory_count column)"),
            A("variance_account_ref / recalc_snapshot_on_reject", "text / bool", "posting and reject behaviour"),
            A("approved_at / approved_by / posted_transaction_id / reason", "timestamptz / uuid / uuid / text", "approval and posting evidence"),
        ],
        lifecycle=["DRAFT", "OPEN", "COUNTING", "PENDING_REVIEW", "APPROVED", "POSTED", "REJECTED", "CANCELLED"],
        notes=[
            "As built (D-05/D-15): approval auto-posts when counts.post_on_approve=true (default); owned variance posts one signed T-20 COUNT_VARIANCE, consigned variance posts T-23 CONSIGNED_ADJUST (never T-20) in the same savepoint; a zero-variance count ends POSTED with posted_transaction_id = NULL.",
            "Group-average items are rejected for both T-20 and T-23 count posting (409 PROHIBITED_COUNT_TYPE, reason GROUP_AVERAGE_WORKSHEET_PROHIBITED). NetSuite may create one positive and one negative variance adjustment; the repo deliberately posts one signed transaction per ownership class (documented simplification).",
        ],
    ),
    E(
        eid="InventoryCountLine", domain="counts", kind="document",
        purpose="A count expectation + observed quantity for one exact stock position (item/location/bin/lot/serial/status/ownership).",
        tables=["counts.inventory_count_line"],
        api=["/api/v1/inventory-counts/{count_id}/lines"],
        identity="UUID id; unique position per count NULLS NOT DISTINCT + line_number.",
        natural=["(tenant_id, count_id, item, location, bin, lot, serial, status, ownership)"],
        attrs=[
            A("inventory_count_id / line_number", "uuid / int", "owner and order"),
            A("item_id / location_id / bin_id / lot_id / serial_id / inventory_status_id / ownership", "uuid / enum", "position key"),
            A("qty_class", "enum", "target addition: ON_HAND only; as-built count line/snapshot have no qty_class (M-17; GAP G-11)"),
            A("uom_id", "uuid", "capture UoM (present in DB, missing from CountLineOut)"),
            A("snapshot_qty / counted_qty / variance_qty", "numeric(38,12)", "variance generated = counted - snapshot; counted >= 0"),
            A("count_status / counted_by / counted_at / notes", "enum / uuid / timestamptz / text", "PENDING | COUNTED | RECOUNT_REQUIRED | APPROVED | REJECTED"),
        ],
        notes=["No value fields on the line; value is derived at posting time from costing. Lot/serial positions are supported on counts (unlike worksheets); serial lines allow only counted qty 0 or 1. Keep UoM on every read."],
    ),
    E(
        eid="CountSnapshot", domain="counts", kind="ledger_fact",
        purpose="Immutable revision of the expected on-hand/value snapshot captured at count start or recalculation.",
        tables=["counts.inventory_count_snapshot"],
        api=["/api/v1/inventory-counts/{count_id}/snapshot"],
        identity="Append-only rows; as-built unique (tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id, serial_id, inventory_status_id, ownership, snapshot_at). No monotonic revision column.",
        natural=["(tenant_id, count_id, item, location, bin, lot, serial, status, ownership, snapshot_at)"],
        attrs=[
            A("inventory_count_id / item_id / location_id / bin_id / lot_id / serial_id", "uuid", "count and position"),
            A("inventory_status_id / ownership", "uuid / enum", "remaining position dimensions"),
            A("qty_class", "enum", "target addition: ON_HAND only; as-built snapshot has no qty_class (M-17; GAP G-11)"),
            A("uom_id", "uuid", "target addition required by INV-13 and M-01: snapshot quantity must carry its capture UoM; absent in the as-built table"),
            A("snapshot_qty / snapshot_value_base", "numeric(38,12)", "expected quantity and value"),
            A("snapshot_ledger_sequence / snapshot_at", "integer / timestamptz", "ledger watermark and observation time (as-built INTEGER; target BIGINT)"),
            A("recalculated_from_id", "uuid", "append-only revision chain"),
        ],
        notes=[
            "Do not mutate; recalculation inserts a new revision linked via recalculated_from_id.",
            "As-built has no uom_id and no explicit revision number; G-10/M-01 add uom_id. Backfill of historical rows conflicts with the append-only trigger — see the corrected Phase 2 exception path in the gap plan.",
        ],
    ),
    E(
        eid="CountRecount", domain="counts", kind="ledger_fact",
        purpose="Append-only recount attempt for a count line.",
        tables=["counts.inventory_count_recount"],
        api=["/api/v1/inventory-counts/{count_id}/recount"],
        identity="UUID id; unique (tenant, count_line_id, attempt).",
        natural=["(tenant_id, count_line_id, attempt)"],
        attrs=[
            A("inventory_count_line_id / attempt", "uuid / int", "owner and attempt number"),
            A("counted_qty / counted_by / counted_at", "numeric / uuid / timestamptz", "recount observation"),
            A("variance_qty / notes", "numeric / text", "variance and explanation"),
        ],
        erd=False,
    ),
    # ---- costing
    E(
        eid="ItemCost", domain="costing", kind="state_projection",
        purpose="Current cost state for one cost object: item x (location or location-costing-group) x optional lot/serial.",
        tables=["costing.item_cost"],
        api=["/api/v1/costs/item-costs", "/api/v1/costs/valuation", "/api/v1/group-average-balances"],
        identity="UUID id; unique NULLS NOT DISTINCT (tenant,item,location,location_costing_group,lot,serial).",
        natural=["(tenant_id, item_id, location_id, location_costing_group_id, lot_id, serial_id)"],
        attrs=[
            A("costing_method", "enum", "AVERAGE | FIFO | LIFO | GROUP_AVERAGE | STANDARD | SPECIFIC | LOT"),
            A("qty_on_hand / value_base / avg_cost", "numeric(38,12)", "running quantity/value/unit cost"),
            A("last_purchase_price / last_cost_ledger_seq", "numeric / bigint", "fallback estimate and ledger watermark"),
            A("status / cost_provisional", "enum / bool", "CURRENT | PENDING_RECALC | UNDERWATER"),
            A("item_id / location_id / location_costing_group_id / lot_id / serial_id", "uuid", "cost object identity"),
        ],
        notes=[
            "Cost method vocabulary must be unified with ItemInventoryPolicy (as-built 7 vs 6: LOT missing from item master).",
            "P4-1 / D-07 (migration 0041): the group-average cost object is the canonical `(item, location_costing_group)` row with `location_id NULL`; `GET /api/v1/group-average-balances` is derived from these rows. The repo-only `group_average_balance` mirror entity/store was removed (NetSuite Group Average Costing keeps one average cost per item across the group locations; no group-balance record).",
        ],
    ),
    E(
        eid="CostLayer", domain="costing", kind="state_projection",
        purpose="FIFO/LIFO/specific cost layer with remaining quantity/value and source transaction line.",
        tables=["costing.cost_layer"],
        api=["/api/v1/costs/item-costs/{item_cost_id}/layers", "/api/v1/costs/valuation/by-layer"],
        identity="UUID id; unique (tenant, item_cost_id, layer_seq).",
        natural=["(tenant_id, item_cost_id, layer_seq)"],
        attrs=[
            A("item_cost_id / layer_seq / layer_date", "uuid / bigint / date", "cost object, order and effective date"),
            A("source_inventory_transaction_line_id / derived_from_layer_id", "uuid", "source fact / transferred layer"),
            A("qty_original / qty_remaining / unit_cost / value_remaining", "numeric(38,12)", "0 <= remaining <= original; value remaining >= 0"),
            A("status / estimated", "enum / bool", "OPEN | EXHAUSTED | REVALUED; estimate flag"),
        ],
        notes=["Layer remaining must reconcile to ItemCost quantity/value; transfers move value without creating company-level value."],
    ),
    E(
        eid="CostLayerConsumption", domain="costing", kind="ledger_fact",
        purpose="Append-only record of how a consuming transaction line consumed a cost layer.",
        tables=["costing.cost_layer_consumption"],
        api=["/api/v1/costs/item-costs/{item_cost_id}/consumption"],
        identity="Append-only; (id, created_at) partition key; unique (tenant, cost_layer_id, consumption_seq, created_at) in as-built.",
        natural=["(tenant_id, cost_layer_id, consumption_seq, created_at)"],
        attrs=[
            A("cost_layer_id / consuming_transaction_line_id", "uuid", "source layer and consuming fact"),
            A("qty / value / consumption_seq", "numeric / bigint", "consumed quantity and value"),
            A("cost_ledger_entry_id", "uuid", "value journal linkage (logical)"),
        ],
        erd=False,
    ),
    E(
        eid="CostLedgerEntry", domain="costing", kind="ledger_fact",
        purpose="Append-only cost/value journal: one value effect per inventory movement (or value-only run), with layer and cost-object attribution.",
        tables=["costing.cost_ledger_entry"],
        api=["/api/v1/costs/valuation", "/api/v1/costs/pending-recalculations"],
        identity="Append-only; key (id, effective_date) for range partitioning; unique (tenant, entry_seq, effective_date) and (tenant, line, movement_type, cost_run_id, effective_date).",
        natural=["(tenant_id, entry_seq, effective_date)"],
        attrs=[
            A("inventory_transaction_id / inventory_transaction_line_id", "uuid", "ledger fact linkage (logical)"),
            A("item_cost_id / layer_id / cost_run_id", "uuid", "cost object, layer and optional recalculation run"),
            A("movement_type / qty_delta / unit_cost / value_delta", "enum / numeric", "IN | OUT | ADJUST | VARIANCE | REVALUE | LANDED | COGS_ADJUST | TRANSFER"),
            A("estimated / rounding_residual / effective_date", "bool / bool / date", "estimate and temporal markers"),
            A("fiscal_period_id / period_shifted / reverses_entry_id", "uuid / bool / uuid", "period and reversal"),
        ],
        notes=["Journal must reconcile to ItemCost and to inventory_transaction_line value_base. No updates/deletes."],
    ),
    E(
        eid="LocationCostingGroup", domain="costing", kind="reference",
        purpose="Group of locations sharing one group-average cost; members must share base currency and one location belongs to at most one group.",
        tables=["costing.location_costing_group", "costing.location_costing_group_member"],
        api=["/api/v1/location-costing-groups", "/api/v1/location-costing-groups/{id}/members"],
        identity="UUID id; unique (tenant, code); member unique (tenant, location_id).",
        natural=["(tenant_id, code)"],
        attrs=[
            A("code / name / currency_code", "text", "group identity and shared base currency"),
            A("include_in_transit_value", "bool", "valuation option"),
            A("status / is_active", "enum / bool", "ACTIVE | BALANCING | INACTIVE"),
            A("member.location_id", "uuid", "at most one group per location"),
        ],
        erd=False,
    ),
    E(
        eid="CostVersion", domain="costing", kind="document",
        purpose="Effective-dated standard cost set; owns planned standards, standard costs and rollup runs.",
        tables=["costing.cost_version"],
        api=["/api/v1/cost-versions", "/api/v1/cost-versions/{id}/{approve,activate,planned-standards}"],
        identity="UUID id; unique (tenant, code).",
        natural=["(tenant_id, code)"],
        attrs=[
            A("code / name / status", "enum / text", "PLANNED | ACTIVE | SUPERSEDED"),
            A("effective_from / effective_to", "date", "active window"),
            A("activated_at / activated_by", "timestamptz / uuid", "activation evidence"),
        ],
        notes=["`standard_cost` rows cannot overlap per item/category. As built, activation creates standard_cost rows and emits `standard_cost.revalued` but does NOT create a `cost_revaluation`/T-24; supersede is blocked by the single-ACTIVE guard (M-24)."],
    ),
    E(
        eid="StandardCost", domain="costing", kind="state_projection",
        purpose="Effective standard cost per item/cost category/version plus planned standards and rollup inputs.",
        tables=[
            "costing.standard_cost", "costing.planned_standard_cost", "costing.cost_rollup_run",
            "costing.cost_rollup_line",
        ],
        api=["/api/v1/standard-costs", "/api/v1/cost-rollups", "/api/v1/cost-categories"],
        identity="UUID id; unique (tenant,item,category,version) for standard and planned rows.",
        natural=["(tenant_id, item_id, cost_category_id, cost_version_id)"],
        attrs=[
            A("item_id / cost_category_id / cost_version_id", "uuid", "standard scope"),
            A("unit_cost / effective_from / effective_to / source", "numeric / date / enum", "MANUAL | ROLLUP | IMPORT"),
            A("planned.is_approved / approved_at / source", "bool / timestamptz / enum", "approval before activation"),
            A("rollup.bom_level / old_cost / new_cost / delta / breakdown", "int / numeric / jsonb", "multi-level rollup result"),
        ],
        erd=False,
    ),
    E(
        eid="CostRevaluation", domain="costing", kind="document",
        purpose="Standard-change or cost-correction revaluation document (T-24); value-only posting per item/location/would-be WO.",
        tables=["costing.cost_revaluation", "costing.cost_revaluation_line"],
        api=["/api/v1/cost-revaluations", "/api/v1/cost-revaluations/{id}/{approve,post,reverse}"],
        identity="UUID id; unique (tenant, document_number) in target; line unique per scope.",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("revaluation_type / cost_version_id / scope", "enum / uuid / jsonb", "STANDARD_CHANGE | COST_CORRECTION"),
            A("status / posted_transaction_id / reason / document_number", "enum / uuid / text / text", "document lifecycle and evidence"),
            A("line.item_id / location_id / work_order_id", "uuid", "revaluation scope"),
            A("line.old_cost / new_cost / qty / value_delta", "numeric(38,12)", "value-only delta"),
            A("line.inventory_transaction_id", "uuid", "ledger link for the line"),
        ],
        notes=["As-built transition only flips status and emits an event; target requires a real T-24 posting path."],
    ),
    E(
        eid="LandedCost", domain="costing", kind="document",
        purpose="Actual or estimated landed-cost allocation to received quantities (T-26/T-27), by weight/quantity/amount/per-line; value only, no qty change.",
        tables=[
            "costing.landed_cost", "costing.landed_cost_line", "costing.landed_cost_allocation",
            "costing.estimated_landed_cost_template", "costing.estimated_landed_cost_template_line",
        ],
        api=["/api/v1/landed-costs", "/api/v1/landed-costs/{id}/allocations", "/api/v1/estimated-landed-cost-templates"],
        identity="UUID id; unique (tenant, document_number) in target; allocation unique (landed_line, receipt_line).",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("vendor_id / vendor_bill_id / document_number / transaction_date", "uuid / text / date", "source and date"),
            A("allocation_basis / status / total_amount / currency_code / estimated", "enum / enum / numeric / text / bool", "WEIGHT | QUANTITY | AMOUNT | PER_LINE; DRAFT..POSTED..REVERSED..VOID"),
            A("line.cost_category_id / description / amount / allocation_basis_override", "uuid / text / numeric / enum", "landed cost component"),
            A("allocation.item_receipt_line_id / item_id / qty_basis / weight_basis / amount_basis / allocated_amount", "uuid / numeric", "allocation result; total = line amount"),
            A("allocation.cost_layer_id / cost_ledger_entry_id", "uuid", "resulting layer/journal link"),
        ],
        notes=["Allocate only to posted receipt lines; allocation sum must equal line amount per currency. Estimated and actual should reconcile."],
    ),
    E(
        eid="CogsAdjustment", domain="costing", kind="document",
        purpose="System COGS true-up/recalculation adjustment document (T-25): value-only, item/cost-object/period scoped.",
        tables=["costing.cogs_adjustment", "costing.cogs_adjustment_line"],
        api=["/api/v1/cogs-adjustments", "/api/v1/cogs-adjustments/{id}/{approve,post,reverse}"],
        identity="UUID id; unique (tenant, document_number) in target.",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("adjustment_type / status / reason", "enum / enum / text", "UNDERWATER_TRUE_UP | RECALC | ROUNDING | RETURN_COST"),
            A("source_cost_run_id / posted_transaction_id / total_value_base / document_number", "uuid / uuid / numeric / text", "source run and posting result"),
            A("line.item_id / item_cost_id / original_transaction_line_id / adjusts_period_id", "uuid", "correction scope"),
            A("line.value_delta / estimated / posted_transaction_id", "numeric / bool / uuid", "value correction and posting"),
        ],
        notes=["As-built transition does not post; target must route through one posting service."],
    ),
    E(
        eid="CostVariance", domain="costing", kind="ledger_fact",
        purpose="Purchase-price, production, unbuild, WIP, landed or exchange variance record with amount, account and source references.",
        tables=["costing.cost_variance"],
        api=["/api/v1/cost-variances"],
        erd=False,
        identity="UUID id; no natural key; source fact linkage logical.",
        natural=["target: (tenant, variance_type, source_fact, source_line)"],
        attrs=[
            A("variance_type / amount_base / account_ref / fiscal_period_id", "enum / numeric / text / uuid", "variance classification and finance refs"),
            A("item_id / inventory_transaction_id / inventory_transaction_line_id", "uuid", "item and ledger fact"),
            A("vendor_bill_line_id / work_order_id", "uuid", "boundary references (logical)"),
            A("status / detail", "enum / jsonb", "OPEN | CLOSED; structured evidence"),
        ],
        notes=["Variance rows are value facts, not stock quantities; link them to the same posting/period as the causing document."],
    ),
    E(
        eid="CostCategory", domain="costing", kind="reference",
        purpose="Cost-element taxonomy (material, labour, machine, overhead, freight, duty, other) and templates assigning categories to items.",
        tables=["costing.cost_category", "costing.cost_template", "costing.cost_template_line"],
        api=["/api/v1/cost-categories", "/api/v1/cost-templates"],
        identity="UUID id; unique (tenant, code); template line unique (template, category).",
        natural=["(tenant_id, code)"],
        attrs=[
            A("code / name / category_type", "text / enum", "MATERIAL | LABOR | MACHINE | OVERHEAD | FREIGHT | DUTY | OTHER"),
            A("is_rollup_input / sort_order / is_active", "bool / int / bool", "standard rollup inputs"),
            A("template_line.percentage / fixed_amount / sort_order", "numeric / int", "template weights"),
        ],
        erd=False,
    ),
    # ---- consignment
    E(
        eid="ConsignmentAgreement", domain="consignment", kind="document",
        purpose="Vendor consignment terms plus covered item/location and owned/consigned status pair; consigned qty is owned stock only on consumption/sale.",
        tables=["consigned.consignment_agreement", "consigned.consignment_agreement_item"],
        api=["/api/v1/consignment-agreements", "/api/v1/consignment-agreements/{id}/{activate,suspend,terminate}"],
        identity="UUID id; unique (tenant, agreement_number); item scope unique (agreement,item,location).",
        natural=["(tenant_id, agreement_number)"],
        attrs=[
            A("agreement_number / vendor_id / currency_code", "text / uuid / text", "agreement identity and supplier"),
            A("status / start_date / end_date / payment_trigger", "enum / date / enum", "DRAFT | ACTIVE | SUSPENDED | TERMINATED; ON_CONSUMPTION | ON_SALE"),
            A("terms / approved_by / approved_at", "jsonb / uuid / timestamptz", "terms and approval evidence"),
            A("item.item_id / location_id / consigned_status_id / owned_status_id", "uuid", "coverage and status pair"),
            A("item.unit_cost / min_qty / max_qty / is_active", "numeric / bool", "commercial bounds"),
        ],
        notes=["Consigned stock is not a separate balance table: it is the ledger `ownership='CONSIGNED'` dimension with a consigned status. Never flip ownership via status change."],
    ),
    E(
        eid="ConsignmentOwnershipTransfer", domain="consignment", kind="document",
        purpose="Ownership-event document: receipt into consignment (T-21), consume/sale ownership transfer (T-22) or consigned adjustment (T-23).",
        tables=["consigned.consignment_ownership_transfer", "consigned.consignment_ownership_transfer_line"],
        api=["/api/v1/consignment-transfers", "/api/v1/consignment-transfers/{id}/{submit,approve,post,reverse,void}"],
        identity="UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).",
        natural=["(tenant_id, document_number)"],
        attrs=[
            A("consignment_agreement_id / vendor_id / transfer_type", "uuid / enum", "RECEIPT_TO_CONSIGNED | CONSUME_ON_SALE | RETURN_TO_VENDOR | ADJUST"),
            A("status / transaction_date / external_ref / memo", "enum / date / text / text", "standard document lifecycle"),
            A("vendor_bill_id / posted_transaction_id / reversal_of_transfer_id", "uuid", "payable and reversal linkage"),
            A("line.item_id / location_id / bin_id / lot_id / serial_ids / uom_id", "uuid / array", "physical identity"),
            A("line.from_ownership / to_ownership / from_status_id / to_status_id / qty / unit_cost / value_base", "enum / enum / uuid / numeric", "ownership/status transition pair"),
        ],
    ),
    E(
        eid="ConsignmentConsumption", domain="consignment", kind="ledger_fact",
        purpose="Consumption/value trail (and period key) for consigned stock, tied to ownership transfer, item, location and optional vendor bill.",
        tables=["consigned.consignment_consumption"],
        api=["/api/v1/consignment-consumption", "/api/v1/consigned/balances"],
        identity="UUID id; unique (tenant_id, source_transfer_line_id) as built — one consumption row per source transfer line; not per agreement/item/location/period.",
        natural=["(tenant_id, source_transfer_line_id)"],
        attrs=[
            A("consignment_agreement_id / item_id / location_id / consumption_date / period_key", "uuid / date / text", "consumption scope and accounting period"),
            A("qty_consumed / value_base", "numeric(38,12)", "actual consumed quantity/value"),
            A("source_transfer_id / source_transfer_line_id / vendor_bill_id", "uuid", "causal transfer and payable"),
        ],
        notes=["Should be append-only (as-built: no append-only trigger). Make one source of truth for consigned consumed value. The as-built unique key makes a second consumption correction for the same line impossible without a new source line or schema change."],
    ),
    # ---- crosscut
    E(
        eid="DocumentLink", domain="crosscut", kind="link",
        purpose="Typed provenance edge between a source document/boundary record and a ledger posting or other document. As of P4-3 / 0042 the ledger writes LEDGER_SOURCE (registered source document -> INVENTORY_TRANSACTION) and LEDGER_REVERSAL (original transaction -> reversal transaction) edges; legacy free-text source columns remain during the compatibility window.",
        tables=["platform.document_link"],
        api=["/api/v1/document-links"],
        identity="UUID id; unique (tenant, link_type, from_type, from_id, to_type, to_id).",
        natural=["(tenant_id, link_type, from_type, from_id, to_type, to_id)"],
        attrs=[
            A("link_type", "enum", "CONVERTED_FROM | BILLS | RECEIPT_FOR | REVERSAL_OF | APPLIED_TO | LEDGER_SOURCE | LEDGER_REVERSAL | ..."),
            A("from_type / from_id / to_type / to_id", "text / uuid", "polymorphic ends; LEDGER_SOURCE from_type is a registered source_document_type code; INVENTORY_TRANSACTION is the ledger target type"),
            A("qty / amount_base / created_by", "numeric / uuid", "optional effect amount and actor; ledger edges carry absolute header totals (0 for balanced internal moves / value-only qty)"),
        ],
        notes=[
            "As of 0042: LEDGER_SOURCE from (source_doc_type, source_doc_id) to the posted INVENTORY_TRANSACTION is written in the posting transaction (insert ON CONFLICT DO NOTHING on the natural key); LEDGER_REVERSAL from the original transaction to its reversal is written whenever reversal_of_transaction_id is set. Value-document reversals (COST_REVALUATION_REVERSAL, COGS_ADJUSTMENT_REVERSAL, LANDED_COST_REVERSAL) are compensating documents with their own LEDGER_SOURCE edge, not txn->txn reversals.",
            "Boundary modules adopt the DocumentLink helper (P4-3b): quality holds/releases, count variance/consigned-adjustment, procurement landed-cost bridges, pricing coupons and item type migration write typed links through the shared helper; a posting covered by a domain link gains the ledger provenance edge in addition. Legacy domain links/rows are retained.",
            "P4-3b completion: read-only registry API GET /api/v1/source-document-types and /{code}; tools/provenance_checks.py P-00..P-07 completeness gates; tools/provenance_backfill.py (read-only dry-run, deterministic pre-cutover links only, idempotent --apply); CI provenance-gates; legacy source columns and QUALITY_HOLD:<status> retained through the proposed deprecation window (earliest removal 2027-07-01); posted-link FK enforcement deliberately gate-only; per-tenant registry extension deferred.",
            "Generic link: its edges are (from_type,from_id) and (to_type,to_id), not a fixed ER relationship; it therefore appears as an isolated box in inventory-erd.mmd. Adopt it through the source registry and validated links, not as a static FK.",
        ],
    ),
    E(
        eid="SourceDocumentType", domain="crosscut", kind="reference",
        purpose="Global source-document type registry (D-09 / P4-3, 0042): the registered vocabulary of source_doc_type codes used by ledger provenance edges and the legacy inventory_transaction header; system-seeded, read-only for tenants.",
        tables=["platform.source_document_type"],
        api=[],
        identity="code (text PK): exact legacy source_doc_type string, case-sensitive (e.g. ITEM_RECEIPT, TRANSFER_ORDER, quality.inspection).",
        natural=["code"],
        attrs=[
            A("code", "code", "registered source_doc_type string, 1-64 chars, same shape as the document-link entity-type pattern"),
            A("label / domain", "text", "human label; owning domain INVENTORY | PROCUREMENT | COSTING | MANUFACTURING | WMS | QUALITY | CONSIGNED | SALES"),
            A("description", "text", "what document/posting writes this code (seed documentation)"),
            A("is_active", "bool", "false retires a code for new provenance; historical rows/edges remain readable"),
            A("created_at / updated_at / version", "timestamptz / int", "audit + optimistic version; touch trigger on update"),
        ],
        notes=[
            "Global reference data like currency: no tenant_id, no RLS, no FKs; every tenant reads the same 35 seeded codes. Only the migration/owner writes (runtime role SELECT only when the role exists).",
            "Seeded by migration 0042 from the exhaustive source_doc_type literal inventory of app code at 0041, including quality.inspection and the six WMS_* codes. IMPORT is an adjustment_source, not a source_doc_type; STANDARD is a work-order/assembly type and costing method, not a source type.",
            "Validation: LedgerService.post rejects an unknown code (UNKNOWN_SOURCE_DOCUMENT_TYPE), an inactive code (SOURCE_DOCUMENT_TYPE_INACTIVE) and a source_doc_id without a type (SOURCE_DOCUMENT_TYPE_REQUIRED) with HTTP 422 before writing; a registered type without an id remains a legacy label with no edge.",
            "P4-3b adds the read-only registry API (GET /api/v1/source-document-types, /{code}, scope platform.reference.read); the global 35-code registry remains read-only for tenants, and per-tenant extension is deferred (re-open trigger/design recorded in phase4/provenance.md §11.4.2). Validation/consumption is in app/core/document_links.py; completeness is checked by tools/provenance_checks.py.",
        ],
        erd=False,
    ),
]

# --------------------------------------------------------------------------- relationships
RELATIONSHIPS: list[dict] = [
    # item context
    {"from": "ItemType", "to": "Item", "via": "item_type_id", "type": "one_to_many", "enforcement": "fk", "meaning": "classifies"},
    {"from": "UnitOfMeasure", "to": "Item", "via": "base_uom_id", "type": "one_to_many", "enforcement": "fk", "meaning": "base stock unit"},
    {"from": "ItemCategory", "to": "Item", "via": "item_category_id", "type": "one_to_many", "enforcement": "fk", "meaning": "classifies"},
    {"from": "Item", "to": "ItemInventoryPolicy", "via": "item_id", "type": "one_to_one", "enforcement": "fk", "meaning": "inventory/costing policy"},
    {"from": "Item", "to": "ItemLocationPolicy", "via": "item_id", "type": "one_to_many", "enforcement": "fk", "meaning": "per-location policy"},
    {"from": "Item", "to": "ItemUom", "via": "item_id", "type": "one_to_many", "enforcement": "fk", "meaning": "unit assignments"},
    {"from": "Item", "to": "Lot", "via": "item_id", "type": "one_to_many", "enforcement": "fk", "meaning": "lot identity"},
    {"from": "Item", "to": "Serial", "via": "item_id", "type": "one_to_many", "enforcement": "fk", "meaning": "serial identity"},
    {"from": "Item", "to": "InventoryTransactionLine", "via": "item_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "moved by"},
    {"from": "Item", "to": "InventoryBalance", "via": "item_id", "type": "one_to_many", "enforcement": "logical", "meaning": "has positions"},
    {"from": "Item", "to": "InventoryCommitment", "via": "item_id", "type": "one_to_many", "enforcement": "logical", "meaning": "reserved"},
    {"from": "Item", "to": "ItemCost", "via": "item_id", "type": "one_to_many", "enforcement": "fk", "meaning": "cost object"},
    {"from": "Item", "to": "CostVariance", "via": "item_id", "type": "one_to_many", "enforcement": "fk", "meaning": "variance"},
    # storage
    {"from": "Location", "to": "Location", "via": "parent_id", "type": "one_to_many", "enforcement": "fk", "meaning": "parent/child"},
    {"from": "Location", "to": "Zone", "via": "location_id", "type": "one_to_many", "enforcement": "fk", "meaning": "has zones"},
    {"from": "Location", "to": "Bin", "via": "location_id", "type": "one_to_many", "enforcement": "fk", "meaning": "has bins"},
    {"from": "Location", "to": "InventoryTransactionLine", "via": "location_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "movement at location"},
    {"from": "Location", "to": "InventoryBalance", "via": "location_id", "type": "one_to_many", "enforcement": "logical", "meaning": "has on-hand positions"},
    {"from": "Location", "to": "InventoryBalanceBin", "via": "location_id", "type": "one_to_many", "enforcement": "logical", "meaning": "has bin positions"},
    {"from": "Location", "to": "InventoryBalanceLot", "via": "location_id", "type": "one_to_many", "enforcement": "logical", "meaning": "has lot positions"},
    {"from": "Location", "to": "InventoryCommitment", "via": "location_id", "type": "one_to_many", "enforcement": "logical", "meaning": "reservations at location"},
    {"from": "UnitOfMeasure", "to": "ItemUom", "via": "uom_id", "type": "one_to_many", "enforcement": "fk", "meaning": "assignment UoM"},
    {"from": "UnitOfMeasure", "to": "InventoryTransactionLine", "via": "uom_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "quantity UoM"},
    {"from": "Zone", "to": "Bin", "via": "zone_id", "type": "one_to_many", "enforcement": "fk", "meaning": "groups"},
    {"from": "Bin", "to": "InventoryBalanceBin", "via": "bin_id", "type": "one_to_many", "enforcement": "logical", "meaning": "bin on-hand"},
    {"from": "Bin", "to": "InventoryTransactionDetail", "via": "bin_id", "type": "one_to_many", "enforcement": "logical", "meaning": "bin split"},
    {"from": "InventoryStatus", "to": "InventoryBalance", "via": "inventory_status_id", "type": "one_to_many", "enforcement": "logical", "meaning": "availability state"},
    {"from": "InventoryStatus", "to": "InventoryTransactionLine", "via": "inventory_status_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "state moved"},
    {"from": "InventoryStatus", "to": "InventoryTransactionDetail", "via": "inventory_status_id", "type": "one_to_many", "enforcement": "logical", "meaning": "status split"},
    {"from": "InventoryStatus", "to": "InventoryCommitment", "via": "inventory_status_id", "type": "one_to_many", "enforcement": "logical", "meaning": "committable state"},
    # traceability
    {"from": "Lot", "to": "InventoryTransactionLine", "via": "lot_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "lot movement"},
    {"from": "Lot", "to": "InventoryTransactionDetail", "via": "lot_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "lot split"},
    {"from": "Lot", "to": "InventoryBalance", "via": "lot_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "lot position"},
    {"from": "Serial", "to": "SerialEvent", "via": "serial_id", "type": "one_to_many", "enforcement": "fk", "meaning": "history"},
    {"from": "Serial", "to": "InventoryTransactionDetail", "via": "serial_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "serial split"},
    {"from": "Serial", "to": "InventoryBalance", "via": "serial_id", "type": "one_to_many", "enforcement": "fk_migration", "meaning": "serial position (qty <= 1)"},
    # ledger
    {"from": "InventoryTransaction", "to": "InventoryTransactionLine", "via": "inventory_transaction_id", "type": "one_to_many", "enforcement": "fk", "meaning": "has lines"},
    {"from": "InventoryTransactionLine", "to": "InventoryTransactionDetail", "via": "inventory_transaction_line_id", "type": "one_to_many", "enforcement": "fk", "meaning": "physical breakdown"},
    {"from": "InventoryTransactionLine", "to": "CostLedgerEntry", "via": "inventory_transaction_line_id", "type": "one_to_many", "enforcement": "logical", "meaning": "value effect"},
    {"from": "InventoryTransactionLine", "to": "CostLayer", "via": "source_inventory_transaction_line_id", "type": "one_to_many", "enforcement": "logical", "meaning": "creates layer"},
    {"from": "CostLayer", "to": "CostLayerConsumption", "via": "cost_layer_id", "type": "one_to_many", "enforcement": "fk", "meaning": "consumption trail"},
    {"from": "ItemCost", "to": "CostLayer", "via": "item_cost_id", "type": "one_to_many", "enforcement": "fk", "meaning": "has layers"},
    {"from": "ItemCost", "to": "CostLedgerEntry", "via": "item_cost_id", "type": "one_to_many", "enforcement": "fk", "meaning": "value journal"},
    {"from": "ItemCost", "to": "LocationCostingGroup", "via": "location_costing_group_id", "type": "many_to_one", "enforcement": "fk", "meaning": "group average object"},
    {"from": "LocationCostingGroup", "to": "Location", "via": "location_costing_group_member.location_id", "type": "one_to_many", "enforcement": "fk_join", "meaning": "members (join table)"},
    # positions
    {"from": "InventoryBalance", "to": "InventoryBalanceBin", "via": "position key + bin", "type": "one_to_many", "enforcement": "derived", "meaning": "bin split; quantity only"},
    {"from": "InventoryBalance", "to": "InventoryBalanceLot", "via": "position key + lot", "type": "one_to_many", "enforcement": "derived", "meaning": "lot split"},
    {"from": "InventoryCommitment", "to": "CommitmentAllocation", "via": "commitment_id", "type": "one_to_many", "enforcement": "fk", "meaning": "physical allocation"},
    {"from": "TransferOrder", "to": "InventoryInTransit", "via": "transfer_order_line_id", "type": "one_to_many", "enforcement": "logical", "meaning": "in-transit per line"},
    # documents -> ledger
    {"from": "InventoryAdjustment", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-07"},
    {"from": "InventoryTransfer", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-09"},
    {"from": "TransferOrder", "to": "InventoryTransaction", "via": "source_doc_type='TRANSFER_ORDER' + source_doc_id (not posted_transaction_id)", "type": "one_to_many", "enforcement": "logical", "meaning": "emits T-10/T-11 transactions; stage links not persisted as built"},
    {"from": "InventoryWorksheet", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-08"},
    {"from": "InventoryDistribution", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts bootstrap distribution"},
    # counts
    {"from": "CountPlan", "to": "InventoryCount", "via": "count_plan_id", "type": "one_to_many", "enforcement": "fk", "meaning": "generates"},
    {"from": "InventoryCount", "to": "InventoryCountLine", "via": "inventory_count_id", "type": "one_to_many", "enforcement": "fk", "meaning": "has lines"},
    {"from": "InventoryCount", "to": "CountSnapshot", "via": "inventory_count_id", "type": "one_to_many", "enforcement": "fk", "meaning": "snapshot revisions"},
    {"from": "InventoryCountLine", "to": "CountRecount", "via": "inventory_count_line_id", "type": "one_to_many", "enforcement": "fk", "meaning": "recount attempts"},
    {"from": "InventoryCount", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-20 variance"},
    # costing docs
    {"from": "CostVersion", "to": "StandardCost", "via": "cost_version_id", "type": "one_to_many", "enforcement": "fk", "meaning": "standards in version"},
    {"from": "CostVersion", "to": "CostRevaluation", "via": "cost_version_id", "type": "one_to_many", "enforcement": "fk", "meaning": "revalues to version"},
    {"from": "CostCategory", "to": "StandardCost", "via": "cost_category_id", "type": "one_to_many", "enforcement": "fk", "meaning": "cost element"},
    {"from": "CostRevaluation", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-24 (value only)"},
    {"from": "LandedCost", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-26/T-27 (value only)"},
    {"from": "CogsAdjustment", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-25 (value only)"},
    # consignment
    {"from": "ConsignmentAgreement", "to": "ConsignmentOwnershipTransfer", "via": "consignment_agreement_id", "type": "one_to_many", "enforcement": "fk", "meaning": "ownership events"},
    {"from": "ConsignmentAgreement", "to": "ConsignmentConsumption", "via": "consignment_agreement_id", "type": "one_to_many", "enforcement": "fk", "meaning": "consumption evidence"},
    {"from": "ConsignmentOwnershipTransfer", "to": "ConsignmentConsumption", "via": "source_transfer_id / source_transfer_line_id", "type": "one_to_many", "enforcement": "fk_join", "meaning": "consumption source (header + line FK)"},
    {"from": "ConsignmentOwnershipTransfer", "to": "InventoryTransaction", "via": "posted_transaction_id", "type": "one_to_one", "enforcement": "logical", "meaning": "posts T-21/T-22/T-23"},
]

# --------------------------------------------------------------------------- invariants
INVARIANTS: list[dict] = [
    {"id": "INV-01", "name": "tenant isolation", "statement": "Every stock entity is tenant-owned. Every key and unique constraint begins with tenant_id; cross-tenant references are impossible through composite FKs (tenant_id,x_id)->(tenant_id,id) and RLS.", "enforcement": "DB FK + RLS + tests"},
    {"id": "INV-02", "name": "stable identity", "statement": "Business objects use an internal UUID id plus a tenant-scoped natural key (item_number, document_number, count_number, code, lot_number, serial_number...). Business keys are immutable; corrections do not renumber.", "enforcement": "UNIQUE constraints + immutability rules"},
    {"id": "INV-03", "name": "stock position key", "statement": "The canonical stock key is (tenant, item, location, inventory_status, ownership, qty_class, lot, serial), NULLS NOT DISTINCT. Bin is a separate on-hand sub-position and is never a cost, availability or commitment dimension; allocations to bins are an optional extension.", "enforcement": "UNIQUE keys; service validation"},
    {"id": "INV-04", "name": "append-only quantity ledger", "statement": "inventory_transaction -> line -> detail are append-only facts. For each posting: sum(detail.qty_base) = line.qty_base; sum(line.qty_base) = header.total_qty_base; sum(line.value_base) = header.total_value_base. Pure moves (transfer, bin/status change, ownership change) net to zero quantity and value.", "enforcement": "append-only triggers/grants + posting engine + reconcile"},
    {"id": "INV-05", "name": "signed movement and sign convention", "statement": "qty_base and value_base are signed on the position. Receipts/issues change net company quantity; transfers, bin moves, status changes and ownership changes are offsetting pairs. Cost/value postings are recorded independently in CostLedgerEntry and must agree with line value_base.", "enforcement": "posting plan validation + reconcile"},
    {"id": "INV-06", "name": "balance derivation and availability", "statement": "InventoryBalance is a rebuildable read model. qty_on_hand = sum(signed ON_HAND ledger lines for its key). Target qty_committed = sum over commitments at the key with status ACTIVE or PARTIALLY_FULFILLED of (qty_committed - qty_fulfilled - released_qty); FULFILLED and RELEASED contribute zero. As built, fulfilment does not decrement balance.qty_committed; C-06 reports the drift. qty_available = GREATEST(qty_on_hand - qty_committed, 0), generated. Available and committed are never negative. on_hand may be negative only under tenant/item negative policy (WARN/ALLOW).", "enforcement": "generated column + CHECKs + reconcile; negative policy"},
    {"id": "INV-07", "name": "bin projection conservation", "statement": "Sum of InventoryBalanceBin.qty_on_hand over bins (same non-bin key) equals the corresponding InventoryBalance.qty_on_hand. Bin rows carry only on-hand quantity, never value or commitment.", "enforcement": "ledger detail posting + reconcile"},
    {"id": "INV-08", "name": "serial uniqueness", "statement": "A serial identifies one physical unit; a serial position has qty_on_hand <= 1. Serial current location/bin/status/ownership/state equals the latest SerialEvent and the serial ledger detail; direct updates are forbidden.", "enforcement": "CHECK + posting trigger; SerialEvent append-only"},
    {"id": "INV-09", "name": "lot integrity", "statement": "A lot belongs to one item; lot_number is immutable and unique per item. Expiry >= manufacture; FEFO reads only active, unexpired lots. Lot positions must equal sum of lot-level ledger details.", "enforcement": "UNIQUE/CHECK + FEFO query + reconcile"},
    {"id": "INV-10", "name": "document posting is once and immutable", "statement": "A stock document posts at most once; posted_transaction_id is unique in target and is set in the posting transaction. Posted headers/lines are immutable; correction is a reversal or compensating document. reversal_of_transaction_id is unique. Void only before posting. Reversal is blocked while un-reversed dependants exist.", "enforcement": "unique index + posting engine + immutability/reversal guards"},
    {"id": "INV-11", "name": "idempotent commands", "statement": "Every posting/creation command uses a tenant+endpoint-scoped Idempotency-Key. Same key + same fingerprint replays the stored result; same key + different payload is 409; in-progress duplicate is 409; retention at least 7 days. posted_transaction_id is the second line of defence.", "enforcement": "idempotency ledger + unique posting links"},
    {"id": "INV-12", "name": "ledger reconciliation", "statement": "On-hand, committed, bin, lot, serial, cost and document open quantities are reconciled against facts. Drift is an incident; repairs rewrite read models only, never the ledger. Reconciliation is not a substitute for constraints.", "enforcement": "reconcile jobs + audit + zero-drift gate"},
    {"id": "INV-13", "name": "quantity, UoM and precision", "statement": "Ledger quantities are NUMERIC(38,12) in base UoM: qty_base = qty_uom * conversion_factor. Every read of a quantity identifies its UoM; count lines/snapshots carry uom_id. Wire values are decimal strings. No float.", "enforcement": "NUMERIC + conversion validation + DTO contract"},
    {"id": "INV-14", "name": "temporal semantics", "statement": "transaction_date is the business-effective DATE; posting_at is the immutable commit TIMESTAMPTZ. ledger_sequence is per-tenant monotonic; costing order is (transaction_date, ledger_sequence). A closed fiscal period blocks posting; backdating is allowed only in an open period and triggers recalculation. No client-supplied posting_at.", "enforcement": "sequence/uniques + period gate + posting engine"},
    {"id": "INV-15", "name": "count snapshot and variance", "statement": "Counts cover OWNED, ON_HAND positions in the target; CONSIGNED positions are excluded from count scope (D-15). CountSnapshot rows are immutable; recalculation appends a new revision via recalculated_from_id. variance_qty = counted_qty - snapshot_qty. A count is approved only from PENDING_REVIEW; a POSTED count with non-zero variance has one T-20 transaction in a single posting; a zero-variance count may be POSTED with no transaction. Approval cannot produce zero/negative stock under the blocking policy. Blind counts hide snapshot quantities until review.", "enforcement": "append-only + state machine + posting engine"},
    {"id": "INV-16", "name": "count plan and count separation", "statement": "CountPlan is a recurring template (ACTIVE/PAUSED/ARCHIVED, filters, cadence); InventoryCount is one execution (MANUAL/CALCULATED/CYCLE). Plan fields are copied at generation; changes to the plan do not rewrite a count. Count lines key the exact bin/lot/serial/status/ownership position and carry their capture UoM.", "enforcement": "FK + copy-on-generate + unique line key"},
    {"id": "INV-17", "name": "cost object and cost ledger", "statement": "One ItemCost exists per cost object key (item x location group/location x lot/serial). CostLayer remaining quantities/values reconcile to ItemCost; no negative layer quantity. CostLedgerEntry is append-only and every inventory line has at least one value effect (or explicit value-only event). Cost recalculation appends entries; it never rewrites history.", "enforcement": "unique keys + checks + append-only + reconcile"},
    {"id": "INV-18", "name": "cost method immutability", "statement": "costing_method is set once per item/cost object and cannot change after stock exists; a different method requires a new item/identity. VALID methods must be one vocabulary (seven: AVERAGE, FIFO, LIFO, GROUP_AVERAGE, STANDARD, SPECIFIC, LOT) across ItemInventoryPolicy and costing.", "enforcement": "immutability trigger + single enum source"},
    {"id": "INV-19", "name": "standard cost validity", "statement": "StandardCost windows for one item/category never overlap; a CostVersion activates only with required approvals; standard changes with on-hand stock produce a T-24 revaluation through the one posting path; variances land in the period of the causing transaction.", "enforcement": "overlap guard + document state + posting service"},
    {"id": "INV-20", "name": "landed cost allocation", "statement": "LandedCostAllocation sums to its LandedCostLine amount per currency, references only posted receipt lines, and never changes quantity. Actual costs replace estimated accrual by paired value-only postings. Allocation basis is one of WEIGHT, QUANTITY, AMOUNT, PER_LINE.", "enforcement": "sum constraint/check (target) + posting service + reconcile"},
    {"id": "INV-21", "name": "commitment state and allocation", "statement": "Active commitments for a source line are unique. For every active commitment, qty_fulfilled + released_qty + qty_backordered <= qty_committed (backordered is committed-but-unfilled). Active allocations sum <= commitment qty; a serial is allocated at most once while active. Commitment against non-committable status or underwater stock is rejected. Balance.qty_committed is derived from outstanding commitments: sum over ACTIVE/PARTIALLY_FULFILLED rows of (qty_committed - qty_fulfilled - released_qty); FULFILLED and RELEASED contribute zero. As built it is mutated separately and not decremented on fulfilment (C-06).", "enforcement": "partial unique + check/validation + allocation constraint + reconcile"},
    {"id": "INV-22", "name": "one in-transit interpretation", "statement": "In-transit quantity is tracked as a separate qty_class (IN_TRANSIT) at the destination and/or per-TO-line InventoryInTransit, never as OWNED/ON_HAND at either location. transfer_order_line.qty_in_transit = qty_fulfilled - qty_received and never negative. Goods are on-hand at source before fulfilment and at destination only after receipt.", "enforcement": "posting template + trigger/check + reconcile"},
    {"id": "INV-23", "name": "consignment ownership", "statement": "Ownership (OWNED|CONSIGNED) is a first-class position dimension; owned and consigned quantities never share a balance row. Consigned receipts, ownership transfers and adjustments use T-21/T-22/T-23 templates; consigned count variance, if ever enabled, must use T-23, never T-20 (D-15 recommends excluding CONSIGNED positions from count scope). Ownership changes are never simulated by status change. Consigned stock is excluded from worksheets and manufacturing; no consigned<->non-consigned status flips.", "enforcement": "ledger templates + trigger/guards + status flags"},
    {"id": "INV-24", "name": "provenance and document links", "statement": "Every ledger transaction identifies a source doc type/id (or explicit opening/generic reason) through one registered vocabulary; every posted document has a unique posted_transaction_id; reversals/derived docs link through DocumentLink. No orphan posting links or free-text source types.", "enforcement": "source-doc registry + unique links + FK or validated logical link"},
    {"id": "INV-25", "name": "imports are batches of commands", "statement": "An ImportBatch is orchestration, not a second posting path. Each valid row becomes one idempotent posting command and records inventory_transaction_id; posted rows are never rolled back; retries reuse the row's key; a partial batch reports PARTIAL and keeps per-row evidence.", "enforcement": "row state machine + per-row idempotency + transaction link"},
    {"id": "INV-26", "name": "read-only reporting", "statement": "Reporting views/report endpoints are read-only projections with explicit freshness/as_of. They never compute authoritative balances for posting decisions and never write. Any materialised view has an owning refresh job and a stated staleness bound.", "enforcement": "SELECT-only grants + freshness contract"},
]

# --------------------------------------------------------------------------- invariant owners
_INVARIANT_OWNERS = {
    "INV-01": "Platform / data architecture",
    "INV-02": "Platform / data architecture",
    "INV-03": "Ledger",
    "INV-04": "Ledger",
    "INV-05": "Ledger / costing",
    "INV-06": "Ledger",
    "INV-07": "Ledger",
    "INV-08": "Traceability",
    "INV-09": "Traceability",
    "INV-10": "Ledger / API",
    "INV-11": "Platform / API",
    "INV-12": "QA / data engineering",
    "INV-13": "Ledger",
    "INV-14": "Ledger",
    "INV-15": "Counts",
    "INV-16": "Counts",
    "INV-17": "Costing",
    "INV-18": "Costing / item master",
    "INV-19": "Costing",
    "INV-20": "Costing",
    "INV-21": "Ledger / commitments",
    "INV-22": "Ledger / transfers",
    "INV-23": "Consignment",
    "INV-24": "Platform / ledger",
    "INV-25": "Ledger / imports",
    "INV-26": "Reporting",
}
for _inv in INVARIANTS:
    _inv["owner"] = _INVARIANT_OWNERS[_inv["id"]]


# --------------------------------------------------------------------------- state machines
STATE_MACHINES: list[dict] = [
    {"id": "stock-document", "basis": "target reference (as-built guards differ by family)", "applies_to": ["InventoryAdjustment", "InventoryTransfer", "InventoryWorksheet", "ConsignmentOwnershipTransfer"], "states": ["DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"], "transitions": [
        {"from": "DRAFT", "to": "PENDING_APPROVAL", "trigger": "submit"},
        {"from": "DRAFT", "to": "POSTED", "trigger": "post (when approval is not required)"},
        {"from": "PENDING_APPROVAL", "to": "APPROVED", "trigger": "approval decision"},
        {"from": "PENDING_APPROVAL", "to": "POSTED", "trigger": "post when policy permits"},
        {"from": "APPROVED", "to": "POSTED", "trigger": "post; sets posted_transaction_id once"},
        {"from": "POSTED", "to": "REVERSED", "trigger": "reverse; creates compensating posting"},
        {"from": "DRAFT", "to": "VOID", "trigger": "void (never posted)"},
        {"from": "APPROVED", "to": "VOID", "trigger": "void pre-posting where policy allows"},
    ], "guards": ["posted is immutable; correction only by reversal", "one posted_transaction_id per document", "posted only from DRAFT/PENDING_APPROVAL/APPROVED", "no reversal with un-reversed dependants"], "notes": "Target pattern, not one as-built machine. As built: submit only DRAFT->PENDING_APPROVAL; adjustment post accepts DRAFT/PENDING_APPROVAL/APPROVED; transfer/worksheet post has no status guard; void accepts any unposted document; there is no approve endpoint for adjustment/transfer/worksheet (ConsignmentOwnershipTransfer has approve)."},
    {"id": "cost-revaluation", "basis": "as-built", "applies_to": ["CostRevaluation"], "states": ["DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED"], "transitions": [
        {"from": "DRAFT", "to": "PENDING_APPROVAL", "trigger": "submit"},
        {"from": "PENDING_APPROVAL", "to": "APPROVED", "trigger": "approve"},
        {"from": "APPROVED", "to": "POSTED", "trigger": "post (still does not post to ledger/cost as built)"},
        {"from": "POSTED", "to": "REVERSED", "trigger": "reverse"},
    ], "source": "costing/service.py transition_revaluation (as-built)", "notes": "No direct post, no VOID. Claimed post does not create a ledger transaction or cost entry (G-07)."},
    {"id": "landed-cost", "basis": "as-built", "applies_to": ["LandedCost"], "states": ["DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"], "transitions": [
        {"from": "DRAFT", "to": "PENDING_APPROVAL", "trigger": "submit"},
        {"from": "PENDING_APPROVAL", "to": "APPROVED", "trigger": "approve"},
        {"from": "APPROVED", "to": "POSTED", "trigger": "post (allocations/events, not T-26/T-27 posting as built)"},
        {"from": "POSTED", "to": "REVERSED", "trigger": "reverse"},
        {"from": "DRAFT", "to": "VOID", "trigger": "void (DRAFT only)"},
    ], "source": "costing/service.py transition_landed_cost (as-built)", "notes": "Landed actual posting lives in the procurement bridge, not this transition; no direct post. DRAFT only for VOID."},
    {"id": "inventory-distribution", "basis": "as-built states + target post guard", "applies_to": ["InventoryDistribution"], "states": ["DRAFT", "APPROVED", "POSTED", "REVERSED"], "transitions": [
        {"from": "DRAFT", "to": "APPROVED", "trigger": "approve (target validation only)"},
        {"from": "APPROVED", "to": "POSTED", "trigger": "post bootstrap distribution"},
        {"from": "POSTED", "to": "REVERSED", "trigger": "reverse"},
    ], "source": "inventory_ledger/documents.py approve/post/reverse_distribution", "notes": "No submit/PENDING_APPROVAL or VOID. As built post_distribution has no status guard, so DRAFT->POSTED and repeated POSTED->POSTED are reachable; the APPROVED->POSTED edge is the target-guarded transition."},
    {"id": "cogs-adjustment", "basis": "as-built", "applies_to": ["CogsAdjustment"], "states": ["DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED"], "transitions": [
        {"from": "DRAFT", "to": "PENDING_APPROVAL", "trigger": "submit"},
        {"from": "PENDING_APPROVAL", "to": "APPROVED", "trigger": "approval decision"},
        {"from": "APPROVED", "to": "POSTED", "trigger": "post"},
        {"from": "POSTED", "to": "REVERSED", "trigger": "reverse"},
    ], "source": "costing/service.py transition_cogs_adjustment (as-built)", "notes": "No VOID state: ck_cogs_adjustment_status excludes VOID and no /void route exists. Post requires APPROVED; direct DRAFT/PENDING post is rejected. Claimed post still does not post as built (G-07)."},
    {"id": "transfer-order-status", "applies_to": ["TransferOrder"], "field": "transfer_order.status", "states": ["DRAFT", "PENDING_APPROVAL", "APPROVED", "FULFILLED", "CLOSED", "CANCELLED"], "transitions": [
        {"from": "DRAFT", "to": "PENDING_APPROVAL", "trigger": "submit"},
        {"from": "DRAFT", "to": "APPROVED", "trigger": "approve (as-built accepts DRAFT as well as PENDING_APPROVAL)"},
        {"from": "PENDING_APPROVAL", "to": "APPROVED", "trigger": "approve; commits source stock and raises destination on-order"},
        {"from": "APPROVED", "to": "FULFILLED", "trigger": "fulfil; as-built sets FULFILLED for any fulfilled qty"},
        {"from": "APPROVED", "to": "CLOSED", "trigger": "short close (as-built close has no status guard)"},
        {"from": "FULFILLED", "to": "CLOSED", "trigger": "close"},
        {"from": "DRAFT", "to": "CANCELLED", "trigger": "cancel before approval"},
        {"from": "PENDING_APPROVAL", "to": "CANCELLED", "trigger": "cancel before approval"},
    ], "guards": ["as-built close has no state guard; target should restrict it", "qty_in_transit = fulfilled - received"], "notes": "As-built header status never writes PARTIALLY_FULFILLED/PARTIALLY_RECEIVED/RECEIVED; those live in fulfilment_status and receipt_status (below) or are target-only."},
    {"id": "transfer-order-fulfilment-status", "applies_to": ["TransferOrder"], "field": "transfer_order.fulfilment_status", "states": ["PENDING", "PARTIALLY_FULFILLED", "FULFILLED"], "transitions": [
        {"from": "PENDING", "to": "FULFILLED", "trigger": "as-built fulfil (sets FULFILLED for any qty)"},
        {"from": "PENDING", "to": "PARTIALLY_FULFILLED", "trigger": "target-only partial fulfilment"},
        {"from": "PARTIALLY_FULFILLED", "to": "FULFILLED", "trigger": "target-only completion"},
    ], "notes": "As-built writes only PENDING -> FULFILLED (documents.py:906); PARTIALLY_FULFILLED is never written."},
    {"id": "transfer-order-receipt-status", "applies_to": ["TransferOrder"], "field": "transfer_order.receipt_status", "states": ["PENDING", "PARTIALLY_RECEIVED", "RECEIVED", "CLOSED"], "transitions": [
        {"from": "PENDING", "to": "PARTIALLY_RECEIVED", "trigger": "as-built receipt"},
        {"from": "PARTIALLY_RECEIVED", "to": "PARTIALLY_RECEIVED", "trigger": "as-built repeated receipt"},
        {"from": "PARTIALLY_RECEIVED", "to": "RECEIVED", "trigger": "target-only full receipt"},
        {"from": "PENDING", "to": "CLOSED", "trigger": "close without receipt"},
        {"from": "PARTIALLY_RECEIVED", "to": "CLOSED", "trigger": "close"},
        {"from": "RECEIVED", "to": "CLOSED", "trigger": "target-only close"},
    ], "notes": "As-built writes only PENDING -> PARTIALLY_RECEIVED (every receipt) and CLOSED (close); RECEIVED is never written."},
    {"id": "inventory-count", "applies_to": ["InventoryCount"], "states": ["DRAFT", "OPEN", "COUNTING", "PENDING_REVIEW", "APPROVED", "REJECTED", "POSTED", "CANCELLED"], "transitions": [
        {"from": "DRAFT", "to": "OPEN", "trigger": "start -> immutable snapshot"},
        {"from": "DRAFT", "to": "CANCELLED", "trigger": "cancel before snapshot (engine allows; API path absent)"},
        {"from": "OPEN", "to": "COUNTING", "trigger": "first count captured"},
        {"from": "OPEN", "to": "CANCELLED", "trigger": "cancel"},
        {"from": "OPEN", "to": "OPEN", "trigger": "re-open/keep open"},
        {"from": "COUNTING", "to": "PENDING_REVIEW", "trigger": "submit (all lines counted)"},
        {"from": "COUNTING", "to": "COUNTING", "trigger": "repeat capture"},
        {"from": "COUNTING", "to": "CANCELLED", "trigger": "cancel"},
        {"from": "COUNTING", "to": "REJECTED", "trigger": "reject"},
        {"from": "PENDING_REVIEW", "to": "APPROVED", "trigger": "approve"},
        {"from": "PENDING_REVIEW", "to": "REJECTED", "trigger": "reject; optional snapshot recalculation"},
        {"from": "PENDING_REVIEW", "to": "COUNTING", "trigger": "return to counting"},
        {"from": "APPROVED", "to": "POSTED", "trigger": "post variance (T-20) or auto-post"},
        {"from": "APPROVED", "to": "REJECTED", "trigger": "reject after approval"},
        {"from": "APPROVED", "to": "CANCELLED", "trigger": "cancel after approval"},
        {"from": "REJECTED", "to": "OPEN", "trigger": "reopen"},
        {"from": "REJECTED", "to": "COUNTING", "trigger": "recount/return to counting"},
        {"from": "REJECTED", "to": "CANCELLED", "trigger": "cancel rejected count"},
    ], "source": "app/modules/counts/engine.py COUNT_TRANSITIONS (as-built)", "guards": ["snapshot is immutable; recalc appends revision", "one variance posting", "blind count masking until review"]},
    {"id": "count-line", "applies_to": ["InventoryCountLine"], "states": ["PENDING", "COUNTED", "RECOUNT_REQUIRED", "APPROVED", "REJECTED"], "transitions": [
        {"from": "PENDING", "to": "COUNTED", "trigger": "capture"},
        {"from": "PENDING", "to": "RECOUNT_REQUIRED", "trigger": "recount requested"},
        {"from": "COUNTED", "to": "PENDING", "trigger": "reset to pending"},
        {"from": "COUNTED", "to": "COUNTED", "trigger": "repeat capture"},
        {"from": "COUNTED", "to": "RECOUNT_REQUIRED", "trigger": "recount requested"},
        {"from": "RECOUNT_REQUIRED", "to": "COUNTED", "trigger": "recount captured"},
        {"from": "RECOUNT_REQUIRED", "to": "RECOUNT_REQUIRED", "trigger": "recount still required"},
        {"from": "REJECTED", "to": "RECOUNT_REQUIRED", "trigger": "recount after reject"},
    ], "source": "app/modules/counts/engine.py LINE_TRANSITIONS (as-built)", "guards": ["counted_qty only from count capture", "variance generated = counted - snapshot"], "notes": "APPROVED and REJECTED are declared line statuses but as-built service code only writes COUNTED/RECOUNT_REQUIRED; no transition into line APPROVED exists in LINE_TRANSITIONS."},
    {"id": "count-plan", "applies_to": ["CountPlan"], "states": ["ACTIVE", "PAUSED", "ARCHIVED"], "transitions": [
        {"from": "ACTIVE", "to": "PAUSED", "trigger": "pause"}, {"from": "PAUSED", "to": "ACTIVE", "trigger": "resume"},
        {"from": "ACTIVE", "to": "ARCHIVED", "trigger": "archive (no open counts)"}, {"from": "PAUSED", "to": "ARCHIVED", "trigger": "archive"},
    ], "source": "app/modules/counts/engine.py PLAN_TRANSITIONS (as-built)"},
    {"id": "inventory-commitment", "basis": "as-built (release semantics are permissive)", "applies_to": ["InventoryCommitment"], "states": ["ACTIVE", "PARTIALLY_FULFILLED", "FULFILLED", "RELEASED"], "transitions": [
        {"from": "ACTIVE", "to": "PARTIALLY_FULFILLED", "trigger": "partial fulfilment"},
        {"from": "ACTIVE", "to": "FULFILLED", "trigger": "full fulfilment (releases remaining reservation)"},
        {"from": "PARTIALLY_FULFILLED", "to": "FULFILLED", "trigger": "remaining qty fulfilled"},
        {"from": "ACTIVE", "to": "RELEASED", "trigger": "release (sets released_qty/released_at)"},
        {"from": "PARTIALLY_FULFILLED", "to": "RELEASED", "trigger": "release remaining"},
        {"from": "PARTIALLY_FULFILLED", "to": "ACTIVE", "trigger": "as-built release leaves remaining > 0 and resets status to ACTIVE"},
        {"from": "FULFILLED", "to": "RELEASED", "trigger": "as-built release has no status guard; remaining 0 -> RELEASED"},
        {"from": "FULFILLED", "to": "ACTIVE", "trigger": "as-built release has no status guard; remaining > 0 -> ACTIVE"},
    ], "source": "inventory_ledger/documents.py commit/release_commitment as built", "guards": ["fulfilled <= committed", "no new commitment against underwater stock", "target: released_qty <= qty_committed and fulfilled + released + backordered <= committed; as-built release lacks these guards"], "notes": "release_commitment has no status guard and computes status = RELEASED if remaining == 0 else ACTIVE; it can move PARTIALLY_FULFILLED/FULFILLED back to ACTIVE or to RELEASED. Fulfilment does not decrement balance.qty_committed as built."},
    {"id": "cost-version", "basis": "as-built guard + target supersede", "applies_to": ["CostVersion"], "states": ["PLANNED", "ACTIVE", "SUPERSEDED"], "transitions": [
        {"from": "PLANNED", "to": "ACTIVE", "trigger": "approve + activate; creates effective standard_cost rows + emits standard_cost.revalued; as built makes NO T-24/cost_revaluation"},
        {"from": "ACTIVE", "to": "SUPERSEDED", "trigger": "target: newer version activation supersedes; as built blocked while any ACTIVE version exists"},
    ], "source": "costing/service.py activate_version; costing/engine.py:1502-1503", "notes": "As built, activation creates standard costs and emits standard_cost.revalued only; no T-24 posting. engine rejects activation when any ACTIVE exists, so ACTIVE->SUPERSEDED is unreachable until M-24 is fixed. No consumer of standard_cost.revalued was found."},
    {"id": "item-cost", "basis": "as-built writers only CURRENT/UNDERWATER; PENDING_RECALC is target-only", "applies_to": ["ItemCost"], "states": ["CURRENT", "PENDING_RECALC", "UNDERWATER"], "transitions": [
        {"from": "CURRENT", "to": "PENDING_RECALC", "trigger": "backdated/cost-affecting change"},
        {"from": "PENDING_RECALC", "to": "CURRENT", "trigger": "recalculation complete"},
        {"from": "CURRENT", "to": "UNDERWATER", "trigger": "negative on-hand position / insufficient prior cost"},
        {"from": "UNDERWATER", "to": "CURRENT", "trigger": "replenished and true-up posted"},
    ], "source": "costing/engine.py as built", "notes": "PENDING_RECALC is declared and read in costing/engine.py but no as-built code path sets it. CURRENT <-> UNDERWATER are the written states."},
    {"id": "import-batch", "basis": "as-built writers; VALIDATING/POSTING/FAILED are target-only", "applies_to": ["ImportBatch"], "states": ["UPLOADED", "VALIDATED", "PARTIAL", "POSTED"], "transitions": [
        {"from": "UPLOADED", "to": "VALIDATED", "trigger": "validate: all rows valid"},
        {"from": "UPLOADED", "to": "PARTIAL", "trigger": "validate: one or more INVALID rows"},
        {"from": "VALIDATED", "to": "POSTED", "trigger": "post: no failed rows"},
        {"from": "VALIDATED", "to": "PARTIAL", "trigger": "post: some rows fail"},
        {"from": "PARTIAL", "to": "POSTED", "trigger": "post/retry: no failed rows (as-built never retries FAILED rows)"},
        {"from": "PARTIAL", "to": "PARTIAL", "trigger": "post/retry: some rows fail"},
    ], "source": "inventory_ledger/documents.py validate_import/post_import as built", "target_states": ["VALIDATING", "POSTING", "FAILED"], "notes": "VALIDATING/POSTING/FAILED are declared in the DB check but never written at batch level by as-built code. FAILED rows are excluded from retry, so PARTIAL -> POSTED is not a genuine retry."},
    {"id": "consignment-agreement", "basis": "as-built service guard + target reactivate", "applies_to": ["ConsignmentAgreement"], "states": ["DRAFT", "ACTIVE", "SUSPENDED", "TERMINATED"], "transitions": [
        {"from": "DRAFT", "to": "ACTIVE", "trigger": "activate (at least one active item; guards pass)"},
        {"from": "DRAFT", "to": "SUSPENDED", "trigger": "suspend draft (as-built guard allows)"},
        {"from": "ACTIVE", "to": "SUSPENDED", "trigger": "suspend"},
        {"from": "SUSPENDED", "to": "DRAFT", "trigger": "as-built guard allows; no dedicated public route found"},
        {"from": "SUSPENDED", "to": "ACTIVE", "trigger": "target reactivate; as-built guard allows ACTIVE only from DRAFT (review 06 MIN-7)"},
        {"from": "ACTIVE", "to": "TERMINATED", "trigger": "terminate (stock disposition complete)"},
        {"from": "SUSPENDED", "to": "TERMINATED", "trigger": "terminate"},
    ], "source": "consigned/service.py:403-451 guard", "notes": "Actual guard: target ACTIVE only from DRAFT; SUSPENDED allowed from ACTIVE/DRAFT; TERMINATED from ACTIVE/SUSPENDED; DRAFT from SUSPENDED. Reactivation is not currently supported; the machine targets it. No public route was found for SUSPENDED->DRAFT."},
]

# --------------------------------------------------------------------------- enums
ENUMS = {
    "ownership_line": ["OWNED", "CONSIGNED", "IN_TRANSIT"],
    "ownership_position": ["OWNED", "CONSIGNED"],
    "qty_class": ["ON_HAND", "IN_TRANSIT"],
    "movement_direction": ["IN", "OUT", "VALUE_ONLY"],
    "transaction_types": [f"T-{number:02d}" for number in range(1, 31)],
    "transaction_type_notes": "T-04/T-05/T-06/T-19/T-24/T-25/T-26/T-27/T-28 are value-only; T-20 count variance; T-21..T-23 consigned; T-29 bin transfer; T-30 status change. T-31 is absent from DB/runtime.",
    "document_statuses": ["DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID", "CANCELLED", "PARTIALLY_FULFILLED", "FULFILLED", "PARTIALLY_RECEIVED", "RECEIVED", "CLOSED"],
    "inventory_count": ["DRAFT", "OPEN", "COUNTING", "PENDING_REVIEW", "APPROVED", "REJECTED", "POSTED", "CANCELLED"],
    "count_line": ["PENDING", "COUNTED", "RECOUNT_REQUIRED", "APPROVED", "REJECTED"],
    "count_plan": ["ACTIVE", "PAUSED", "ARCHIVED"],
    "count_types": ["MANUAL", "CALCULATED", "CYCLE"],
    "commitment_status": ["ACTIVE", "PARTIALLY_FULFILLED", "FULFILLED", "RELEASED"],
    "commitment_source": ["SALES_ORDER", "WORK_ORDER", "TRANSFER_ORDER", "OTHER"],
    "costing_method": ["AVERAGE", "FIFO", "LIFO", "GROUP_AVERAGE", "STANDARD", "SPECIFIC", "LOT"],
    "item_cost_status": ["CURRENT", "PENDING_RECALC", "UNDERWATER"],
    "cost_layer_status": ["OPEN", "EXHAUSTED", "REVALUED"],
    "location_type": ["WAREHOUSE", "STORE", "RECEIVING", "TRANSIT", "CONSUMPTION", "UNALLOCATED"],
    "serial_state": ["AVAILABLE", "COMMITTED", "IN_TRANSIT", "FULFILLED", "RETURNED", "SCRAPPED", "UNKNOWN"],
    "in_transit_status": ["IN_TRANSIT", "PARTIALLY_RECEIVED", "RECEIVED"],
    "in_transit_status_notes": "As-built writes IN_TRANSIT then PARTIALLY_RECEIVED; RECEIVED is declared/target-only and never written (M-16).",
    "consignment_status": ["DRAFT", "ACTIVE", "SUSPENDED", "TERMINATED"],
    "consignment_transfer_type": ["RECEIPT_TO_CONSIGNED", "CONSUME_ON_SALE", "RETURN_TO_VENDOR", "ADJUST"],
    "import_status": ["UPLOADED", "VALIDATING", "VALIDATED", "POSTING", "POSTED", "PARTIAL", "FAILED"],
}

# --------------------------------------------------------------------------- boundary and read models
BOUNDARIES = [
    {"name": "Procurement / receiving", "module": "app/modules/procurement", "interaction": "item_receipt, vendor_return, vendor_bill and landed-cost bridge call the ledger/costing posting ports. Receipts produce T-01/T-02, reversals T-02, vendor returns T-03.", "layout": "procurement.item_receipt(+line/detail), vendor_return_authorization, vendor_bill etc."},
    {"name": "Manufacturing", "module": "app/modules/manufacturing", "interaction": "work orders, assembly builds/unbuilds and WIP transactions call the ledger/costing posting ports. Produce T-15..T-19. Work orders own component demand and wip balances.", "layout": "manufacturing.work_order(+line/component/operation), assembly_build, assembly_unbuild, wip_transaction, wip_balance..."},
    {"name": "Warehouse management", "module": "app/modules/wms", "interaction": "receiving/putaway/pick/replenishment/status tasks delegate to procurement/ledger/manufacturing. WMS never edits stock directly; task states are not inventory facts.", "layout": "wms.wave, pick_task, putaway_task, receiving_order, shipment, status_change_task..."},
    {"name": "Replenishment & planning", "module": "app/modules/replenishment", "interaction": "ATP, reorder point, supply/demand and allocation planning reads balances; may materialise draft documents through facades. Planning outputs are projections, never ledger postings.", "layout": "replenishment.demand_plan, supply_plan, atp_projection, allocation_run, planning_rule..."},
    {"name": "Quality, pricing, warranty & other boundaries", "module": "app/modules/{quality,pricing,extensions}", "interaction": "reference item/lot/location; quality holds usually expressed through status; warranty/claims are not stock facts.", "layout": "quality.inspection, pricing.*, extensions.warranty_*..."},
    {"name": "Platform", "module": "app/modules/platform + platform core", "interaction": "tenant, user, RBAC, approval, number sequences, fiscal period, finance journal intent, document_link, outbox, idempotency, audit.", "layout": "platform.* (outside the 86-table inventory core)"},
]

READ_MODELS = [
    {"name": "v_stock_ledger", "basis": "append-only posting lines", "api": "/api/v1/reports/stock-ledger"},
    {"name": "v_inventory_balance", "basis": "inventory_balance joined to names", "api": "/api/v1/reports/inventory-snapshot"},
    {"name": "v_inventory_valuation / detail", "basis": "item_cost + cost layers", "api": "/api/v1/reports/inventory-valuation"},
    {"name": "v_inventory_snapshot", "basis": "current positions + value", "api": "/api/v1/reports/inventory-snapshot"},
    {"name": "v_negative_inventory", "basis": "balances below zero", "api": "/api/v1/reports/negative-inventory"},
    {"name": "v_open_commitments / v_backorders / v_pending_fulfillment", "basis": "commitments + external refs", "api": "/api/v1/reports/open-commitments"},
    {"name": "v_inventory_activity_detail", "basis": "transactions joined to detail", "api": "/api/v1/reports/inventory-activity"},
    {"name": "v_lot_expiry", "basis": "lot balances + expiry", "api": "/api/v1/reports/lot-expiry"},
    {"name": "v_serial_history", "basis": "serial_number_history", "api": "/api/v1/reports/serial-history"},
    {"name": "v_consigned_balance", "basis": "consigned ledger/balance", "api": "/api/v1/reports/consigned-balance"},
    {"name": "v_available_to_build, v_atp_current, planning views", "basis": "planning + inventory", "api": "/api/v1/reports/*; /api/v1/atp"},
]

AS_BUILT_NOTES = [
    "Head 0044_reporting_completeness (2026-12-28, tranche 2): reporting.revenue_transaction becomes the first reporting-owned base table (289 tables / 868 FKs / 830 unique constraints / 567 checks / 1,265 indexes in the installed 0044 oracle); reporting grows to 23 views (18 plain + 5 materialised: V-04/V-11/V-12/V-16/V-21) with V-22 v_revenue and V-23 v_revenue_detail, real revenue_base on V-12, LOCATION dimensions on V-11/V-12/V-15/V-16/V-18 and line class/department/subsidiary on V-11/V-12/V-18. API: 995 paths / 1,282 ops / 1,263 scoped; 765 writes = 745 required / 0 optional / 20 exemptions; If-Match optional on 141 ops over 107 paths (0 required) and all R-12 gap paths closed (incl. FS-00 admin PATCH and FS-04 reason-code/bulk); worksheet approval/SoD (principal-bound, default admin approver) + /refresh + WorksheetLineOut ownership/uom_id; SECURITY DEFINER refresh functions for the revenue feed under the app role; revenue feed + /reports/revenue + /reports/revenue-detail; export settings reporting.export_max_rows=100000 / export_page_size=10000. Core 86-table model / 151 FK edges unchanged.",
    "87 physical core tables at head 0043 (52 logical entities / 69 named relationships / 86 core tables): 21 item_master, 4+3 traceability, 23 inventory_ledger (22 + inventory_ledger.transfer_order_stage_link, added by 0037), 24 costing (P4-1/0041 removed costing.group_average_balance), 6 counts, 5 consigned. All 86 as-built tables are covered. 0042 adds the global platform.source_document_type registry (35 seeded codes) and platform.document_link LEDGER_SOURCE/LEDGER_REVERSAL edges outside the 86-table core; 0043 (P4-4a) adds DEFAULT partitions + month-maintenance functions/jobs for the three non-core partitioned parents (platform.audit_event, platform.outbox_event, replenishment.demand_history) and leaves all six existing parents' partitions intact. Oracle 288 tables / 865 FKs / 828 unique-PK / 561 checks / 1260 indexes; partitions minimum 92 total (72 fixed month [48 costing + 24 demand_history] + 14 anchored month [6 serial + 4 audit + 4 outbox] + 6 DEFAULT), maintenance extensions accepted. Baseline core 86 / 57 minimum core partitions / 43 migration-only / 257 metadata / 300 installed FKs unchanged.",
    "Installed FK reality at head 0043: 257 metadata declarations + 43 migration-only FKs = 300 installed FKs on the 86 core tables (54 FK target tables; 141 distinct FK targets across the whole 288-table oracle); 151 cross-entity edges over 135 entity pairs = 116 metadata + 35 migration. Metadata FK names are aligned to the installed DDL names (R-31; 0 name-drifted rows): the inventory_balance, inventory_balance_bin and inventory_balance_lot tenant FKs are pinned as *_tenant_id_fkey and the consignment transfer-line FK as the 63-char truncated fk_consignment_ownership_transfer_consignment_ownership_transfe; no rename migration. Two ON DELETE SET NULL FKs (fk_landed_cost_vendor, fk_item_purchasing_preferred_vendor). Historical Phase-0 estimate (superseded; no live database was queried at that time): 218 metadata + 43 migration-only = 261 FKs, 51 target tables.",
    "Ledger tables are NOT partitioned in the as-built database (inventory_transaction/_line/_detail): the design says partition from day 1. Six parents are partitioned: costing.cost_ledger_entry, costing.cost_layer_consumption, traceability.serial_number_history, platform.audit_event, platform.outbox_event and replenishment.demand_history. P4-4a/0043 gives all six a DEFAULT partition and a month-maintenance function; ledger/platform/replenishment partition jobs are seeded in platform.job_definition and run by the worker with an owner DDL role, while dispatch remains external. C-16/oracle/baseline use a minimum-coverage policy that accepts contiguous maintenance extensions; rows left in DEFAULT still fail C-16.",
    "inventory_balance metadata still differs from its migration DDL at head 0043: 0010 creates qty_available as a GENERATED column while metadata declares a plain column, metadata declares ck_balance_on_hand which 0010 never installed, and metadata convention-prefixes ck_balance_committed/ck_balance_serial as ck_inventory_balance_ck_balance_* while the installed names are bare. Use the migration DDL as runtime truth and fix metadata from one source (G-02 remains open).",
    "Balances/commitments/in-transit are FK-linked at head 0043: 0035 (C-14) added 33 composite tenant FKs covering balances/bin/lot -> item/location/status (+ balance_bin.bin), commitment -> item/location/status, allocation -> bin, in-transit -> transfer_order_line/item/from_location/to_location, detail -> header/bin/status, count line -> lot/serial, count snapshot -> bin/lot/serial/uom, and worksheet line -> item/location/status/bin/uom/reason_code; 0013 already gave balances lot/serial FKs and 0037/0038 added stage-link/import links. posted_transaction_id is partial-unique on posted headers (0033/0034) but deliberately NOT a DB FK (D-09: app-writer + read-only gate-only). Historical Phase-0 observation (superseded): no FK existed from balances/commitments/in-transit; 15 of 26 carrying tables lacked a unique posted link; balances had lot/serial FKs only after 0013; posted_transaction_id was never an FK.",
    "As-built at 0043 has T-01..T-30 only; there is no T-31 transaction type. Imports are orchestration over per-row T-07 adjustments: 0038 adds import links (inventory_adjustment.import_batch_id/import_batch_row_id, inventory_transaction.import_batch_id, import_batch_row.inventory_transaction_id FK); post_import posts one real T-07 adjustment per valid row, links row -> adjustment -> transaction -> batch, only marks a batch POSTED when every row is POSTED with a real batch-linked transaction, and resets legacy fake-POSTED rows to FAILED for re-post. Historical Phase-0 observation (superseded): post_import marked rows/batch POSTED after creating DRAFT adjustments without posting them and inventory_transaction_id stayed NULL.",
    "Constraint-name/shape drift still present on inventory_balance: metadata's ck_balance_on_hand is absent from 0010 (0010 allows negative on_hand as negative policy requires), metadata names its checks ck_inventory_balance_ck_balance_* while installed names are ck_balance_*, and 0040 dropped 0010's ck_balance_lot_committed together with inventory_balance_lot.qty_committed. Constraint code must be derived from one source.",
    "Posted-document immutability exists at head 0043: 0040 installs guard triggers for posted ledger documents (adjustment/worksheet/transfer/distribution), costing documents (cogs_adjustment/landed_cost/cost_revaluation), consignment ownership transfer and counts; POSTED -> REVERSED is the only allowed transition (terminal rows frozen, DELETE denied) with an audited app.immutable_maintenance override writing platform.audit_event; append-only facts (inventory_transaction* / cost_ledger_entry / cost_layer_consumption / serial_number_history / count snapshots/recounts) use the same override. Unique posted links are partial unique indexes (0033/0034). Historical Phase-0 observation (superseded): no immutable-after-posting trigger on ledger documents; only the 3 ledger fact tables revoked UPDATE/DELETE.",
    "Line/status/identity gaps from Phase 0 are closed at head 0043 by 0035: inventory_transaction_line enforces qty_base <> 0 OR movement_type IN value-only classes; status CHECKs cover inventory_transfer, transfer_order (status/fulfilment_status/receipt_status), inventory_in_transit, inventory_adjustment, inventory_worksheet and inventory_distribution; inventory_commitment_allocation.pk_alloc is a real PRIMARY KEY; the unconditional uq_commitment_source was replaced by partial uq_commitment_active_source; the duplicate uq_alloc_serial index was dropped and duplicate serial unique indexes are gone. Historical Phase-0 observation (superseded): no line qty_base <> 0 check; 8 ledger document status columns lacked CHECK; allocation had no PK; unconditional uq_commitment_source conflicted with partial active-source uniqueness; duplicate serial unique indexes existed.",
    "Value-only postings legitimately carry qty_base=0 (T-04/05/06/19/24-28 movement classes COST_ONLY, VARIANCE, REVALUATION, STANDARD_REVALUATION, COGS_ADJUST, LANDED_COST, LANDED_COST_EST, DROP_SHIP); 0035's ck_line_nonzero_qty enforces qty_base <> 0 for every other movement class.",
    "Counts at head 0043: explicit state-machine dicts, append-only snapshot/recount triggers, and the 0035 repairs are installed — ck_inventory_count_line_snapshot is snapshot_qty >= 0 (no longer a tautology), counted_qty >= 0 is conditional on non-NULL, inventory_count_snapshot carries uom_id + qty_class=ON_HAND with bin/lot/serial/uom FKs, count line has lot/serial FKs, load_positions reads ON_HAND only (IN_TRANSIT excluded) and keeps OWNED + CONSIGNED lines. Owned variance posts one signed T-20; approved consigned variance posts T-23 (never T-20); zero-variance counts legitimately end POSTED with NULL posted_transaction_id (D-05). Historical Phase-0 observation (superseded): tautology snapshot check, unconditional counted_qty>=0, no snapshot UoM, no count lot/serial FKs, no qty_class, load_positions read IN_TRANSIT, and consigned count lines had no posting path.",
    "Costing value documents at head 0043 post through the shared ledger/costing path: transition_revaluation (T-24), transition_cogs_adjustment (T-25) and transition_landed_cost (T-26/T-27) post real transactions, write REVALUE/COGS_ADJUST/LANDED cost entries, stamp posted_transaction_id and line links, and leave the document APPROVED with no txn on failure; the procurement landed-cost bridge replays the same idempotency key (one txn per landed document). Historical Phase-0 observation (superseded): revaluation/COGS post only flipped status + emitted an event with posted_transaction_id NULL, and landed cost posting lived only in the procurement bridge.",
    "Group-average costing was broken as built, not merely duplicated: the ledger costing adapter never passed location_costing_group_id, CostObject raised for GROUP_AVERAGE, and group_average_balance had no writer. item master allowed 6 costing methods while costing allowed 7 (LOT). Phase 3 fixed group resolution, the 7-value vocabulary and the canonical (item, group) item_cost object; P4-1/0041 removed the redundant group_average_balance mirror.",
    "Provenance at 0043: platform.source_document_type is the global 35-code registry (0042); LedgerService validates source types and writes LEDGER_SOURCE/LEDGER_REVERSAL edges for new postings; boundary writers adopt the DocumentLink helper; P4-3b adds the registry read API, P-00..P-07 completeness gates, offline provenance_backfill and CI wiring. Legacy free-text source_doc_type/source_doc_id columns and QUALITY_HOLD links are retained through the proposed deprecation window (earliest removal 2027-07-01, pending sign-off); posted-link FK/validated-link enforcement is deliberately app-writer + read-only gate-only (D-09). Historical as-built at 0041 (superseded): 32 distinct source_doc_type literals (incl. quality.inspection and six WMS_* codes) plus 3 event/boundary labels (PURCHASE_ORDER, STANDALONE, SALES_ORDER) in a free-text column with no registry and no ledger provenance links.",
    "Phase-3 projections at 0043 are owned by their writers: 0039 serial projection writers set current_bin_id, history from/to bin, IN_TRANSIT state and allocation events; T-10/T-11 writers set inventory_in_transit.value_base/expected_receipt_date/in_transit_ownership/holder_location_id; transfer_order_line.qty_closed is written on close/cancel; commitment allocation rows are written/released/reallocated with released_at and qty_backordered derived; inventory_balance.value_base is the detail-truth projection; inventory_balance_lot.qty_committed/expiry_date and serial customer_ref/specific_cost were retired by 0040 (expiry derives from traceability.lot). Historical Phase-0 observation (superseded): inventory_commitment_allocation had no writer and released_at was never set; serial current_bin_id/history bins/IN_TRANSIT state were never written; in_transit value/expected date, balance_lot expiry, qty_closed and in_transit_ownership were unused.",
    "Projection ownership at 0043: commitment rows + inventory_commitment_allocation are source; inventory_balance.qty_committed/qty_backordered are derived by commitment/transfer writers; inventory_in_transit is a per-TO-line derived projection written alongside the qty_class=IN_TRANSIT ledger balance; bin/lot projections are written from the same ledger detail. D-02/D-03 record the authoritative source + reconcile rule.",
    "API surface at 0044 (after tranche 2: R-12 If-Match completion + worksheet approval/SoD + D-13 reporting completeness): runtime == contract 995 paths / 1,282 ops / 1,263 scoped (0 x-skeleton, 0 contract-only/runtime-only); 276 deprecated aliases remain mounted (271 shadowed + 5 reachable compatibility; removal after a signed window) and the duplicate-shape claim is withdrawn; Idempotency-Key under R-11 + tranche 2: 765 writes = 745 required / 0 optional / 20 documented exemptions (adds worksheet approve/reject/refresh and the two internal revenue-feed routes; exemptions unchanged), shared route-level guard (stored replay from final serialized response, 409 conflict, 400 missing, 422 malformed uniformly on required routes including legacy handler-owned stores); stored-response replay/409 covers the 453 routes newly covered by R-11/tranche 2 (447 auto-wrapped + 6 manual own-store) while the 292 pre-R-11 handler-owned required routes retain legacy service/state replay semantics (pre-existing inventory-ledger replay gaps accepted residual, RESIDUAL-REGISTER §14, review 22 MAJOR-2); If-Match optional on 141 ops (0 required), 107 paths; R-12 gap paths 0; all spec-promised PATCH routes across FS-05/07/08/09/10/11/12/13/14 enforce optional If-Match with atomic version guards (stale 412 STALE_VERSION; malformed/contradictory 422 PRECONDITION_INVALID; platform-extras retains 409 VERSION_CONFLICT; platform-config retains 412 PRECONDITION_FAILED), plus FS-04 worksheet refresh/reason-code/bulk PATCHes and all FS-00 admin PATCH routes (users, roles, sso-connections, feature-flags/flags, tenant-settings; canonical + aliases); 232 schema-declared versioned GET ops over 172 paths (GET ops 517; 97 versioned-GET paths without If-Match; 32 If-Match paths without a versioned GET are list-only/action/bulk surfaces; error conventions remain per-module as documented in BACKLOG-API-AUDIT §A.5); FS-04 worksheet approval/SoD enforced (`inventory.worksheet.require_approval` default true, FS-00 approval definition + link, HARD SoD pair, principal-bound approve/reject without an `approved_by` override, default step role `admin`, approve/reject/refresh routes, WorksheetLineOut ownership/uom_id; pre-existing counts default/override remain documented residual); reporting: 23 views (18 plain + 5 materialised), /reports/revenue + /reports/revenue-detail + internal revenue feed (PUT /api/v1/internal/order-boundary/revenue-transactions + unprefixed), V-12 real revenue_base/gross_margin, LOCATION dimensions on every view (CLASS/DEPARTMENT/SUBSIDIARY where the source exposes them), export settings reporting.export_max_rows=100000 / export_page_size=10000 (export-only; non-export MAX_PAGE=500); DTO T0: 1,265 success JSON responses / 836 addl-true; 651 request bodies / 319 addl-true / 0 loose / 102 optional-wrapped / 27 wrapped permissive targets; components 931 / 929 object / 18,553 props / 783 required / 330 addl-true; T1/T1b/T2/T3 tightening pending owner sign-off; R-31 metadata FK names aligned to installed 0044 DDL (0 name drift, no rename migration) and R-32 notes refreshed; reporting has 23 typed view-backed pages + typed StockLedger + Revenue/Revenue Detail, generic export CSV/JSON continuation header, export limits per tenant settings; balances/commitments expose limit+cursor pagination. Historical API review at head 0032 (superseded): 239 duplicate normalised path shapes / 277 alias routes / 271 shadowed / 0 deprecated, 11 contract-only vs 2 runtime-only, 214/760 required Idempotency-Key, 8 handlers discarding If-Match, 100-row silent caps and 51 untyped TraceabilityResponse ops.",
    "Live NetSuite TOC research snapshot (2026-12-23; not an as-built schema claim): 1,829 anchors excluding SCM Mobile = 274 Item Record + 615 Inventory + 418 Manufacturing + 376 Vendors + 146 WMS; catalogue 1,348 = 194 + 218 + 415 + 376 + 145. Per-area row sums: 1,335 overlap / 494 live-only / 13 catalogue-only. By distinct URL: 1,337 overlap / 492 live-only / 8 catalogue-only (3 duplicate catalogue URLs and 2 mis-filed URLs). Not a claim of live exhaustive parity.",
]

OPEN_DECISIONS = [
    {"id": "D-01", "question": "Is ledger partitioning in scope? As-built movement tables are regular; costing/serial history are partitioned with hard-coded windows and no maintenance.", "recommendation": "Resolved by P4-4/P4-4a (migration 0043): keep the six existing partitioned parents with DEFAULT partitions + monthly maintenance functions and seeded jobs; do not repartition ledger tables without production volume evidence. C-16/oracle/baseline enforce minimum coverage and accept contiguous extensions; rows in DEFAULT fail C-16."},
    {"id": "D-02", "question": "Which in-transit representation is authoritative when both inventory_balance(qty_class=IN_TRANSIT) and inventory_in_transit rows exist?", "recommendation": "Ledger balance is the quantity fact; inventory_in_transit is a per-TO-line read projection with one writer and reconcile."},
    {"id": "D-03", "question": "Are inventory_commitment rows + allocations or inventory_balance.qty_committed authoritative?", "recommendation": "Commitment rows + allocations are source; balance.qty_committed is derived by commitment commands and reconciled."},
    {"id": "D-04", "question": "Can a transfer order line be partially fulfilled/received? As-built allows; NetSuite requires whole-line processing.", "recommendation": "Keep partials only as an explicit, tested extension; otherwise enforce whole-line quantities in posting and API."},
    {"id": "D-05", "question": "Should a count produce one T-20 transaction or positive + negative adjustments like NetSuite?", "recommendation": "Keep one T-20 per count for atomicity/reconciliation unless GL intent requires split; document the deviation and test the negative-stock guard."},
    {"id": "D-06", "question": "Do bin-level commitment allocations remain a first-class rule? NetSuite tracks bins on-hand only.", "recommendation": "Keep as optional picking/reservation hints; do not use for availability or cost. Remove serial uniqueness only if allocation moves to an explicit pick model."},
    {"id": "D-07", "question": "Which cost object store is canonical: item_cost, group_average_balance, layers or cost journal?", "recommendation": "Resolved by Phase 4 P4-1 (migration 0041): ItemCost is the running projection and CostLedgerEntry/layers are the facts; the repo-only group_average_balance mirror was removed. Group-average cost objects are the canonical (item, location_costing_group) item_cost rows (location_id NULL) and /api/v1/group-average-balances derives from them (NetSuite Group Average Costing: one average cost per item across group locations, no group-balance record)."},
    {"id": "D-08", "question": "What is the costing-method vocabulary: 6 item-master values or 7 costing values (LOT)?", "recommendation": "Publish one canonical 7-value enum in one module; treat LOT as a valid method; migrate check constraints."},
    {"id": "D-09", "question": "What replaces free-text source_doc_type / repeated posted_transaction_id? Which references become hard FKs?", "recommendation": "Resolved by Phase 4 P4-3/P4-3b (migrations 0042; no new table): platform.source_document_type is the global 35-code registry; LedgerService.post validates the source type and writes LEDGER_SOURCE (source document -> INVENTORY_TRANSACTION) and LEDGER_REVERSAL (original -> reversal) edges idempotently; boundary writers adopt the DocumentLink helper; registry read API, P-00..P-07 completeness gates, offline provenance_backfill (dry-run + idempotent apply) and CI wiring delivered. Legacy source_doc_type/source_doc_id columns and QUALITY_HOLD:<status> links are retained through the proposed deprecation window (earliest removal 2027-07-01, pending sign-off); posted-link FK/validated-link enforcement is kept app-writer + read-only gate-only; per-tenant registry extension is deferred."},
    {"id": "D-10", "question": "How are imports represented? T-31 absent; post_import marks rows POSTED without posting.", "recommendation": "ImportBatch is orchestration over per-row commands; each row records inventory_transaction_id; no PARTIAL->POSTED without actual transactions."},
    {"id": "D-11", "question": "Should consigned stock remain a separate module with procurement FKs and mutable consumption rows?", "recommendation": "Keep ownership dimension in ledger, move vendor-bill behind a boundary, make consumption an append-only fact or derive it."},
    {"id": "D-12", "question": "Are counts CYCLE-creatable, cancellable and negative-policy aware at approval?", "recommendation": "Include CYCLE in create/generate contract, add cancel path or remove terminal state, enforce zero/negative guard at approval under policy."},
    {"id": "D-13", "question": "Should the 21 reporting SQL views be the public read model, or should each report get a typed DTO?", "recommendation": "Treat views as internal projections; expose typed report schemas with freshness/as_of and stable slugs; never write through them."},
    {"id": "D-14", "question": "Should max sequence use UUIDv7/BIGINT and one DDL source (metadata vs migration drift)?", "recommendation": "Yes: BIGINT tenant sequence allocated atomically, UUIDv7 ids, metadata/migrations generated from one schema source."},
    {"id": "D-15", "question": "How should a physical count handle CONSIGNED positions? As built, T-20 rejects CONSIGNED lines and no alternative path is wired, so a count containing consigned stock cannot post.", "recommendation": "Recommended: exclude CONSIGNED positions from count scope (owned ON_HAND only) and filter them out of load_positions. If consigned counts are required, post their variance through the T-23 consigned adjustment path, never T-20."},
]

# --------------------------------------------------------------------------- physical table coverage
TABLE_COVERAGE: dict[str, str] = {}
for ent in ENTITIES:
    for table in ent["source_tables"]:
        if not table.startswith("platform."):
            TABLE_COVERAGE[table] = ent["id"]


def load_core_tables() -> dict[str, str]:
    """Return {schema.table: module} for the 87 inventory-core physical tables."""
    found: dict[str, str] = {}
    for module in ("item_master", "traceability", "traceability_numbered", "inventory_ledger", "costing", "counts", "consigned"):
        md = importlib.import_module(f"app.modules.{module}.tables").metadata
        for table in md.tables.values():
            # ``inventory_ledger.tables`` imports metadata that also exposes item_master/traceability
            # tables, so keep the first (owning) module attribution rather than overwriting it.
            found.setdefault(f"{table.schema}.{table.name}", module)
    return found


def validate() -> list[str]:
    errors: list[str] = []
    ids = {e["id"] for e in ENTITIES}
    domains = {d[0] for d in DOMAINS}
    for e in ENTITIES:
        if e["domain"] not in domains:
            errors.append(f"unknown domain {e['domain']} for {e['id']}")
        if not e["attributes"]:
            errors.append(f"no attributes for {e['id']}")
    for r in RELATIONSHIPS:
        for end in ("from", "to"):
            if r[end] not in ids:
                errors.append(f"relationship {r} refers to unknown entity {r[end]}")
    for sm in STATE_MACHINES:
        for target in sm["applies_to"]:
            if target not in ids:
                errors.append(f"state machine {sm['id']} refers to unknown entity {target}")
    core = load_core_tables()
    mapped = {t for t in TABLE_COVERAGE if t in core}
    missing = sorted(set(core) - mapped)
    extra = sorted(mapped - set(core))
    for m in missing:
        errors.append(f"core table not covered by an entity: {m}")
    for x in extra:
        errors.append(f"coverage entry is not a core table: {x}")
    return errors


ERD_EXCLUDED = {
    "ItemCategory", "Zone", "ItemUom", "ItemLocationPolicy", "SerialEvent", "InventoryReasonCode",
    "CountRecount", "CostLayerConsumption", "CostCategory", "LocationCostingGroup",
    "StandardCost", "CostVariance", "SourceDocumentType",
}


def build_erd() -> str:
    """Generate a readable core ERD as Mermaid erDiagram (core entities; supporting entities omitted)."""
    excluded = ERD_EXCLUDED
    lines = [
        "%% SCM Suite core inventory data model - generated by inventory-data-model/build_model.py",
        "%% Unlabelled relations are enforced foreign keys; labels with (logical)/(derived)/(migration) are not enforced as FKs today.",
        "%% Supporting entities omitted for readability: ItemCategory, ItemUom, ItemLocationPolicy, Zone, SerialEvent, InventoryReasonCode, CountRecount, CostLayerConsumption, LocationCostingGroup, StandardCost, CostCategory, CostVariance, SourceDocumentType.",
        "erDiagram",
    ]
    for ent in ENTITIES:
        if ent["id"] in excluded or not ent["erd"]:
            continue
        lines.append(f"  {ent['id']} {{")
        # first 5 domain attributes, with their type; add keys in comments in docs instead of inferring.
        for a in ent["attributes"][:5]:
            name = a["name"].split(" / ")[0].replace(".", "_").replace(" ", "_")
            typ = a["type"].split(" / ")[0].replace("(38,12)", "").replace(" ", "")
            if typ in ("enum", "code"):
                typ = "enum"
            elif typ in ("integer",):
                typ = "int"
            elif typ not in ("uuid", "text", "numeric", "int", "bool", "date", "timestamptz", "jsonb", "bigint", "array"):
                typ = "text"
            lines.append(f"    {typ} {name}")
        lines.append("  }")
    for rel in RELATIONSHIPS:
        if rel["from"] in excluded or rel["to"] in excluded:
            continue
        frm, to = rel["from"], rel["to"]
        meaning = rel["meaning"]
        if rel["enforcement"] != "fk":
            meaning += f" [{rel['enforcement']}]"
        if frm == to:
            lines.append(f"  {frm} ||--o{{ {to} : \"{meaning}\"")
            continue
        card = {"one_to_many": "||--o{", "many_to_one": "}o--||", "one_to_one": "||--o|"}.get(rel["type"], "||--o{")
        lines.append(f"  {frm} {card} {to} : \"{meaning}\"")
    return "\n".join(lines) + "\n"


def build_catalogue(payload: dict) -> str:
    """Render every entity in the JSON model as reviewable Markdown."""
    out = [
        "# Inventory entity catalogue",
        "",
        "_Generated from `inventory-data-model.json` by `build_model.py`. 52 logical entities, 87 physical core tables._",
        "",
        "A logical entity may own a header table plus child tables (for example `InventoryAdjustment` owns header + lines). "
        "`Source tables` is the as-built physical map; fields mirror the as-built schema unless the note marks them target-only/target addition. "
        "Global conventions (tenant column, surrogate id, audit fields, version, RLS) are in `INVENTORY-DATA-MODEL.md` §4.",
        "",
    ]
    for d in payload["domains"]:
        out.extend([f"## {d['name']}", "", d["summary"], ""])
        for ent in payload["entities"]:
            if ent["domain"] != d["id"]:
                continue
            out.extend([
                f"### {ent['id']}",
                "",
                f"**Kind:** `{ent['kind']}` · **Identity:** {ent['identity']}",
                "",
                ent["purpose"],
                "",
                "| Field | Type | Notes |",
                "|---|---|---|",
            ])
            for a in ent["attributes"]:
                note = a.get("note", "").replace("|", "\\|")
                out.append(f"| `{a['name']}` | {a['type']} | {note} |")
            out.append("")
            out.append("**Natural keys:** " + "; ".join(f"`{k}`" for k in ent["natural_keys"]))
            out.append("")
            out.append("**Source tables:** " + ", ".join(f"`{t}`" for t in ent["source_tables"]))
            out.append("")
            out.append("**API surface:** " + ", ".join(f"`{a}`" for a in ent["api_surface"]))
            if ent["lifecycle"]:
                out.append("")
                out.append("**States (set, not a linear order):** " + ", ".join(f"`{s}`" for s in ent["lifecycle"]) + ". Transitions are in `state_machines` in the JSON model.")
            if ent["notes"]:
                out.append("")
                out.append("**Notes:** " + " ".join(ent["notes"]))
            out.append("")
    return "\n".join(out) + "\n"


def main() -> None:
    errors = validate()
    if errors:
        raise SystemExit("MODEL VALIDATION FAILED:\n" + "\n".join(errors))
    core = load_core_tables()
    fk_path = ROOT / "verification" / "fk_edges.json"
    fk_appendix = json.loads(fk_path.read_text(encoding="utf-8")) if fk_path.exists() else None
    domains_payload = [
        {"id": did, "name": name, "summary": summary,
         "entities": [e["id"] for e in ENTITIES if e["domain"] == did]}
        for did, name, summary in DOMAINS
    ]
    payload: dict[str, Any] = {
        "meta": {
            "name": "SCM Suite core inventory data model",
            "version": "1.0.0-draft",
            "status": "draft for review",
            "date": "2026-12-22",
            "baseline": {"repo": "scm_suite", "branch": "main", "commit": BASELINE},
            "scope": "Core inventory: 87 physical tables in item_master, traceability, inventory_ledger, costing, counts, consigned; boundary modules referenced by ID only.",
            "counts": {"domains": len(domains_payload), "entities": len(ENTITIES), "relationships": len(RELATIONSHIPS), "invariants": len(INVARIANTS), "state_machines": len(STATE_MACHINES), "physical_core_tables": len(core), "mapped_physical_tables": len([t for t in TABLE_COVERAGE if t in core]), "migration_only_fks": len(fk_appendix["migration_only_fks"]) if fk_appendix else 0, "cross_entity_fk_edges": len(fk_appendix["cross_entity_edges"]) if fk_appendix else 0},
            "sources": [
                f"deployment/runtime.openapi.json: {_api_counts('deployment/runtime.openapi.json')[0]} paths / {_api_counts('deployment/runtime.openapi.json')[1]} ops",
                f"contracts/openapi/openapi.json: {_api_counts('contracts/openapi/openapi.json')[0]} paths / {_api_counts('contracts/openapi/openapi.json')[1]} ops",
                "app/modules/*/tables.py + migrations 0004-0051",
                "design/DATA-MODEL.md + design/ARCHITECTURE.md (intent, not runtime truth)",
                "Oracle NetSuite SCM help set_N1734902 (live reference checked 2026-12-22)",
            ],
            "evidence": ["research/api-review.md", "research/model-audit.md", "research/netsuite-reference.md"],
            "current_head": "0051_receiving_requirements",
            "current_head_note": "0051 adds per-assembly tracking, receiving policies, order snapshots and receipt evidence. 87 core tables, 302 core FKs. History through tranche 2 (2026-12-28): head 0044_reporting_completeness. Adds reporting.revenue_transaction + 23 reporting views (18 plain + 5 materialised) with real V-12 revenue and scoped dimensions; closes R-12 If-Match gap paths and enforces optional If-Match on all spec-promised PATCH routes (141 ops / 107 paths incl. FS-04 reason-code/bulk and FS-00 admin PATCH); enforces principal-bound worksheet approval/SoD (default approver role `admin`) + /refresh + WorksheetLineOut fields; reporting refresh functions are SECURITY DEFINER for the app role; adds revenue feed/read routes and export settings. Oracle 289 tables / 868 FKs / 830 unique constraints / 567 checks / 1,265 indexes; partitions unchanged (72 fixed + 14 anchored + 6 DEFAULT). Historical note for 0043: Phase 4 P4-4a (2026-12-28): head 0043_partition_defaults. Closes the P4-4a operational residual: adds DEFAULT partitions for the three uncovered partitioned parents (platform.audit_event_default, platform.outbox_event_default, replenishment.demand_history_default), a generalised month-maintenance helper platform._ensure_month_partition plus platform.ensure_month_partitions and replenishment.ensure_month_partitions (moving rows out of DEFAULT into new month partitions; append-only parents audit_event/outbox_event are moved safely with USER triggers suppressed only on the detached DEFAULT inside the transaction), and seeds platform.partition.maintenance / replenishment.partition.maintenance jobs. ledger.partition.maintenance now calls the existing costing/traceability functions; procurement.partition.maintenance stays a documented no-op (no procurement parent is partitioned). tools/ensure_partitions.py covers all 6 parents; C-16/oracle/baseline use a minimum-coverage policy (72 fixed months [48 costing + 24 demand] + at least 14 anchored months [6 serial + 4 audit + 4 outbox] + 6 DEFAULT = 92 minimum partitions) that accepts contiguous maintenance extensions while still flagging gaps, bad bounds, missing minimum coverage and rows in DEFAULT. Model counts unchanged (52 entities / 69 relationships / 86 core tables / 151 FK edges / 135 pairs); baseline core unchanged (86 / 57 minimum core partitions / 43 migration-only / 257 metadata / 300 installed FKs); oracle 288 tables / 865 FKs / 828 unique-PK / 561 checks / 1260 indexes, 72 fixed + 14 anchored month partitions + 6 default partitions at fresh head 0043. Remaining: P4-5a decisions, P4-3b residual, Phase 1 backlog, release conditions.",
        },
        "conventions": {
            "identity": "Internal UUID (target UUIDv7); composite unique (tenant_id,id) on every tenant table enables tenant-safe FKs.",
            "tenancy": "Every entity is tenant-owned; uniques start with tenant_id; RLS + composite FKs protect FK-enforced edges. Logical links (source_doc_id, posted_transaction_id, cost links) are not cross-tenant-safe until G-03/M-04 close them.",
            "audit": "created_at/updated_at timestamptz; created_by/updated_by; version on mutable rows; append-only facts carry business timestamps and no version.",
            "soft_delete": "Master data uses is_active/is_inactive or inactive_at; no hard delete for masters/documents; facts are append-only.",
            "quantity": "NUMERIC(38,12) base-UoM quantity, signed on the position; wire value is decimal string; conversion_factor > 0; no floats.",
            "money": "NUMERIC(38,12); value_base in tenant base currency; currency_code + exchange_rate on the posting that carried foreign txn value; no FX revaluation in Phase 1.",
            "time": "transaction_date DATE (business-effective) vs posting_at TIMESTAMPTZ (commit instant); tenant timezone resolves civil-day/period; ledger sequence per tenant; no client posting_at.",
            "partitions": "As-built (head 0044): six partitioned parents — costing.cost_ledger_entry, costing.cost_layer_consumption, traceability.serial_number_history, platform.audit_event, platform.outbox_event, replenishment.demand_history — each with a DEFAULT partition and a month-maintenance function (costing/traceability 0036; platform/replenishment 0043); ledger tables remain unpartitioned (D-01/P4-4 decision, no production volume evidence). C-16/oracle/baseline enforce minimum monthly coverage and accept contiguous extensions; rows in DEFAULT fail C-16.",
            "enums": "Closed enums are TEXT + CHECK and derived from one vocabulary; open lookups are tenant tables (reason code, category, status, UoM).",
        },
        "domains": domains_payload,
        "entities": ENTITIES,
        "relationships": RELATIONSHIPS,
        "relationship_scope": "69 principal relationships (55 drawn in ERD). The complete as-built cross-entity FK edge set (151 edges / 135 entity pairs = 116 metadata + 35 migration) is in foreign_key_appendix, plus the 43 migration-only constraints (35 of them cross-entity). It includes many supporting/hub joins and is not duplicated in relationships/ERD.",
        "foreign_key_appendix": fk_appendix,
        "invariants": INVARIANTS,
        "state_machines": STATE_MACHINES,
        "enums": ENUMS,
        "boundaries": BOUNDARIES,
        "read_models": READ_MODELS,
        "as_built_notes": AS_BUILT_NOTES,
        "open_decisions": OPEN_DECISIONS,
        "physical_table_coverage": [
            {"table": t, "entity": TABLE_COVERAGE[t], "module": core[t]} for t in sorted(core)
        ],
    }
    (ROOT / "inventory-data-model.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (ROOT / "inventory-erd.mmd").write_text(build_erd(), encoding="utf-8")
    (ROOT / "ENTITY-CATALOGUE.md").write_text(build_catalogue(payload), encoding="utf-8")
    cov = ["# Physical table coverage", "", "Every one of the 87 inventory-core tables is mapped to one logical entity in `inventory-data-model.json`. The model is logical; this is the as-built physical map.", "", "| Entity | Physical tables |", "|---|---|"]
    for e in ENTITIES:
        core_tables = [t for t in e["source_tables"] if t in core]
        if core_tables:
            cov.append(f"| {e['id']} | " + ", ".join(f"`{t}`" for t in core_tables) + " |")
    cov.extend(["", f"**Covered:** {len([t for t in TABLE_COVERAGE if t in core])} / {len(core)} core tables."])
    (ROOT / "physical-coverage.md").write_text("\n".join(cov) + "\n", encoding="utf-8")
    print(json.dumps(payload["meta"]["counts"], indent=2))


if __name__ == "__main__":
    main()
