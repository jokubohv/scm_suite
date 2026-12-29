"""0042 — Phase 4 / P4-3 (D-09): source-document registry + ledger provenance slice.

Decision: ``inventory-data-model/phase4/PHASE4-PLAN.md`` P4-3, ``phase3/DECISIONS.md`` D-09,
``phase4/provenance.md``. NetSuite references (reference data only; no NetSuite parity claimed):
Inventory Transfer Orders (https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html)
— transfer orders are linked to related item fulfillments and item receipts; source transactions
are the audit trail. There is no NetSuite ``DocumentLink`` record for this repo's ledger, so the
repo keeps explicit ``platform.document_link`` edges plus a source-type registry.

A. New global reference table ``platform.source_document_type``
----------------------------------------------------------------
One row per registered ``source_doc_type`` code (the vocabulary of the legacy free-text
``inventory_transaction.source_doc_type`` and of ``document_link.from_type`` on ``LEDGER_SOURCE``
edges). Global/system reference data, like ``platform.currency``: ``code`` is the primary key, no
``tenant_id`` and no RLS — every tenant reads the same system-managed codes; only the migration
owner writes (the application role gets SELECT only when the role exists). Columns: ``code`` PK,
``label``, ``domain`` (INVENTORY / PROCUREMENT / COSTING / MANUFACTURING / WMS / QUALITY /
CONSIGNED / SALES), ``description``, ``is_active`` (a retired code stays readable for historical
provenance but is refused for new provenance), ``created_at``, ``updated_at``, ``version``.
Constraints: PK ``code``; CHECK code format (same shape as the public document-link entity-type
pattern, 1–64 chars; case-sensitive — ``quality.inspection`` keeps its dotted lower-case legacy
form); CHECK domain; index ``(domain, is_active)``; touch trigger on update.

B. Seed — all 35 source-document type codes used by the application
-------------------------------------------------------------------
The seed is the exhaustive inventory of ``source_doc_type`` literals assigned in non-test app code
at head 0041 (``app/modules``, ``app/core``, ``app/api``), including ``quality.inspection`` and
the six ``WMS_*`` codes. ``IMPORT`` is **not** a ``source_doc_type``: imports post as an
``INVENTORY_ADJUSTMENT`` (``adjustment_source = 'IMPORT'``) with batch/row links.
``PURCHASE_ORDER`` / ``STANDALONE`` are vendor-bill event source labels and ``SALES_ORDER`` is an
order-boundary demand source; they are seeded for vocabulary completeness though they do not
currently create ledger provenance edges. ``STANDARD`` is a work-order/assembly type, not a
source-document type, and is not a registry code. Seed is idempotent: ``ON CONFLICT (code) DO
NOTHING``.

C. Compatibility / fresh-rebuild path
-------------------------------------
* ``inventory_transaction.source_doc_type`` / ``source_doc_id`` stay (no column dropped, no
  rewrite); existing rows are not backfilled with links and are not touched.
* Fresh rebuild: ``0001_platform_core`` does not create the table (it is not in
  ``REVISION_0001_TABLES``); this revision creates it from the SQLAlchemy metadata via
  ``create_table`` and seeds it. ``downgrade 0041`` drops the table (``DROP TABLE IF EXISTS``);
  the legacy columns and any existing document_link edges remain, so a downgrade only removes the
  lookup. Re-upgrade recreates and re-seeds the same rows.
* No data migration: the registry is code-owned reference data; the legacy columns are the
  compatibility record, and the first posting after upgrade writes its own ``LEDGER_SOURCE`` edge.
  Existing rows with an unregistered legacy label remain readable; a *new* posting (or reversal)
  carrying that label is rejected with ``UNKNOWN_SOURCE_DOCUMENT_TYPE`` until it uses a registered
  code (fresh-rebuild path has no legacy rows).
"""

from __future__ import annotations

from alembic import op

from app.core.models import platform as models
from app.core.models.schema_ddl import create_table, drop_table, install_updated_at_trigger

