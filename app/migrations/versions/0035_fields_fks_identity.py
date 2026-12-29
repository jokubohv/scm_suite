"""0035_fields_fks_identity — Phase 2 step 4 fields/constraints + C-14 FKs + allocation identity.

SCM's current data is disposable and a fresh rebuild is acceptable; this revision still guards the
existing-DB path with read-only preflights and conditional DDL, and it never deletes or rewrites rows.

Fields and constraints
----------------------
* ``inventory_transaction_line``: new CHECK ``qty_base <> 0 OR movement_type IN (value-only classes)``.
  The value-only classes are the ones ``inventory_ledger.service.VALUE_ONLY_MOVEMENT_TYPE`` writes for
  T-04/05/06/19/24-28 (COST_ONLY, VARIANCE, REVALUATION, COGS_ADJUST, LANDED_COST, LANDED_COST_EST,
  DROP_SHIP; STANDARD_REVALUATION is the legacy spelling of the same value-only class). Physical
  movement types with qty 0 are rejected.
* ``counts.inventory_count_line``: the tautology ``ck_inventory_count_line_snapshot``
  (``snapshot_qty = snapshot_qty``) becomes the real check ``snapshot_qty >= 0``.
* ``counts.inventory_count_snapshot``: target columns ``uom_id`` (nullable, FK to item_master.uom) and
  ``qty_class`` (nullable, CHECK ``qty_class = 'ON_HAND'``, default ``ON_HAND`` for **new** rows only —
  existing 0034 snapshot rows stay NULL; no old row is updated/backfilled). Writer population of these
  target columns remains Phase 3 (M-17/M-07); no API field is accepted-and-ignored here.
* ``inventory_ledger.inventory_worksheet_line``: ``uom_id`` (nullable, FK uom) and ``ownership``
  (NOT NULL DEFAULT 'OWNED', CHECK OWNED/CONSIGNED; existing writer inserts still work via the default).
* Status CHECKs (explicit family sets from the as-built writers + state machines):
  ``inventory_transfer.status``; ``transfer_order.status`` / ``fulfilment_status`` / ``receipt_status``;
  ``inventory_in_transit.status``; ``inventory_adjustment.status``; ``inventory_worksheet.status``;
  ``inventory_distribution.status``.
* Document-number uniqueness: the five ledger documents already have ``(tenant_id, document_number)``
  UNIQUE constraints; the three costing documents whose writers generate document numbers on transition
  (``COGS-…``, ``REVAL-…``, ``LC-…``) get partial unique indexes
  ``(tenant_id, document_number) WHERE document_number IS NOT NULL``.
* Allocation identity: ``inventory_commitment_allocation``'s ``pk_alloc`` unique constraint becomes the
  real PRIMARY KEY on its natural key ``(tenant_id, commitment_id, allocation_seq)``; the duplicate
  0009 ``uq_alloc_serial`` index (identical to 0013's ``uq_alloc_active_serial``) is dropped; and the
  unconditional ``uq_commitment_source`` constraint is dropped in favour of the existing partial
  ``uq_commitment_active_source`` index (one ACTIVE commitment per source line; terminal commitments
  remain for audit, so a source line may be committed again after release, matching the writer's
  IntegrityError -> existing ACTIVE lookup).

C-14 missing FKs (33, all validated, all composite ``(tenant_id, col) -> (tenant_id, id)``)
-----------------------------------------------------------------------------------------------
Added in metadata AND here, so a fresh build already has them and an existing 0034 DB gets them:
balances/bin/lot -> item/location/status (+ balance_bin.bin), commitment -> item/location/status,
allocation -> bin, in-transit -> transfer_order_line/item/from_location/to_location,
detail -> header + bin + status, count line -> lot/serial, count snapshot -> bin/lot/serial/uom,
worksheet line -> item/location/status/bin/uom/reason_code. Existing lot/serial FKs added by 0013
(``fk_<table>_lot_id`` / ``fk_<table>_serial_id``), the line item/location/status/uom FKs added by
0008, the detail->line FK, and all other existing FKs are untouched. **No posted_transaction_id FK**
(Phase 3/M-04). 33 new metadata FKs move expected core totals from 218 metadata + 43 migration-only =
261 to 251 + 43 = 294.

Preflight: before any DDL on an existing DB, reports (a) orphan counts for every new FK column,
(b) physical zero-qty lines, (c) statuses outside the new family sets, (d) negative snapshot_qty on
``counts.inventory_count_line`` (the table that receives the ``snapshot_qty >= 0`` check),
(e) duplicate costing document numbers, and (f) invalid values in the new target columns if present.
Any finding raises a clear error and **no DDL is executed**; no rows are deleted.

Downgrade restores the 0034 shape: drops the 33 FKs, the new checks/columns/indexes, restores the
tautology check, drops the three costing document indexes, converts the allocation PK back to UNIQUE
``pk_alloc``, recreates the old duplicate ``uq_alloc_serial`` index, and re-adds the unconditional
``uq_commitment_source`` constraint. A preflight refuses the downgrade before any DDL when terminal
commitments now share a source line (the new rule permits that); no rows are deleted.

Revision ID: 0035_fields_fks_identity
Revises: 0034_posted_link_headers
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0035_fields_fks_identity"
down_revision = "0034_posted_link_headers"
branch_labels = None
depends_on = None

VALUE_ONLY_MOVEMENT_TYPES: tuple[str, ...] = (
    "COST_ONLY",
    "VARIANCE",
    "REVALUATION",
    "STANDARD_REVALUATION",
    "COGS_ADJUST",
    "LANDED_COST",
    "LANDED_COST_EST",
    "DROP_SHIP",
)

#: ``(relation, constraint name, CHECK expression)`` added by this revision (exact metadata names).
NEW_CHECKS: tuple[tuple[str, str, str], ...] = (
    (
        "inventory_ledger.inventory_transaction_line",
        "ck_inventory_transaction_line_ck_line_nonzero_qty",
        "qty_base <> 0 OR movement_type IN ("
        + ",".join(f"'{value}'" for value in VALUE_ONLY_MOVEMENT_TYPES)
        + ")",
    ),
    (
        "inventory_ledger.inventory_transfer",
        "ck_inventory_transfer_ck_transfer_status",
        "status IN ('DRAFT','PENDING_APPROVAL','APPROVED','POSTED','REVERSED','VOID')",
    ),
    (
        "inventory_ledger.transfer_order",
        "ck_transfer_order_ck_to_status",
        "status IN ('DRAFT','PENDING_APPROVAL','APPROVED','FULFILLED','CLOSED','CANCELLED')",
    ),
    (
        "inventory_ledger.transfer_order",
        "ck_transfer_order_ck_to_fulfilment_status",
        "fulfilment_status IN ('PENDING','PARTIALLY_FULFILLED','FULFILLED')",
    ),
    (
        "inventory_ledger.transfer_order",
        "ck_transfer_order_ck_to_receipt_status",
        "receipt_status IN ('PENDING','PARTIALLY_RECEIVED','RECEIVED','CLOSED')",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "ck_inventory_in_transit_ck_in_transit_status",
        "status IN ('IN_TRANSIT','PARTIALLY_RECEIVED','RECEIVED')",
    ),
    (
        "inventory_ledger.inventory_adjustment",
        "ck_inventory_adjustment_ck_adj_status",
        "status IN ('DRAFT','PENDING_APPROVAL','APPROVED','POSTED','REVERSED','VOID')",
    ),
    (
        "inventory_ledger.inventory_worksheet",
        "ck_inventory_worksheet_ck_ws_status",
        "status IN ('DRAFT','PENDING_APPROVAL','APPROVED','POSTED','REVERSED','VOID')",
    ),
    (
        "inventory_ledger.inventory_distribution",
        "ck_inventory_distribution_ck_dist_status",
        "status IN ('DRAFT','APPROVED','POSTED','REVERSED')",
    ),
    (
        "inventory_ledger.inventory_worksheet_line",
        "ck_inventory_worksheet_line_ck_ws_line_ownership",
        "ownership IN ('OWNED','CONSIGNED')",
    ),
    (
        "counts.inventory_count_snapshot",
        "ck_inventory_count_snapshot_ck_snapshot_qty_class",
        "qty_class = 'ON_HAND'",
    ),
)

#: ``(child relation, constraint name, local column, target relation)`` — C-14 + systematic additions.
NEW_FKS: tuple[tuple[str, str, str, str], ...] = (
    ("inventory_ledger.inventory_balance", "fk_inventory_balance_item_id", "item_id", "item_master.item"),
    ("inventory_ledger.inventory_balance", "fk_inventory_balance_location_id", "location_id", "traceability.location"),
    (
        "inventory_ledger.inventory_balance",
        "fk_inventory_balance_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    (
        "inventory_ledger.inventory_balance_bin",
        "fk_inventory_balance_bin_item_id",
        "item_id",
        "item_master.item",
    ),
    (
        "inventory_ledger.inventory_balance_bin",
        "fk_inventory_balance_bin_location_id",
        "location_id",
        "traceability.location",
    ),
    ("inventory_ledger.inventory_balance_bin", "fk_inventory_balance_bin_bin_id", "bin_id", "traceability.bin"),
    (
        "inventory_ledger.inventory_balance_bin",
        "fk_inventory_balance_bin_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    (
        "inventory_ledger.inventory_balance_lot",
        "fk_inventory_balance_lot_item_id",
        "item_id",
        "item_master.item",
    ),
    (
        "inventory_ledger.inventory_balance_lot",
        "fk_inventory_balance_lot_location_id",
        "location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_balance_lot",
        "fk_inventory_balance_lot_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    (
        "inventory_ledger.inventory_commitment",
        "fk_inventory_commitment_item_id",
        "item_id",
        "item_master.item",
    ),
    (
        "inventory_ledger.inventory_commitment",
        "fk_inventory_commitment_location_id",
        "location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_commitment",
        "fk_inventory_commitment_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    (
        "inventory_ledger.inventory_commitment_allocation",
        "fk_inventory_commitment_allocation_bin_id",
        "bin_id",
        "traceability.bin",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "fk_inventory_in_transit_transfer_order_line_id",
        "transfer_order_line_id",
        "inventory_ledger.transfer_order_line",
    ),
    ("inventory_ledger.inventory_in_transit", "fk_inventory_in_transit_item_id", "item_id", "item_master.item"),
    (
        "inventory_ledger.inventory_in_transit",
        "fk_inventory_in_transit_from_location_id",
        "from_location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "fk_inventory_in_transit_to_location_id",
        "to_location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_transaction_detail",
        "fk_inventory_transaction_detail_inventory_transaction_id",
        "inventory_transaction_id",
        "inventory_ledger.inventory_transaction",
    ),
    (
        "inventory_ledger.inventory_transaction_detail",
        "fk_inventory_transaction_detail_bin_id",
        "bin_id",
        "traceability.bin",
    ),
    (
        "inventory_ledger.inventory_transaction_detail",
        "fk_inventory_transaction_detail_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    ("counts.inventory_count_line", "fk_lot_lot_id", "lot_id", "traceability.lot"),
    ("counts.inventory_count_line", "fk_serial_number_serial_id", "serial_id", "traceability.serial_number"),
    ("counts.inventory_count_snapshot", "fk_bin_bin_id", "bin_id", "traceability.bin"),
    ("counts.inventory_count_snapshot", "fk_lot_lot_id", "lot_id", "traceability.lot"),
    ("counts.inventory_count_snapshot", "fk_serial_number_serial_id", "serial_id", "traceability.serial_number"),
    ("counts.inventory_count_snapshot", "fk_uom_uom_id", "uom_id", "item_master.uom"),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_item_id",
        "item_id",
        "item_master.item",
    ),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_location_id",
        "location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_bin_id",
        "bin_id",
        "traceability.bin",
    ),
    ("inventory_ledger.inventory_worksheet_line", "fk_inventory_worksheet_line_uom_id", "uom_id", "item_master.uom"),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_reason_code_id",
        "reason_code_id",
        "inventory_ledger.inventory_reason_code",
    ),
)

STATUS_CHECKS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "inventory_ledger.inventory_transfer",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
    ),
    (
        "inventory_ledger.transfer_order",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "FULFILLED", "CLOSED", "CANCELLED"),
    ),
    (
        "inventory_ledger.transfer_order",
        "fulfilment_status",
        ("PENDING", "PARTIALLY_FULFILLED", "FULFILLED"),
    ),
    (
        "inventory_ledger.transfer_order",
        "receipt_status",
        ("PENDING", "PARTIALLY_RECEIVED", "RECEIVED", "CLOSED"),
    ),
    ("inventory_ledger.inventory_in_transit", "status", ("IN_TRANSIT", "PARTIALLY_RECEIVED", "RECEIVED")),
    (
        "inventory_ledger.inventory_adjustment",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
    ),
    (
        "inventory_ledger.inventory_worksheet",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
    ),
    ("inventory_ledger.inventory_distribution", "status", ("DRAFT", "APPROVED", "POSTED", "REVERSED")),
)

COSTING_DOCUMENT_INDEXES: tuple[tuple[str, str], ...] = (
    ("costing.cogs_adjustment", "uq_cogs_adjustment_document_number"),
    ("costing.landed_cost", "uq_landed_cost_document_number"),
    ("costing.cost_revaluation", "uq_cost_revaluation_document_number"),
)

#: Snapshot old check name (tautology -> real check) and new snapshot replacement.
COUNTS_LINE_CHECK = "ck_inventory_count_line_ck_inventory_count_line_snapshot"
COUNTS_LINE_SQL = "counts.inventory_count_line"


def _constraint_exists_sql(relation: str, name: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM pg_constraint WHERE conname = "
        f"'{name}' AND conrelid = '{relation}'::regclass)"
    )


def _column_exists(relation: str, column: str) -> bool:
    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = :schema "
                "AND table_name = :table AND column_name = :column"
            ),
            {"schema": relation.split(".")[0], "table": relation.split(".")[1], "column": column},
        )
        .first()
    )


def _add_check(relation: str, name: str, expression: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT {_constraint_exists_sql(relation, name)} THEN
                ALTER TABLE {relation} ADD CONSTRAINT {name} CHECK ({expression});
            END IF;
        END $$;
        """
    )


