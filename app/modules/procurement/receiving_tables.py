"""Append-only requirements and evidence scoped to a single physical purchase."""

from sqlalchemy import CheckConstraint, Column, DateTime, Index, Integer, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID


def register_receiving_tables(mk, fk):
    policy = mk(
        "receiving_requirement_revision",
        [
            Column("item_id", UUID, nullable=False),
            Column("revision", Integer, nullable=False),
            Column("policy", JSONB, nullable=False),
        ],
        extra=[
            fk("item_id", "item_master", "item"),
            UniqueConstraint("tenant_id", "item_id", "revision", name="uq_receiving_policy_revision"),
            CheckConstraint("revision > 0 AND jsonb_typeof(policy) = 'object'", name="policy_content"),
        ],
    )
    snapshot = mk(
        "po_line_receiving_snapshot",
        [
            Column("purchase_order_line_id", UUID, nullable=False),
            Column("requirement_id", UUID, nullable=False),
        ],
        extra=[
            fk("purchase_order_line_id", "procurement", "purchase_order_line"),
            fk("requirement_id", "procurement", "receiving_requirement_revision"),
            UniqueConstraint("tenant_id", "purchase_order_line_id", name="uq_line_receiving_snapshot"),
        ],
    )
    evidence = mk(
        "receipt_check",
        [
            Column("item_receipt_id", UUID, nullable=False),
            Column("item_receipt_line_id", UUID, nullable=False),
            Column("item_receipt_detail_id", UUID),
            Column("check_key", Text, nullable=False),
            Column("observed", JSONB, nullable=False),
            Column("actor_id", UUID, nullable=False),
            Column("ended_at", DateTime(timezone=True)),
            Column("parent_serial_id", UUID),
            Column("component_item_id", UUID),
            Column("child_serial", Text),
            Column("vendor_id", UUID),
        ],
        extra=[
            fk("item_receipt_id", "procurement", "item_receipt"),
            fk("item_receipt_line_id", "procurement", "item_receipt_line"),
            fk("item_receipt_detail_id", "procurement", "item_receipt_detail"),
            fk("parent_serial_id", "traceability", "serial_number"),
            fk("component_item_id", "item_master", "item"),
            fk("vendor_id", "procurement", "vendor"),
            CheckConstraint(
                "child_serial IS NULL OR (parent_serial_id IS NOT NULL AND vendor_id IS NOT NULL "
                "AND component_item_id IS NOT NULL)",
                name="child_identity",
            ),
        ],
        indexes=[("receipt", "item_receipt_id")],
    )
    Index(
        "uq_receipt_check_active",
        evidence.c.tenant_id,
        evidence.c.item_receipt_line_id,
        evidence.c.item_receipt_detail_id,
        evidence.c.check_key,
        unique=True,
        postgresql_nulls_not_distinct=True,
        postgresql_where=text("ended_at IS NULL"),
    )
    Index(
        "uq_receipt_slot_active",
        evidence.c.tenant_id,
        evidence.c.parent_serial_id,
        evidence.c.check_key,
        unique=True,
        postgresql_where=text("parent_serial_id IS NOT NULL AND ended_at IS NULL"),
    )
    Index(
        "uq_receipt_component_active",
        evidence.c.tenant_id,
        evidence.c.vendor_id,
        evidence.c.component_item_id,
        evidence.c.child_serial,
        unique=True,
        postgresql_where=text("child_serial IS NOT NULL AND ended_at IS NULL"),
    )
    return policy, snapshot, evidence
