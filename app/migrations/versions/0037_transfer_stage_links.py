"""0037_transfer_stage_links — Phase 3 transfers: M-14 stage links, D-02 ownership, D-04 whole-line, G-14/M-16 guards.

Additive, guarded and idempotent (Phase 2 pattern): a read-only preflight runs before any DDL and
aborts with a clear message when existing rows would violate the new rules; no rows are deleted.

What this revision changes
--------------------------
* **M-14 / D-09 stage links**: new table ``inventory_ledger.transfer_order_stage_link`` with one row
  per (transfer-order line, role): role ``FULFILL`` for the T-10 fulfilment stage and ``RECEIPT`` for
  each T-11 receipt stage. Columns: ``transfer_order_id``, ``transfer_order_line_id``,
  ``line_number``, ``role``, ``inventory_transaction_id``, ``qty``, compatibility provenance
  ``source_doc_type``/``source_doc_id``/``source_line_ref`` + audit columns. A T-10/T-11 transaction
  may cover several lines (header-level partial across lines) so the same transaction id may appear
  on several links; ``uq_to_stage_line_role`` keeps one link per line and role.
  ``transfer_order.posted_transaction_id`` stays untouched (nullable, no writer) and is **not** the
  multi-receipt authority.
* **D-02 in-transit ownership**: ``inventory_in_transit`` gains ``in_transit_ownership`` (EXW/DAP) and
  ``holder_location_id`` (source location for DAP, destination for EXW) — the location that carries the
  ``qty_class='IN_TRANSIT'`` ledger balance. Existing rows are back-filled from their transfer order
  (derived projection only; not an append-only fact table) and both columns become NOT NULL with a
  CHECK tying holder to incoterm. ``transfer_order.in_transit_ownership`` is canonicalised to
  EXW/DAP (legacy SOURCE -> DAP, DESTINATION -> EXW; default `SOURCE` -> `DAP`) and CHECKed.
* **D-04 whole-line processing**: ``transfer_order_line`` CHECKs require
  ``qty_fulfilled IN (0, qty_requested)`` and ``qty_received IN (0, qty_requested)`` (no partial-line
  states), ``qty_in_transit = qty_fulfilled - qty_received`` and
  ``0 <= qty_closed <= qty_requested - qty_fulfilled``. Header-level PARTIALLY_FULFILLED /
  PARTIALLY_RECEIVED across *different* lines remains allowed.
* **M-16 / G-14 in-transit state**: ``inventory_in_transit`` CHECK ties ``status='RECEIVED'`` to
  ``qty_in_transit = 0`` (and non-terminal statuses to qty > 0); the writer sets RECEIVED on receipt
  completion. No new column: the legacy status tuple already allowed RECEIVED.
* **D-08 item_master method vocabulary** (lead request, p3-costing metadata): drop any
  ``item_master.item_inventory`` CHECK mentioning ``costing_method`` and re-add the canonical
  ``ck_item_inventory_item_inventory_costing_method`` allowing the 7 methods incl. ``LOT``. Widening
  only — no data change; a downgrade preflight refuses while rows use ``LOT``.
* No ``inventory_balance``/commitment column changes are needed: the allocation writer, derived
  ``qty_committed`` and backordered computation are writer changes on the existing columns.

Downgrade restores the 0036 shape (drops the stage-link table and its provenance, the new checks,
the two in-transit columns and the holder FK, maps EXW/DAP back to DESTINATION/SOURCE and restores
the 6-value costing_method check). Downgrade drops stage links (no other copy exists) — record it.

Revision ID: 0037_transfer_stage_links
Revises: 0036_default_partitions
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0037_transfer_stage_links"
down_revision = "0036_default_partitions"
branch_labels = None
depends_on = None

STAGE_TABLE = "inventory_ledger.transfer_order_stage_link"
ITEM_INVENTORY = "item_master.item_inventory"
COSTING_METHOD_CHECK = "ck_item_inventory_item_inventory_costing_method"
COSTING_METHODS_7: tuple[str, ...] = ("AVERAGE", "FIFO", "LIFO", "STANDARD", "GROUP_AVERAGE", "SPECIFIC", "LOT")
COSTING_METHODS_6: tuple[str, ...] = ("AVERAGE", "FIFO", "LIFO", "STANDARD", "GROUP_AVERAGE", "SPECIFIC")

CREATE_STAGE_LINK = f"""
CREATE TABLE IF NOT EXISTS {STAGE_TABLE} (
    id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    transfer_order_id UUID NOT NULL,
    transfer_order_line_id UUID NOT NULL,
    line_number INTEGER NOT NULL,
    role TEXT NOT NULL,
    inventory_transaction_id UUID NOT NULL,
    qty NUMERIC(38, 12) NOT NULL,
    source_doc_type TEXT NOT NULL DEFAULT 'TRANSFER_ORDER',
    source_doc_id UUID NOT NULL,
    source_line_ref TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by UUID,
    updated_by UUID,
    version INTEGER NOT NULL DEFAULT 1,
    CONSTRAINT pk_transfer_order_stage_link PRIMARY KEY (id),
    CONSTRAINT uq_transfer_order_stage_link_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT fk_transfer_order_stage_link_tenant FOREIGN KEY (tenant_id) REFERENCES platform.tenant (id),
    CONSTRAINT fk_to_stage_order FOREIGN KEY (tenant_id, transfer_order_id)
        REFERENCES inventory_ledger.transfer_order (tenant_id, id),
    CONSTRAINT fk_to_stage_line FOREIGN KEY (tenant_id, transfer_order_line_id)
        REFERENCES inventory_ledger.transfer_order_line (tenant_id, id),
    CONSTRAINT fk_transfer_order_stage_link_inventory_transaction_id FOREIGN KEY (tenant_id, inventory_transaction_id)
        REFERENCES inventory_ledger.inventory_transaction (tenant_id, id),
    CONSTRAINT uq_to_stage_line_role UNIQUE (tenant_id, transfer_order_line_id, role),
    CONSTRAINT ck_transfer_order_stage_link_ck_to_stage_role CHECK (role IN ('FULFILL','RECEIPT')),
    CONSTRAINT ck_transfer_order_stage_link_ck_to_stage_qty CHECK (qty > 0)
)
"""

STAGE_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_to_stage_order ON inventory_ledger.transfer_order_stage_link (tenant_id, transfer_order_id)",
    "CREATE INDEX IF NOT EXISTS ix_to_stage_txn ON inventory_ledger.transfer_order_stage_link (tenant_id, inventory_transaction_id)",
)

#: ``(relation, installed constraint name, CHECK expression)`` added by this revision.
#: Names follow the metadata naming convention (``ck_<table>_<name>``).
NEW_CHECKS: tuple[tuple[str, str, str], ...] = (
    (
        "inventory_ledger.transfer_order",
        "ck_transfer_order_ck_to_in_transit_ownership",
        "in_transit_ownership IN ('EXW','DAP')",
    ),
    (
        "inventory_ledger.transfer_order_line",
        "ck_transfer_order_line_ck_to_fulfilled_whole",
        "qty_fulfilled = 0 OR qty_fulfilled = qty_requested",
    ),
    (
        "inventory_ledger.transfer_order_line",
        "ck_transfer_order_line_ck_to_received_whole",
        "qty_received = 0 OR qty_received = qty_requested",
    ),
    (
        "inventory_ledger.transfer_order_line",
        "ck_transfer_order_line_ck_to_in_transit",
        "qty_in_transit = qty_fulfilled - qty_received",
    ),
    (
        "inventory_ledger.transfer_order_line",
        "ck_transfer_order_line_ck_to_qty_closed",
        "qty_closed >= 0 AND qty_closed <= qty_requested - qty_fulfilled",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "ck_inventory_in_transit_ck_in_transit_ownership",
        "in_transit_ownership IN ('EXW','DAP')",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "ck_inventory_in_transit_ck_in_transit_holder",
        "(in_transit_ownership = 'DAP' AND holder_location_id = from_location_id) "
        "OR (in_transit_ownership = 'EXW' AND holder_location_id = to_location_id)",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "ck_inventory_in_transit_ck_in_transit_state",
        "(status = 'RECEIVED' AND qty_in_transit = 0) "
        "OR (status IN ('IN_TRANSIT','PARTIALLY_RECEIVED') AND qty_in_transit > 0)",
    ),
)

HOLDER_FK = ("inventory_ledger.inventory_in_transit", "fk_inventory_in_transit_holder_location_id", "holder_location_id", "traceability.location")


def _constraint_exists_sql(relation: str, name: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM pg_constraint WHERE conname = "
        f"'{name}' AND conrelid = '{relation}'::regclass)"
    )


def _table_exists(relation: str) -> bool:
    schema, table = relation.split(".")[:2]
    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = :schema AND table_name = :table"
            ),
            {"schema": schema, "table": table},
        )
        .first()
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


def _replace_costing_method_check(methods: tuple[str, ...]) -> None:
    """Drop any costing_method CHECK on item_inventory and install the canonical one."""
    values = ",".join(f"'{value}'" for value in methods)
    op.execute(
        f"""
        DO $$
        DECLARE r record;
        BEGIN
            FOR r IN
                SELECT conname FROM pg_constraint
                 WHERE conrelid = '{ITEM_INVENTORY}'::regclass
                   AND contype = 'c'
                   AND pg_get_constraintdef(oid) LIKE '%costing_method%'
            LOOP
                EXECUTE format('ALTER TABLE {ITEM_INVENTORY} DROP CONSTRAINT %I', r.conname);
            END LOOP;
            IF NOT {_constraint_exists_sql(ITEM_INVENTORY, COSTING_METHOD_CHECK)} THEN
                ALTER TABLE {ITEM_INVENTORY} ADD CONSTRAINT {COSTING_METHOD_CHECK}
                    CHECK (costing_method IN ({values}));
            END IF;
        END $$;
        """
    )


def _preflight_upgrade() -> None:
    """Read-only checks before any DDL; any finding aborts with a clear message (no rows changed)."""
    bind = op.get_bind()
    problems: list[str] = []

    bad_ownership = bind.execute(
        sa.text(
            "SELECT count(*) FROM inventory_ledger.transfer_order "
            "WHERE in_transit_ownership IS NULL "
            "OR in_transit_ownership NOT IN ('SOURCE','DESTINATION','EXW','DAP')"
        )
    ).scalar_one()
    if bad_ownership:
        problems.append(
            f"  - inventory_ledger.transfer_order.in_transit_ownership: {bad_ownership} row(s) "
            "outside ('SOURCE','DESTINATION','EXW','DAP')"
        )

    bad_lines = bind.execute(
        sa.text(
            "SELECT count(*) FROM inventory_ledger.transfer_order_line "
            "WHERE qty_fulfilled < 0 OR qty_received < 0 OR qty_in_transit < 0 "
            "OR NOT (qty_fulfilled = 0 OR qty_fulfilled = qty_requested) "
            "OR NOT (qty_received = 0 OR qty_received = qty_requested) "
            "OR qty_in_transit <> qty_fulfilled - qty_received "
            "OR qty_closed < 0 OR qty_closed > qty_requested - qty_fulfilled"
        )
    ).scalar_one()
    if bad_lines:
        problems.append(
            f"  - inventory_ledger.transfer_order_line: {bad_lines} row(s) violate the D-04 whole-line "
            "rules (qty_fulfilled/qty_received must be 0 or qty_requested; qty_in_transit = "
            "qty_fulfilled - qty_received; qty_closed <= qty_requested - qty_fulfilled)"
        )

    bad_transit = bind.execute(
        sa.text(
            "SELECT count(*) FROM inventory_ledger.inventory_in_transit "
            "WHERE qty_in_transit < 0 "
            "OR ((status = 'RECEIVED') <> (qty_in_transit = 0))"
        )
    ).scalar_one()
    if bad_transit:
        problems.append(
            f"  - inventory_ledger.inventory_in_transit: {bad_transit} row(s) have qty 0 with a "
            "non-RECEIVED status (or RECEIVED with qty > 0); M-16 requires RECEIVED iff qty is 0"
        )

    if problems:
        raise RuntimeError(
            "Phase 3 transfer preflight failed (0037 transfer stage links): the following data would "
            "violate the new constraints, so no DDL was executed and no rows were deleted.\n"
            + "\n".join(problems)
            + "\nReconcile the flagged rows (or rebuild the disposable database fresh), then re-run "
            "`alembic upgrade head`."
        )


def upgrade() -> None:
    _preflight_upgrade()

    # ---- M-14 stage links -------------------------------------------------------------------
    op.execute(CREATE_STAGE_LINK)
    for statement in STAGE_INDEXES:
        op.execute(statement)

    # ---- D-02 in-transit ownership/holder (derived projection; back-filled from the TO) ------
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit ADD COLUMN IF NOT EXISTS in_transit_ownership TEXT")
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit ADD COLUMN IF NOT EXISTS holder_location_id UUID")
    op.execute(
        """
        UPDATE inventory_ledger.inventory_in_transit AS it
           SET in_transit_ownership = CASE
                   WHEN o.in_transit_ownership IN ('EXW','DESTINATION') THEN 'EXW'
                   ELSE 'DAP'
               END,
               holder_location_id = CASE
                   WHEN o.in_transit_ownership IN ('EXW','DESTINATION') THEN it.to_location_id
                   ELSE it.from_location_id
               END
          FROM inventory_ledger.transfer_order_line AS l
          JOIN inventory_ledger.transfer_order AS o
            ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
         WHERE l.tenant_id = it.tenant_id
           AND l.id = it.transfer_order_line_id
           AND (it.in_transit_ownership IS NULL OR it.holder_location_id IS NULL)
        """
    )
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit ALTER COLUMN in_transit_ownership SET DEFAULT 'DAP'")
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit ALTER COLUMN in_transit_ownership SET NOT NULL")
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit ALTER COLUMN holder_location_id SET NOT NULL")
    _add_fk(*HOLDER_FK)

    # ---- canonical incoterm values on the header --------------------------------------------
    op.execute(
        "UPDATE inventory_ledger.transfer_order SET in_transit_ownership = CASE "
        "WHEN in_transit_ownership = 'SOURCE' THEN 'DAP' "
        "WHEN in_transit_ownership = 'DESTINATION' THEN 'EXW' "
        "ELSE in_transit_ownership END "
        "WHERE in_transit_ownership IN ('SOURCE','DESTINATION')"
    )
    op.execute("ALTER TABLE inventory_ledger.transfer_order ALTER COLUMN in_transit_ownership SET DEFAULT 'DAP'")

    # ---- D-04 / G-14 / M-16 checks -----------------------------------------------------------
    for relation, name, expression in NEW_CHECKS:
        _add_check(relation, name, expression)

    # ---- D-08: item_master costing_method vocabulary incl. LOT -------------------------------
    _replace_costing_method_check(COSTING_METHODS_7)


def _preflight_downgrade() -> None:
    """Refuse the downgrade while rows still use LOT (the 6-value check cannot be restored)."""
    bind = op.get_bind()
    lot_rows = bind.execute(
        sa.text(f"SELECT count(*) FROM {ITEM_INVENTORY} WHERE costing_method = 'LOT'")
    ).scalar_one()
    if lot_rows:
        raise RuntimeError(
            "Phase 3 transfer downgrade preflight failed (0037): restoring the 6-value "
            f"costing_method check requires no LOT rows, but {lot_rows} item_inventory row(s) use LOT. "
            "No DDL was executed and no rows were deleted. Reconcile/reassign those items or stay at head."
        )


def downgrade() -> None:
    _preflight_downgrade()

    # ---- D-08: restore the 6-value costing_method check --------------------------------------
    _replace_costing_method_check(COSTING_METHODS_6)

    # ---- D-04 / G-14 / M-16 checks -----------------------------------------------------------
    for relation, name, _expression in reversed(NEW_CHECKS):
        op.execute(f"ALTER TABLE {relation} DROP CONSTRAINT IF EXISTS {name}")

    # ---- D-02 in-transit ownership/holder -----------------------------------------------------
    op.execute(
        "UPDATE inventory_ledger.transfer_order SET in_transit_ownership = CASE "
        "WHEN in_transit_ownership = 'DAP' THEN 'SOURCE' "
        "WHEN in_transit_ownership = 'EXW' THEN 'DESTINATION' "
        "ELSE in_transit_ownership END"
    )
    op.execute("ALTER TABLE inventory_ledger.transfer_order ALTER COLUMN in_transit_ownership SET DEFAULT 'SOURCE'")
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit DROP CONSTRAINT IF EXISTS fk_inventory_in_transit_holder_location_id")
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit DROP COLUMN IF EXISTS holder_location_id")
    op.execute("ALTER TABLE inventory_ledger.inventory_in_transit DROP COLUMN IF EXISTS in_transit_ownership")

    # ---- M-14 stage links (downgrade discards provenance; no other copy exists) --------------
    op.execute("DROP TABLE IF EXISTS inventory_ledger.transfer_order_stage_link")
