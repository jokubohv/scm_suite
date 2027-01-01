"""Tenant-private supplier accounts, external observations, purchase intents and syncs."""

from collections.abc import Callable

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID


def register_supplier_tables(
    mk: Callable[..., Table],
    fk: Callable[..., ForeignKeyConstraint],
) -> tuple[Table, ...]:
    """Use the procurement table builder without extending the historical migration tuples."""
    connection = mk(
        "supplier_connection",
        [
            Column("vendor_id", UUID, nullable=False),
            Column("provider", Text, nullable=False),
            Column("account_ref", Text, nullable=False),
            Column("credential_ref", Text, nullable=False),
            Column("status", Text, nullable=False, server_default=text("'INACTIVE'")),
            Column("tested_at", DateTime(timezone=True)),
            Column("allow_orders", Boolean, nullable=False, server_default=text("false")),
            Column("sync_minutes", Integer),
            Column("next_sync_at", DateTime(timezone=True)),
        ],
        extra=[
            fk("vendor_id", "procurement", "vendor"),
            UniqueConstraint("tenant_id", "provider", "account_ref", name="uq_supplier_connection_account"),
            CheckConstraint("status IN ('INACTIVE', 'ENABLED', 'PAUSED')", name="status"),
            CheckConstraint("sync_minutes > 0", name="sync_minutes"),
        ],
        indexes=[("due", "status", "next_sync_at")],
    )
    offer = mk(
        "supplier_offer",
        [
            Column("connection_id", UUID, nullable=False),
            Column("code", Text, nullable=False),
            Column("item_vendor_id", UUID),
            Column("snapshot", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
            Column("observed_at", DateTime(timezone=True)),
            Column("private_balance", JSONB),
            Column("balance_at", DateTime(timezone=True)),
        ],
        extra=[
            fk("connection_id", "procurement", "supplier_connection"),
            fk("item_vendor_id", "procurement", "item_vendor"),
            UniqueConstraint("tenant_id", "connection_id", "code", name="uq_supplier_offer_code"),
        ],
    )
    order = mk(
        "supplier_order",
        [
            Column("connection_id", UUID, nullable=False),
            Column("purchase_order_id", UUID, nullable=False),
            Column("status", Text, nullable=False, server_default=text("'DRAFT'")),
            Column("selection", JSONB, nullable=False),
            Column("payload_digest", Text),
            Column("confirmed_by", UUID),
            Column("confirmed_at", DateTime(timezone=True)),
            Column("batch_number", Text),
            Column("outcome", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
        ],
        extra=[
            fk("connection_id", "procurement", "supplier_connection"),
            fk("purchase_order_id", "procurement", "purchase_order"),
            UniqueConstraint("tenant_id", "purchase_order_id", name="uq_supplier_order_po"),
            UniqueConstraint("tenant_id", "connection_id", "batch_number", name="uq_supplier_order_batch"),
            CheckConstraint(
                "status IN ('DRAFT', 'READY', 'SENDING', 'UNKNOWN', 'REJECTED', 'ACKNOWLEDGED', 'PARTIAL')",
                name="status",
            ),
        ],
        indexes=[("status", "status", "updated_at")],
    )
    sync = mk(
        "supplier_sync",
        [
            Column("connection_id", UUID, nullable=False),
            Column("status", Text, nullable=False, server_default=text("'PENDING'")),
            Column("operation", Text, nullable=False),
            Column("details", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
            Column("completed_at", DateTime(timezone=True)),
        ],
        extra=[
            fk("connection_id", "procurement", "supplier_connection"),
            CheckConstraint("status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED')", name="status"),
        ],
        indexes=[("status", "status", "created_at")],
    )
    return connection, offer, order, sync
