"""SQLAlchemy Core metadata for the reporting-owned base table (D-13/0044).

FS-15 was view-only through migration 0043. Migration ``0044_reporting_completeness`` adds the first
reporting-owned base table, ``reporting.revenue_transaction`` — the tenant-scoped external
order-boundary revenue feed that backs V-22 ``v_revenue``, V-23 ``v_revenue_detail`` and the
profitability V-12 ``revenue_base``/``gross_margin`` columns. The read models themselves remain SQL
views defined in ``app.modules.reporting.views`` (not in this metadata); only the feed table lives
here so the repository metadata union, FK appendix and installed-catalog reconciliation include it.

Migration 0044 creates the table, indexes, RLS tenant policy (``app.tenant_id``) and ``platform_app``
grants explicitly (matching the other reporting schema conventions). The table is never written by
reporting read paths; only the service-scope revenue feed endpoint replaces/upserts rows.
"""

from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.migrations.base import NAMING_CONVENTION

metadata = MetaData(schema="reporting", naming_convention=NAMING_CONVENTION)
UUID_T = UUID(as_uuid=True)
MONEY = Numeric(38, 12)
QTY = Numeric(38, 12)
STAMP = DateTime(timezone=True)

revenue_transaction = Table(
    "revenue_transaction",
    metadata,
    Column("id", UUID_T, nullable=False),
    Column("tenant_id", UUID_T, nullable=False),
    Column("transaction_number", Text, nullable=False),
    Column("line_number", Integer, nullable=False, server_default=text("1")),
    Column("transaction_date", Date, nullable=False),
    Column("item_id", UUID_T, nullable=False),
    Column("location_id", UUID_T, nullable=False),
    Column("quantity_sold", QTY, nullable=False),
    Column("sales_price", MONEY, nullable=False, server_default=text("0")),
    Column("total_revenue", MONEY, nullable=False),
    Column("currency_code", Text, nullable=False, server_default=text("'USD'")),
    Column("external_ref", Text, nullable=True),
    Column("created_at", STAMP, nullable=False, server_default=text("now()")),
    Column("updated_at", STAMP, nullable=False, server_default=text("now()")),
    Column("version", Integer, nullable=False, server_default=text("1")),
    PrimaryKeyConstraint("id", name="pk_revenue_transaction"),
    UniqueConstraint("tenant_id", "transaction_number", "line_number", name="uq_revenue_transaction_line"),
    ForeignKeyConstraint(["tenant_id"], ["platform.tenant.id"], name="fk_revenue_transaction_tenant"),
    ForeignKeyConstraint(
        ["tenant_id", "item_id"], ["item_master.item.tenant_id", "item_master.item.id"],
        name="fk_revenue_transaction_item",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "location_id"], ["traceability.location.tenant_id", "traceability.location.id"],
        name="fk_revenue_transaction_location",
    ),
    CheckConstraint("line_number >= 1", name="ck_revenue_transaction_line_number"),
    CheckConstraint("quantity_sold > 0", name="ck_revenue_transaction_qty_positive"),
    CheckConstraint("sales_price >= 0", name="ck_revenue_transaction_sales_price_nonneg"),
    CheckConstraint("total_revenue >= 0", name="ck_revenue_transaction_total_nonneg"),
    CheckConstraint("currency_code ~ '^[A-Z]{3}$'", name="ck_revenue_transaction_currency"),
    CheckConstraint("version >= 1", name="ck_revenue_transaction_version"),
)
Index("ix_revenue_transaction_item_date", revenue_transaction.c.tenant_id, revenue_transaction.c.item_id,
      revenue_transaction.c.transaction_date)
Index("ix_revenue_transaction_location_date", revenue_transaction.c.tenant_id,
      revenue_transaction.c.location_id, revenue_transaction.c.transaction_date)
Index("ix_revenue_transaction_date", revenue_transaction.c.tenant_id, revenue_transaction.c.transaction_date)

REPORTING_TABLES: tuple[Table, ...] = (revenue_transaction,)
ALL_TABLES: tuple[Table, ...] = REPORTING_TABLES

__all__ = ["metadata", "revenue_transaction", "REPORTING_TABLES", "ALL_TABLES", "UUID_T", "MONEY", "QTY", "STAMP"]