def _add_fk(child: str, name: str, column: str, target: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT {_constraint_exists_sql(child, name)} THEN
                ALTER TABLE {child} ADD CONSTRAINT {name}
                    FOREIGN KEY (tenant_id, {column}) REFERENCES {target} (tenant_id, id);
            END IF;
        END $$;
        """
    )


def _preflight_upgrade() -> None:
    """Read-only checks before any DDL; any finding aborts with a clear message (no rows changed)."""
    bind = op.get_bind()
    problems: list[str] = []

    for child, name, column, target in NEW_FKS:
        if not _column_exists(child, column):
            # A 0034 downgrade dropped the new column; 0035 adds it before the FK.
            continue
        count = bind.execute(
            sa.text(
                f"SELECT count(*) FROM {child} c WHERE c.{column} IS NOT NULL AND NOT EXISTS ("
                f"SELECT 1 FROM {target} t WHERE t.tenant_id = c.tenant_id AND t.id = c.{column})"
            )
        ).scalar_one()
        if count:
            problems.append(f"  - orphan {child}.{column} -> {target}: {count} row(s) ({name})")

    zero_physical = bind.execute(
        sa.text(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction_line "
            "WHERE qty_base = 0 AND movement_type NOT IN ("
            + ",".join(f"'{value}'" for value in VALUE_ONLY_MOVEMENT_TYPES)
            + ")"
        )
    ).scalar_one()
    if zero_physical:
        problems.append(f"  - inventory_ledger.inventory_transaction_line: {zero_physical} zero-qty physical line(s)")

    for relation, column, allowed in STATUS_CHECKS:
        values = ",".join(f"'{value}'" for value in allowed)
        count = bind.execute(
            sa.text(f"SELECT count(*) FROM {relation} WHERE {column} IS NULL OR {column} NOT IN ({values})")
        ).scalar_one()
        if count:
            problems.append(f"  - {relation}.{column}: {count} row(s) outside {list(allowed)}")

    # The new ``snapshot_qty >= 0`` check is on counts.inventory_count_line (replacing the old
    # tautology). counts.inventory_count_snapshot has no such check, so its rows are not blocked here.
    negative = bind.execute(
        sa.text("SELECT count(*) FROM counts.inventory_count_line WHERE snapshot_qty < 0")
    ).scalar_one()
    if negative:
        problems.append(f"  - counts.inventory_count_line: {negative} negative snapshot_qty row(s)")

    if _column_exists("counts.inventory_count_snapshot", "qty_class"):
        bad_qty_class = bind.execute(
            sa.text(
                "SELECT count(*) FROM counts.inventory_count_snapshot "
                "WHERE qty_class IS NOT NULL AND qty_class <> 'ON_HAND'"
            )
        ).scalar_one()
        if bad_qty_class:
            problems.append(f"  - counts.inventory_count_snapshot.qty_class: {bad_qty_class} non-ON_HAND row(s)")

    if _column_exists("inventory_ledger.inventory_worksheet_line", "ownership"):
        bad_ownership = bind.execute(
            sa.text(
                "SELECT count(*) FROM inventory_ledger.inventory_worksheet_line "
                "WHERE ownership IS NULL OR ownership NOT IN ('OWNED','CONSIGNED')"
            )
        ).scalar_one()
        if bad_ownership:
            problems.append(
                f"  - inventory_ledger.inventory_worksheet_line.ownership: {bad_ownership} invalid row(s)"
            )

    for relation, _index in COSTING_DOCUMENT_INDEXES:
        rows = bind.execute(
            sa.text(
                f"SELECT count(*) FROM (SELECT 1 FROM {relation} WHERE document_number IS NOT NULL "
                "GROUP BY tenant_id, document_number HAVING count(*) > 1) AS duplicates"
            )
        ).scalar_one()
        if rows:
            problems.append(f"  - {relation}: {rows} duplicate (tenant_id, document_number) group(s)")

    if problems:
        raise RuntimeError(
            "Phase 2 structural preflight failed (0035 fields/FKs/identity): the following data would "
            "violate the new constraints, so no DDL was executed and no rows were deleted.\n"
            + "\n".join(problems)
            + "\nReconcile the flagged rows (or rebuild the disposable database fresh), then re-run "
            "`alembic upgrade head`."
        )


def _preflight_downgrade() -> None:
    """Refuse downgrade before DDL when restoring the unconditional commitment-source constraint fails."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT tenant_id::text, source_type, source_line_ref, count(*) AS n "
            "FROM inventory_ledger.inventory_commitment "
            "GROUP BY tenant_id, source_type, source_line_ref HAVING count(*) > 1 "
            "ORDER BY n DESC LIMIT 5"
        )
    ).all()
    if rows:
        examples = "; ".join(
            f"tenant {row[0]} {row[1]}/{row[2]} has {row[3]} commitments" for row in rows
        )
        raise RuntimeError(
            "Phase 2 structural downgrade preflight failed (0035): restoring the old unconditional "
            "uq_commitment_source constraint requires one commitment per (tenant, source_type, "
            "source_line_ref), but terminal commitments now share a source line. No DDL was executed "
            "and no rows were deleted.\n  - " + examples
            + "\nReconcile the extra terminal commitments before downgrading, or stay at head."
        )


