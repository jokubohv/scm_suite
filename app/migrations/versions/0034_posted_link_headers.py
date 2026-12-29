"""0034_posted_link_headers — remaining header/variance posted links are one-to-one.

Phase 2 slice 2 (I-02 / C-11 remainder). Slice 1 (0033) covered the four over-unique costing/consignment
headers and the five ledger documents. This revision adds the same partial unique guard
``(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL`` to the remaining
document-header tables whose writers stamp exactly one posted inventory/cost transaction per document,
plus the vendor-bill variance event row whose writer is one-to-one per row:

* ``procurement.item_receipt`` — ``post_receipt`` creates one T-01 transaction and then sets the receipt's
  ``posted_transaction_id`` (``procurement/service.py``).
* ``procurement.vendor_bill`` — ``post_bill`` creates at most one T-04 ``post_vendor_bill`` transaction and
  sets the bill's ``posted_transaction_id``.
* ``procurement.vendor_bill_variance`` — child variance event row under ``vendor_bill_line``, but the
  bill-posting writer calls ``post_variance`` once per variance row (idempotency key
  ``bill-variance:{variance_id}``) and stamps that row with its own T-06 variance transaction; no writer
  shares one transaction across variance rows, so ``(tenant_id, posted_transaction_id)`` is one-to-one.
* ``procurement.vendor_credit`` — ``post_credit`` creates at most one T-05 ``post_vendor_credit`` transaction
  and sets the credit's ``posted_transaction_id``.
* ``procurement.vendor_return_authorization`` — ``ship_return`` creates one T-03 transaction and sets the
  return header's ``posted_transaction_id``.
* ``procurement.special_order_link`` — ``fulfil_dropship`` is a top-level one-link document (no child lines)
  that creates one T-28 transaction and sets the link's ``posted_transaction_id``.
* ``manufacturing.assembly_build`` — ``post_build`` creates one T-15 transaction and sets the build header's
  ``posted_transaction_id``.
* ``manufacturing.assembly_unbuild`` — ``post_unbuild`` creates one T-16 transaction and sets the unbuild
  header's ``posted_transaction_id``.

**Deliberately excluded (multi-row child tables; no unique index added):**

* ``manufacturing.assembly_unbuild_component`` — child row of ``assembly_unbuild``. No writer sets its
  ``posted_transaction_id`` today; when one does, multiple component rows of the same unbuild may
  legitimately carry the parent T-16 transaction. The parent header already gets the guard here.
* ``costing.cogs_adjustment_line`` — child row of ``cogs_adjustment``. No writer sets its
  ``posted_transaction_id`` today; multiple lines of one COGS adjustment may legitimately share the
  adjustment's eventual T-25 transaction. The parent header is already guarded since 0033.

Preflight: before any DDL, scan **only these eight tables** for duplicate non-null
``(tenant_id, posted_transaction_id)`` pairs and abort with an actionable message naming each table and
count. The nine tables guarded by 0033 are not rechecked and are not modified by this revision. No rows
are deleted or rewritten; a duplicate link is an R-03 data-integrity finding.

Guarded/idempotent: a fresh DB compiled from the current metadata already has the eight indexes
(0017/0020 compile current metadata); an existing 0033 DB has none of them. ``CREATE UNIQUE INDEX IF NOT
EXISTS`` makes both paths safe.

Downgrade only drops the eight indexes. No constraint existed before 0034 and none is restored, so no data
can block rollback; no documents are deleted. (Unlike 0033 there is no NULLS NOT DISTINCT restore step and
therefore no downgrade preflight is needed.)

Revision ID: 0034_posted_link_headers
Revises: 0033_posted_link_uniqueness
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0034_posted_link_headers"
down_revision = "0033_posted_link_uniqueness"
branch_labels = None
depends_on = None

#: ``(schema, table, partial unique index name)`` for the eight one-txn-per-row posted-link tables.
TARGET_TABLES: tuple[tuple[str, str, str], ...] = (
    ("procurement", "item_receipt", "uq_item_receipt_posted_txn"),
    ("procurement", "vendor_bill", "uq_vendor_bill_posted_txn"),
    ("procurement", "vendor_bill_variance", "uq_vendor_bill_variance_posted_txn"),
    ("procurement", "vendor_credit", "uq_vendor_credit_posted_txn"),
    (
        "procurement",
        "vendor_return_authorization",
        "uq_vendor_return_authorization_posted_txn",
    ),
    ("procurement", "special_order_link", "uq_special_order_link_posted_txn"),
    ("manufacturing", "assembly_build", "uq_assembly_build_posted_txn"),
    ("manufacturing", "assembly_unbuild", "uq_assembly_unbuild_posted_txn"),
)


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
    return [(str(row[0]), str(row[1]), int(row[2]), int(row[3])) for row in rows]


def _preflight_no_duplicate_links() -> None:
    """Refuse the upgrade before any DDL when non-null header posted links are already duplicated."""
    problems: list[str] = []
    for schema, table, _index in TARGET_TABLES:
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
            "Posted-link preflight failed (0034 header tables): duplicate non-null "
            "(tenant_id, posted_transaction_id) links exist, so the header posted-link uniqueness change "
            "was not applied (no DDL was executed).\n"
            + "\n".join(problems)
            + "\nReview and resolve each duplicate without deleting documents (repoint or "
            "void/reverse the extra document, preserving audit history), then re-run "
            "`alembic upgrade head`."
        )


def upgrade() -> None:
    _preflight_no_duplicate_links()
    for schema, table, index in TARGET_TABLES:
        op.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {schema}.{table}"
            " (tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL"
        )


def downgrade() -> None:
    # Dropping the eight indexes is always safe: 0034 introduced no constraint and restores none, and it
    # never touches rows. Pre-0034 these headers had no posted-link uniqueness.
    for schema, _table, index in TARGET_TABLES:
        op.execute(f"DROP INDEX IF EXISTS {schema}.{index}")