revision = "0042_source_document_registry"
down_revision = "0041_group_average_consolidation"
branch_labels = None
depends_on = None

TABLE = "platform.source_document_type"

#: (code, label, domain, description) — exhaustive source_doc_type vocabulary of app code at 0041.
SOURCE_DOCUMENT_TYPES: tuple[tuple[str, str, str, str], ...] = (
    # ---------------------------------------------------------------- inventory ledger documents
    ("INVENTORY_ADJUSTMENT", "Inventory adjustment", "INVENTORY",
     "Inventory adjustment document (T-07/T-08); imports post through an adjustment with adjustment_source=IMPORT"),
    ("INVENTORY_WORKSHEET", "Inventory worksheet", "INVENTORY",
     "Inventory worksheet document (T-08 worksheet posting)"),
    ("INVENTORY_TRANSFER", "Inventory transfer", "INVENTORY",
     "One-step inventory transfer document (T-09)"),
    ("INVENTORY_DISTRIBUTION", "Inventory distribution", "INVENTORY",
     "Inventory distribution document"),
    ("INVENTORY_COUNT", "Inventory count", "INVENTORY",
     "Inventory count; T-20 owned variance and T-23 consigned adjustment post against the count"),
    ("TRANSFER_ORDER", "Transfer order", "INVENTORY",
     "Transfer order; T-10 fulfilment / T-11 receipt legs link through transfer_order_stage_link"),
    ("ORDER_FULFILLMENT", "Order fulfillment", "INVENTORY",
     "Order fulfillment document (T-12/T-14)"),
    ("ORDER_RETURN", "Order return", "INVENTORY",
     "Order return document (T-13)"),
    # --------------------------------------------------------------------------- procurement
    ("ITEM_RECEIPT", "Item receipt", "PROCUREMENT",
     "Item receipt (T-01 receipt; estimated landed-cost bridge source)"),
    ("VENDOR_BILL", "Vendor bill", "PROCUREMENT",
     "Vendor bill (T-04; actual landed-cost bridge source)"),
    ("VENDOR_BILL_VARIANCE", "Vendor bill variance", "PROCUREMENT",
     "Vendor bill variance (T-06)"),
    ("VENDOR_BILL_LANDED_COST_VARIANCE", "Vendor bill landed-cost variance", "PROCUREMENT",
     "Vendor bill landed-cost variance (T-06 landed-cost variance)"),
    ("VENDOR_CREDIT", "Vendor credit", "PROCUREMENT",
     "Vendor credit (T-05)"),
    ("VENDOR_RETURN", "Vendor return authorization", "PROCUREMENT",
     "Vendor return authorization (T-03)"),
    ("SPECIAL_ORDER_LINK", "Special order link", "PROCUREMENT",
     "Special order link (T-28 drop-ship)"),
    ("PURCHASE_ORDER", "Purchase order", "PROCUREMENT",
     "Purchase order; vendor-bill event source reference (no direct ledger posting in this repo)"),
    ("STANDALONE", "Standalone vendor bill", "PROCUREMENT",
     "Standalone vendor-bill marker used as an event source label when no PO/receipt is linked"),
    # ------------------------------------------------------------------------------- costing
    ("COST_REVALUATION", "Cost revaluation", "COSTING",
     "Cost revaluation (T-24)"),
    ("COST_REVALUATION_REVERSAL", "Cost revaluation reversal", "COSTING",
     "Reversal of a cost revaluation (T-24)"),
    ("COGS_ADJUSTMENT", "COGS adjustment", "COSTING",
     "COGS adjustment (T-25)"),
    ("COGS_ADJUSTMENT_REVERSAL", "COGS adjustment reversal", "COSTING",
     "Reversal of a COGS adjustment (T-25)"),
    ("LANDED_COST", "Landed cost", "COSTING",
     "Landed cost (T-26/T-27 when not bridged to an item receipt or vendor bill)"),
    ("LANDED_COST_REVERSAL", "Landed cost reversal", "COSTING",
     "Reversal of a landed cost (T-26/T-27)"),
    # -------------------------------------------------------------------------- manufacturing
    ("ASSEMBLY_BUILD", "Assembly build", "MANUFACTURING",
     "Assembly build (T-15)"),
    ("ASSEMBLY_UNBUILD", "Assembly unbuild", "MANUFACTURING",
     "Assembly unbuild (T-16)"),
    ("WIP_TRANSACTION", "Work-order WIP transaction", "MANUFACTURING",
     "Work-order WIP transaction: issue, completion and close (T-17/T-18/T-19)"),
    # ----------------------------------------------------------------------------------- WMS
    ("WMS_INVENTORY_CREATE", "WMS inventory create", "WMS",
     "WMS inventory create posting (T-07 adjustment)"),
    ("WMS_PUTAWAY_TASK", "WMS putaway task", "WMS",
     "WMS putaway task posting (T-29 bin transfer)"),
    ("WMS_PICK_TASK", "WMS pick task", "WMS",
     "WMS pick task posting (T-12 fulfillment)"),
    ("WMS_SHIPMENT", "WMS shipment", "WMS",
     "WMS shipment posting (T-12 fulfillment)"),
    ("WMS_REPLENISHMENT_TASK", "WMS replenishment task", "WMS",
     "WMS replenishment task posting (T-29 bin transfer)"),
    ("WMS_STATUS_CHANGE_TASK", "WMS status change task", "WMS",
     "WMS status change task posting (T-30)"),
    # -------------------------------------------------------------------------------- quality
    ("quality.inspection", "Quality inspection", "QUALITY",
     "Quality inspection hold/release status change (T-30); legacy dotted lower-case code kept exactly"),
    # ------------------------------------------------------------------------------- consigned
    ("CONSIGNMENT_TRANSFER", "Consignment ownership transfer", "CONSIGNED",
     "Consignment ownership transfer (T-21 receipt-to-consigned / T-22 consume-on-sale / T-23 adjustment)"),
    # ----------------------------------------------------------------------------------- sales
    ("SALES_ORDER", "Sales order", "SALES",
     "Sales order; external order-boundary open-demand source document (not a ledger posting source in this repo)"),
)