def upgrade() -> None:
    _preflight_upgrade()

    # ---- new target fields ------------------------------------------------------------------
    op.execute("ALTER TABLE counts.inventory_count_snapshot ADD COLUMN IF NOT EXISTS uom_id UUID")
    # Add qty_class without a default so existing 0034 snapshots keep NULL (no old-row update), then
    # attach the default so only rows inserted from now on get ON_HAND.
    op.execute("ALTER TABLE counts.inventory_count_snapshot ADD COLUMN IF NOT EXISTS qty_class TEXT")
    op.execute("ALTER TABLE counts.inventory_count_snapshot ALTER COLUMN qty_class SET DEFAULT 'ON_HAND'")
    op.execute("ALTER TABLE inventory_ledger.inventory_worksheet_line ADD COLUMN IF NOT EXISTS uom_id UUID")
    op.execute(
        "ALTER TABLE inventory_ledger.inventory_worksheet_line ADD COLUMN IF NOT EXISTS ownership TEXT "
        "NOT NULL DEFAULT 'OWNED'"
    )

    # ---- checks -----------------------------------------------------------------------------
    # Replace the counts tautology with a real non-negative check.
    op.execute(f"ALTER TABLE {COUNTS_LINE_SQL} DROP CONSTRAINT IF EXISTS {COUNTS_LINE_CHECK}")
    _add_check(COUNTS_LINE_SQL, COUNTS_LINE_CHECK, "snapshot_qty >= 0")
    for relation, name, expression in NEW_CHECKS:
        _add_check(relation, name, expression)

    # ---- C-14 / systematic FKs --------------------------------------------------------------
    for child, name, column, target in NEW_FKS:
        _add_fk(child, name, column, target)

    # ---- identity: commitment active-source + allocation PK + duplicate serial index --------
    op.execute("ALTER TABLE inventory_ledger.inventory_commitment DROP CONSTRAINT IF EXISTS uq_commitment_source")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_commitment_active_source "
        "ON inventory_ledger.inventory_commitment (tenant_id, source_type, source_line_ref) "
        "WHERE status = 'ACTIVE'"
    )
    op.execute("DROP INDEX IF EXISTS inventory_ledger.uq_alloc_serial")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_alloc_active_serial "
        "ON inventory_ledger.inventory_commitment_allocation (tenant_id, serial_id) "
        "WHERE serial_id IS NOT NULL AND released_at IS NULL"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'pk_alloc'
                AND conrelid = 'inventory_ledger.inventory_commitment_allocation'::regclass
                AND contype = 'u'
            ) THEN
                ALTER TABLE inventory_ledger.inventory_commitment_allocation DROP CONSTRAINT pk_alloc;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'inventory_ledger.inventory_commitment_allocation'::regclass
                AND contype = 'p'
            ) THEN
                ALTER TABLE inventory_ledger.inventory_commitment_allocation
                    ADD CONSTRAINT pk_alloc PRIMARY KEY (tenant_id, commitment_id, allocation_seq);
            END IF;
        END $$;
        """
    )

    # ---- costing document-number uniqueness ------------------------------------------------
    for relation, index in COSTING_DOCUMENT_INDEXES:
        op.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {relation} (tenant_id, document_number) "
            "WHERE document_number IS NOT NULL"
        )


def downgrade() -> None:
    _preflight_downgrade()

    # ---- costing document-number indexes ----------------------------------------------------
    for relation, index in COSTING_DOCUMENT_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {relation.split('.')[0]}.{index}")

    # ---- restore old commitment-source uniqueness (unconditional) ---------------------------
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT {_constraint_exists_sql("inventory_ledger.inventory_commitment", "uq_commitment_source")} THEN
                ALTER TABLE inventory_ledger.inventory_commitment
                    ADD CONSTRAINT uq_commitment_source UNIQUE (tenant_id, source_type, source_line_ref);
            END IF;
        END $$;
        """
    )

    # ---- allocation: PK -> UNIQUE, restore duplicate serial index ---------------------------
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'pk_alloc'
                AND conrelid = 'inventory_ledger.inventory_commitment_allocation'::regclass
                AND contype = 'p'
            ) THEN
                ALTER TABLE inventory_ledger.inventory_commitment_allocation DROP CONSTRAINT pk_alloc;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'pk_alloc'
                AND conrelid = 'inventory_ledger.inventory_commitment_allocation'::regclass
                AND contype = 'u'
            ) THEN
                ALTER TABLE inventory_ledger.inventory_commitment_allocation
                    ADD CONSTRAINT pk_alloc UNIQUE (tenant_id, commitment_id, allocation_seq);
            END IF;
        END $$;
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_alloc_serial "
        "ON inventory_ledger.inventory_commitment_allocation (tenant_id, serial_id) "
        "WHERE serial_id IS NOT NULL AND released_at IS NULL"
    )

    # ---- drop new FKs and checks ------------------------------------------------------------
    for child, name, _column, _target in NEW_FKS:
        op.execute(f"ALTER TABLE {child} DROP CONSTRAINT IF EXISTS {name}")
    for relation, name, _expression in NEW_CHECKS:
        op.execute(f"ALTER TABLE {relation} DROP CONSTRAINT IF EXISTS {name}")

    # ---- restore the counts tautology, then drop the new columns ----------------------------
    op.execute(f"ALTER TABLE {COUNTS_LINE_SQL} DROP CONSTRAINT IF EXISTS {COUNTS_LINE_CHECK}")
    op.execute(
        f"ALTER TABLE {COUNTS_LINE_SQL} ADD CONSTRAINT {COUNTS_LINE_CHECK} CHECK (snapshot_qty = snapshot_qty)"
    )
    op.execute("ALTER TABLE inventory_ledger.inventory_worksheet_line DROP COLUMN IF EXISTS uom_id")
    op.execute("ALTER TABLE inventory_ledger.inventory_worksheet_line DROP COLUMN IF EXISTS ownership")
    op.execute(
        "ALTER TABLE counts.inventory_count_snapshot ALTER COLUMN qty_class DROP DEFAULT"
    )
    op.execute("ALTER TABLE counts.inventory_count_snapshot DROP COLUMN IF EXISTS qty_class")
    op.execute("ALTER TABLE counts.inventory_count_snapshot DROP COLUMN IF EXISTS uom_id")
