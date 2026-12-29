"""0033_posted_link_uniqueness — one posted transaction per document, many unposted documents allowed.

G-01 / C-11: four header tables (``costing.cogs_adjustment``, ``costing.landed_cost``,
``costing.cost_revaluation``, ``consigned.consignment_ownership_transfer``) used
``UNIQUE NULLS NOT DISTINCT (tenant_id, posted_transaction_id)``, so a tenant could hold only one
unposted (NULL) document of each kind. Replace each constraint with a partial unique index
``(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL`` (the 0031 pattern).

I-02 / C-11: five ledger documents (``inventory_ledger.inventory_transfer``, ``transfer_order``,
``inventory_adjustment``, ``inventory_worksheet``, ``inventory_distribution``) had no uniqueness on
their posted link at all. Add the same partial unique index so one posted transaction cannot be
claimed by two documents while many unposted documents remain allowed.

Preflight: before any DDL, scan all nine tables for duplicate non-null ``(tenant_id,
posted_transaction_id)`` pairs and abort with an actionable message naming each table and count.
No rows are deleted or rewritten. A duplicate link is a data-integrity finding (R-03) that needs
review; the migration refuses to guess which document is authoritative.

Guarded/idempotent: a fresh DB compiled from the current metadata already has the nine indexes and
none of the four old constraints; an existing 0032 DB has the four constraints. ``IF EXISTS`` /
``IF NOT EXISTS`` and ``pg_constraint`` checks make both paths no-ops where the target state already
exists.

Downgrade restores the four ``UNIQUE NULLS NOT DISTINCT`` constraints and drops the nine indexes.
Like 0031, restoring the old constraints fails if a tenant now has more than one unposted row in one
of those four tables (the state this migration permits). A preflight raises a clear error before
issuing any DDL in that case; data must be reconciled first and documents must never be deleted.
Only the target constraints/indexes are touched; all other constraints, indexes and the 43
migration-only FKs are preserved.

Revision ID: 0033_posted_link_uniqueness
Revises: 0032_currency_global_writes
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0033_posted_link_uniqueness"
down_revision = "0032_currency_global_writes"
branch_labels = None
depends_on = None

#: ``(schema, table, old over-unique constraint name, replacement partial unique index name)``.
REPLACED_CONSTRAINTS: tuple[tuple[str, str, str, str], ...] = (
    ("costing", "cogs_adjustment", "uq_cogs_adjustment_posted", "uq_cogs_adjustment_posted"),
    ("costing", "landed_cost", "uq_landed_posted", "uq_landed_posted"),
    ("costing", "cost_revaluation", "uq_revaluation_posted", "uq_revaluation_posted"),
    (
        "consigned",
        "consignment_ownership_transfer",
        "uq_consignment_transfer_posted",
        "uq_consignment_transfer_posted",
    ),
)

#: ``(schema, table, new partial unique index name)`` for ledger documents previously unguarded.
ADDED_LEDGER_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("inventory_ledger", "inventory_transfer", "uq_inventory_transfer_posted_txn"),
    ("inventory_ledger", "transfer_order", "uq_transfer_order_posted_txn"),
    ("inventory_ledger", "inventory_adjustment", "uq_inventory_adjustment_posted_txn"),
    ("inventory_ledger", "inventory_worksheet", "uq_inventory_worksheet_posted_txn"),
    ("inventory_ledger", "inventory_distribution", "uq_inventory_distribution_posted_txn"),
)

#: All nine ``(schema, table)`` pairs whose posted links are checked and constrained.
LINK_TABLES: tuple[tuple[str, str], ...] = tuple(
    (schema, table) for schema, table, _constraint, _index in REPLACED_CONSTRAINTS
) + tuple((schema, table) for schema, table, _index in ADDED_LEDGER_INDEXES)


def _duplicate_link_samples(schema: str, table: str, limit: int = 5) -> list[tuple[str, str, int, int]]:
    """Return ``(tenant_id, posted_transaction_id, row_count, duplicate_group_count)`` samples."""
    rows = op.get_bind().execute(
        sa.text(
            f"""
            SELECT tenant_id::text AS tenant_id,
                   posted_transaction_id::text AS posted_transaction_id,
                   duplicate_count,
                   group_count
            FROM (
                SELECT tenant_id,
                       posted_transaction_id,
                       count(*) AS duplicate_count,
                       count(*) OVER () AS group_count
                FROM {schema}.{table}
                WHERE posted_transaction_id IS NOT NULL
                GROUP BY tenant_id, posted_transaction_id
                HAVING count(*) > 1
            ) AS duplicates
            ORDER BY duplicate_count DESC, tenant_id, posted_transaction_id
            LIMIT :limit
            """
        ),
        {"limit": limit},
    ).all()
    return [
        (str(row[0]), str(row[1]), int(row[2]), int(row[3]))
        for row in rows
    ]


def _has_posted_column(schema: str, table: str) -> bool:
    """Whether the table still carries ``posted_transaction_id``.

    ``0040_phase3_closure`` retires ``transfer_order.posted_transaction_id`` (D-09/M-14: stage
    links are the provenance authority).  Old migrations compile **live** metadata, so on a fresh
    rebuild the column never exists when 0033 runs; on a dirty database it does.  Skip any table
    whose column is already gone so both paths upgrade cleanly (I-05).
    """
    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = :table "
                "AND column_name = 'posted_transaction_id'"
            ),
            {"schema": schema, "table": table},
        )
        .scalar()
    )


def _preflight_no_duplicate_links() -> None:
    """Refuse the upgrade before any DDL when non-null posted links are already duplicated."""
    problems: list[str] = []
    for schema, table in LINK_TABLES:
        if not _has_posted_column(schema, table):
            continue
        samples = _duplicate_link_samples(schema, table)
        if not samples:
            continue
        group_count = samples[0][3]
        examples = "; ".join(
            f"tenant {tenant_id}, posted_transaction_id {posted_transaction_id} has {row_count} rows"
            for tenant_id, posted_transaction_id, row_count, _groups in samples
        )
        problems.append(f"  - {schema}.{table}: {group_count} duplicate link(s); e.g. {examples}")
    if problems:
        raise RuntimeError(
            "Posted-link preflight failed: duplicate non-null (tenant_id, posted_transaction_id) "
            "links exist, so the posted-link uniqueness change was not applied (no DDL was executed).\n"
            + "\n".join(problems)
            + "\nReview and resolve each duplicate without deleting documents (repoint or "
            "void/reverse the extra document, preserving audit history), then re-run "
            "`alembic upgrade head`."
        )


def _preflight_downgrade_no_multiple_unposted() -> None:
    """Refuse the downgrade before any DDL when restoring NULLS NOT DISTINCT could not succeed."""
    problems: list[str] = []
    for schema, table, _constraint, _index in REPLACED_CONSTRAINTS:
        rows = op.get_bind().execute(
            sa.text(
                f"""
                SELECT tenant_id::text AS tenant_id, count(*) AS unposted_count
                FROM {schema}.{table}
                WHERE posted_transaction_id IS NULL
                GROUP BY tenant_id
                HAVING count(*) > 1
                ORDER BY count(*) DESC, tenant_id
                LIMIT 5
                """
            )
        ).all()
        if rows:
            examples = "; ".join(
                f"tenant {row[0]} has {int(row[1])} unposted rows" for row in rows
            )
            problems.append(f"  - {schema}.{table}: {examples}")
    if problems:
        raise RuntimeError(
            "Posted-link downgrade preflight failed: restoring UNIQUE NULLS NOT DISTINCT allows at "
            "most one unposted document per tenant in each of the four header tables, but multiple "
            "unposted rows exist. No DDL was executed and no documents were deleted.\n"
            + "\n".join(problems)
            + "\nReconcile the extra unposted documents (for example void/cancel them with audit "
            "history) before downgrading, or stay at 0033. Rollback must not delete business documents."
        )


def _drop_old_constraint(schema: str, table: str, constraint: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{constraint}' AND conrelid = '{schema}.{table}'::regclass
            ) THEN
                ALTER TABLE {schema}.{table} DROP CONSTRAINT {constraint};
            END IF;
        END $$;
        """
    )