#: The 35 codes as a set (handy for tests/tools; no duplicate may be seeded).
SOURCE_DOCUMENT_TYPE_CODES: frozenset[str] = frozenset(row[0] for row in SOURCE_DOCUMENT_TYPES)
if len(SOURCE_DOCUMENT_TYPES) != len(SOURCE_DOCUMENT_TYPE_CODES):  # pragma: no cover - static guard
    raise RuntimeError("duplicate source_document_type seed code")


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def seed_sql() -> str:
    """Idempotent multi-row seed for the 35 registry codes."""
    values = ",\n        ".join(
        "("
        + ", ".join(_sql_literal(part) for part in (code, label, domain, description))
        + ", true)"
        for code, label, domain, description in SOURCE_DOCUMENT_TYPES
    )
    return (
        f"INSERT INTO {TABLE} (code, label, domain, description, is_active)\n"
        f"        VALUES\n        {values}\n"
        "        ON CONFLICT (code) DO NOTHING"
    )


def upgrade() -> None:
    # Created from metadata so the installed shape is the metadata shape (column order, PK,
    # checks, index); 0001 never created it, so this is also the fresh-build path.
    create_table(op, models.source_document_type)
    install_updated_at_trigger(op, "source_document_type")
    op.execute(seed_sql())
    # Global reference rows: read-only for the runtime role (the migration owner seeds/writes).
    # Role existence guard matches the FS-00 migrations (plain dev DBs have no runtime roles).
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') THEN
                EXECUTE 'GRANT SELECT ON {TABLE} TO platform_app';
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    # Code-owned vocabulary: a downgrade removes the lookup only. Legacy source_doc_type/id
    # columns and existing document_link rows stay untouched; re-upgrade re-seeds the same codes.
    drop_table(op, models.source_document_type)