def _create_posted_unique_index(schema: str, table: str, index: str) -> None:
    op.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {schema}.{table}"
        " (tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL"
    )


def _restore_old_constraint(schema: str, table: str, constraint: str, index: str) -> None:
    # If the constraint is already present (e.g. a re-run after an interrupted downgrade), its
    # constraint-owned index holds the name; leave it alone instead of trying to drop the index.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{constraint}' AND conrelid = '{schema}.{table}'::regclass
            ) THEN
                NULL;
            ELSE
                DROP INDEX IF EXISTS {schema}.{index};
                ALTER TABLE {schema}.{table} ADD CONSTRAINT {constraint}
                    UNIQUE NULLS NOT DISTINCT (tenant_id, posted_transaction_id);
            END IF;
        END $$;
        """
    )


def upgrade() -> None:
    _preflight_no_duplicate_links()
    for schema, table, constraint, index in REPLACED_CONSTRAINTS:
        _drop_old_constraint(schema, table, constraint)
        _create_posted_unique_index(schema, table, index)
    for schema, table, index in ADDED_LEDGER_INDEXES:
        if not _has_posted_column(schema, table):
            continue  # retired by 0040 on fresh builds (transfer_order)
        _create_posted_unique_index(schema, table, index)


def downgrade() -> None:
    _preflight_downgrade_no_multiple_unposted()
    for schema, table, constraint, index in REPLACED_CONSTRAINTS:
        _restore_old_constraint(schema, table, constraint, index)
    for schema, _table, index in ADDED_LEDGER_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {schema}.{index}")
