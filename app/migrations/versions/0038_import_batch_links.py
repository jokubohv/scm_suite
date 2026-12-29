"""0038_import_batch_links — Phase 3B imports (R-01/R-08/M-21/D-10/C-12): batch/row identity + FK links.

Additive, guarded and idempotent (Phase 2 pattern): a read-only preflight runs before any DDL and
aborts with a clear message when existing rows would violate the new rules; no rows are deleted.

What this revision changes (no new table)
----------------------------------------
* ``inventory_adjustment`` gains ``import_batch_id`` / ``import_batch_row_id`` (nullable; composite
  tenant FKs to ``import_batch`` / ``import_batch_row``, added here because those tables are created
  after ``inventory_adjustment`` in 0008), CHECKs
  ``ck_inventory_adjustment_ck_adj_import_batch`` (row link implies batch link) and
  ``ck_inventory_adjustment_ck_adj_import_link`` (``adjustment_source='IMPORT'`` requires both links),
  a partial unique index ``uq_inventory_adjustment_import_row`` (one adjustment per import row —
  per-row idempotency persisted at the document layer) and ``ix_adj_import_batch``.
* ``inventory_transaction.import_batch_id`` (column existed since 0008, unused) gets a composite FK
  ``fk_inventory_transaction_import_batch_id`` to ``import_batch`` and the partial index
  ``ix_txn_import_batch``; the import writer sets it at INSERT time (the ledger transaction table is
  append-only, so it cannot be back-filled by UPDATE later).
* ``import_batch_row.inventory_transaction_id`` gets a composite FK
  ``fk_import_batch_row_inventory_transaction_id`` to ``inventory_transaction`` so a non-null row →
  transaction link must resolve to a real transaction (C-12: POSTED row ⇒ real txn). This FK is
  declared in metadata and compiled into 0008's fresh build; 0038 adds it for existing DBs.
* No data changes. Legacy rows are not auto-matched: preflight reports (a) orphan/invalid
  ``import_batch_row.inventory_transaction_id`` links, (b) orphan ``inventory_transaction.import_batch_id``,
  (c) ``adjustment_source='IMPORT'`` rows without both links, (d) duplicate import-row links. Rows with
  a NULL ``inventory_transaction_id`` (the old fake-POSTED state) are left for ``post_import`` to reset
  to FAILED and re-post for real (no fabricated link).
* Downgrade refuses (preflight, no DDL) while any import link exists — dropping the columns would lose
  the row↔adjustment↔batch identity — and otherwise drops the indexes, checks, FKs and columns.
* **RLS gap fix (baseline refresh, task-31):** 0037 created
  ``inventory_ledger.transfer_order_stage_link`` without row-level security. This revision enables RLS
  and installs the same ``tenant_isolation`` + ``system_tenant_read`` policies and ``platform_app``
  grants other ledger tables get from 0008 (guarded/idempotent; the ``platform_app`` grant block is a
  no-op when the role does not exist, exactly like 0008). Downgrade removes those policies/grants
  again (the 0037 shape) and the table/data are kept.

Revision ID: 0038_import_batch_links
Revises: 0037_transfer_stage_links
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0038_import_batch_links"
down_revision = "0037_transfer_stage_links"
branch_labels = None
depends_on = None

ADJUSTMENT = "inventory_ledger.inventory_adjustment"
TXN = "inventory_ledger.inventory_transaction"
ROW = "inventory_ledger.import_batch_row"
BATCH = "inventory_ledger.import_batch"
STAGE_LINK = "inventory_ledger.transfer_order_stage_link"
SYSTEM_TENANT_ID = "00000000-0000-0000-0000-000000000000"
APP_ROLE = "platform_app"

#: ``(child, FK name, local column, target)`` added by this revision.
NEW_FKS: tuple[tuple[str, str, str, str], ...] = (
    (
        ADJUSTMENT,
        "fk_inventory_adjustment_import_batch_id",
        "import_batch_id",
        "inventory_ledger.import_batch",
    ),
    (
        ADJUSTMENT,
        "fk_inventory_adjustment_import_batch_row_id",
        "import_batch_row_id",
        "inventory_ledger.import_batch_row",
    ),
    (
        TXN,
        "fk_inventory_transaction_import_batch_id",
        "import_batch_id",
        "inventory_ledger.import_batch",
    ),
    (
        ROW,
        "fk_import_batch_row_inventory_transaction_id",
        "inventory_transaction_id",
        "inventory_ledger.inventory_transaction",
    ),
)

#: ``(relation, installed constraint name, CHECK expression)`` added by this revision.
NEW_CHECKS: tuple[tuple[str, str, str], ...] = (
    (
        ADJUSTMENT,
        "ck_inventory_adjustment_ck_adj_import_batch",
        "import_batch_row_id IS NULL OR import_batch_id IS NOT NULL",
    ),
    (
        ADJUSTMENT,
        "ck_inventory_adjustment_ck_adj_import_link",
        "(adjustment_source = 'IMPORT' AND import_batch_id IS NOT NULL AND import_batch_row_id IS NOT NULL) "
        "OR (adjustment_source <> 'IMPORT' AND import_batch_id IS NULL AND import_batch_row_id IS NULL)",
    ),
)

UNIQUE_IMPORT_ROW_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_inventory_adjustment_import_row "
    "ON inventory_ledger.inventory_adjustment (tenant_id, import_batch_row_id) "
    "WHERE import_batch_row_id IS NOT NULL"
)
INDEX_STATEMENTS: tuple[str, ...] = (
    UNIQUE_IMPORT_ROW_INDEX,
    "CREATE INDEX IF NOT EXISTS ix_adj_import_batch "
    "ON inventory_ledger.inventory_adjustment (tenant_id, import_batch_id)",
    "CREATE INDEX IF NOT EXISTS ix_txn_import_batch "
    "ON inventory_ledger.inventory_transaction (tenant_id, import_batch_id) "
    "WHERE import_batch_id IS NOT NULL",
)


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


def _stage_link_rls_and_grants() -> None:
    """RLS + grants for the 0037 stage-link table, matching 0008's ledger convention."""
    setting = "current_setting('app.tenant_id', true)"
    op.execute(f"ALTER TABLE {STAGE_LINK} ENABLE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {STAGE_LINK}")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {STAGE_LINK} "
        f"USING (tenant_id = {setting}::uuid) WITH CHECK (tenant_id = {setting}::uuid)"
    )
    op.execute(f"DROP POLICY IF EXISTS system_tenant_read ON {STAGE_LINK}")
    op.execute(
        f"CREATE POLICY system_tenant_read ON {STAGE_LINK} FOR SELECT "
        f"USING (tenant_id = '{SYSTEM_TENANT_ID}'::uuid)"
    )
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                EXECUTE 'GRANT USAGE ON SCHEMA inventory_ledger TO {APP_ROLE}';
                EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON {STAGE_LINK} TO {APP_ROLE}';
            END IF;
        END $$;
        """
    )


def _drop_stage_link_rls_and_grants() -> None:
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {STAGE_LINK}")
    op.execute(f"DROP POLICY IF EXISTS system_tenant_read ON {STAGE_LINK}")
    op.execute(f"ALTER TABLE {STAGE_LINK} DISABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                EXECUTE 'REVOKE SELECT, INSERT, UPDATE, DELETE ON {STAGE_LINK} FROM {APP_ROLE}';
            END IF;
        END $$;
        """
    )


def _preflight_upgrade() -> None:
    """Read-only checks before any DDL; any finding aborts with a clear message (no rows changed)."""
    bind = op.get_bind()
    problems: list[str] = []

    # (a) import_batch_row -> inventory_transaction links: must resolve AND belong to the same batch.
    invalid_row_links = bind.execute(
        sa.text(
            "SELECT count(*) FROM inventory_ledger.import_batch_row r "
            "WHERE r.inventory_transaction_id IS NOT NULL AND NOT EXISTS ("
            "  SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "   WHERE t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id "
            "     AND t.import_batch_id = r.import_batch_id)"
        )
    ).scalar_one()
    if invalid_row_links:
        problems.append(
            f"  - inventory_ledger.import_batch_row.inventory_transaction_id: {invalid_row_links} row(s) "
            "point to a missing transaction or one that is not linked to the same import batch; reset "
            "them (status='FAILED', inventory_transaction_id=NULL) so post_import re-posts them for real"
        )

    # (b) inventory_transaction.import_batch_id -> import_batch.
    orphan_txn_batch = bind.execute(
        sa.text(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction t "
            "WHERE t.import_batch_id IS NOT NULL AND NOT EXISTS ("
            "  SELECT 1 FROM inventory_ledger.import_batch b "
            "   WHERE b.tenant_id = t.tenant_id AND b.id = t.import_batch_id)"
        )
    ).scalar_one()
    if orphan_txn_batch:
        problems.append(
            f"  - inventory_ledger.inventory_transaction.import_batch_id: {orphan_txn_batch} row(s) "
            "reference a missing import batch"
        )

    has_batch_col = _column_exists(ADJUSTMENT, "import_batch_id")
    has_row_col = _column_exists(ADJUSTMENT, "import_batch_row_id")

    # (c) adjustment_source='IMPORT' rows must carry both links once the CHECK is installed.
    if has_batch_col and has_row_col:
        bad_import_adjustments = bind.execute(
            sa.text(
                "SELECT count(*) FROM inventory_ledger.inventory_adjustment a "
                "WHERE a.adjustment_source = 'IMPORT' AND (a.import_batch_id IS NULL OR a.import_batch_row_id IS NULL)"
            )
        ).scalar_one()
    else:
        bad_import_adjustments = bind.execute(
            sa.text(
                "SELECT count(*) FROM inventory_ledger.inventory_adjustment a "
                "WHERE a.adjustment_source = 'IMPORT'"
            )
        ).scalar_one()
    if bad_import_adjustments:
        problems.append(
            f"  - inventory_ledger.inventory_adjustment: {bad_import_adjustments} IMPORT adjustment(s) "
            "without both import_batch_id/import_batch_row_id links (the new CHECK requires them; legacy "
            "import rows are re-posted through post_import, not auto-matched)"
        )

    if has_batch_col and has_row_col:
        # (d) existing link columns (idempotent re-run / partially installed DB): orphans + duplicates.
        orphan_adjustment_links = bind.execute(
            sa.text(
                "SELECT count(*) FROM inventory_ledger.inventory_adjustment a "
                "WHERE (a.import_batch_id IS NOT NULL AND NOT EXISTS ("
                "        SELECT 1 FROM inventory_ledger.import_batch b "
                "         WHERE b.tenant_id = a.tenant_id AND b.id = a.import_batch_id)) "
                "   OR (a.import_batch_row_id IS NOT NULL AND NOT EXISTS ("
                "        SELECT 1 FROM inventory_ledger.import_batch_row r "
                "         WHERE r.tenant_id = a.tenant_id AND r.id = a.import_batch_row_id "
                "           AND r.import_batch_id = a.import_batch_id))"
            )
        ).scalar_one()
        if orphan_adjustment_links:
            problems.append(
                f"  - inventory_ledger.inventory_adjustment: {orphan_adjustment_links} row(s) have "
                "import_batch_id/import_batch_row_id links that do not resolve (or point to a row of "
                "another batch)"
            )
        duplicate_row_links = bind.execute(
            sa.text(
                "SELECT count(*) FROM (SELECT import_batch_row_id FROM inventory_ledger.inventory_adjustment "
                "WHERE import_batch_row_id IS NOT NULL GROUP BY tenant_id, import_batch_row_id HAVING count(*) > 1) d"
            )
        ).scalar_one()
        if duplicate_row_links:
            problems.append(
                f"  - inventory_ledger.inventory_adjustment: {duplicate_row_links} duplicate "
                "import_batch_row_id group(s) (uq_inventory_adjustment_import_row requires one adjustment per row)"
            )

    if problems:
        raise RuntimeError(
            "Phase 3B import preflight failed (0038 import batch links): the following data would "
            "violate the new constraints, so no DDL was executed and no rows were deleted.\n"
            + "\n".join(problems)
            + "\nReconcile/reset the flagged rows (or rebuild the disposable database fresh), then re-run "
            "`alembic upgrade head`."
        )


def upgrade() -> None:
    _preflight_upgrade()

    # ---- M-21 import identity columns on the adjustment header --------------------------------
    op.execute(f"ALTER TABLE {ADJUSTMENT} ADD COLUMN IF NOT EXISTS import_batch_id UUID")
    op.execute(f"ALTER TABLE {ADJUSTMENT} ADD COLUMN IF NOT EXISTS import_batch_row_id UUID")

    # ---- checks (D-10: IMPORT adjustments are bound to a batch + row) -------------------------
    for relation, name, expression in NEW_CHECKS:
        _add_check(relation, name, expression)

    # ---- composite tenant FKs (C-12: links resolve to real batch/row/transaction) ------------
    for child, name, column, target in NEW_FKS:
        _add_fk(child, name, column, target)

    # ---- identity / lookup indexes -----------------------------------------------------------
    for statement in INDEX_STATEMENTS:
        op.execute(statement)

    # ---- RLS gap fix: the 0037 stage-link table gets tenant policies + app grants -----------
    _stage_link_rls_and_grants()


def _preflight_downgrade() -> None:
    """Refuse the downgrade while import links exist (dropping the columns would lose the identity)."""
    bind = op.get_bind()
    counts: list[str] = []
    has_cols = _column_exists(ADJUSTMENT, "import_batch_id") and _column_exists(ADJUSTMENT, "import_batch_row_id")
    if has_cols:
        imports = bind.execute(
            sa.text(
                "SELECT count(*) FROM inventory_ledger.inventory_adjustment "
                "WHERE adjustment_source = 'IMPORT' OR import_batch_id IS NOT NULL OR import_batch_row_id IS NOT NULL"
            )
        ).scalar_one()
        if imports:
            counts.append(f"{imports} import-linked adjustment(s)")
    linked_rows = bind.execute(
        sa.text(
            "SELECT count(*) FROM inventory_ledger.import_batch_row WHERE inventory_transaction_id IS NOT NULL"
        )
    ).scalar_one()
    if linked_rows:
        counts.append(f"{linked_rows} import row(s) linked to a transaction")
    linked_txns = bind.execute(
        sa.text("SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE import_batch_id IS NOT NULL")
    ).scalar_one()
    if linked_txns:
        counts.append(f"{linked_txns} transaction(s) linked to an import batch")
    if counts:
        raise RuntimeError(
            "Phase 3B import downgrade preflight failed (0038): dropping the import link columns/FKs would "
            "lose the row↔adjustment↔batch identity for: " + "; ".join(counts) + ". No DDL was executed and "
            "no rows were deleted. Reconcile/archive the import links or stay at head."
        )


def downgrade() -> None:
    _preflight_downgrade()

    # ---- restore the 0037 shape: stage-link table stays, its 0038 RLS policies/grants go ----
    _drop_stage_link_rls_and_grants()

    for statement_name in (
        "uq_inventory_adjustment_import_row",
        "ix_adj_import_batch",
        "ix_txn_import_batch",
    ):
        op.execute(f"DROP INDEX IF EXISTS inventory_ledger.{statement_name}")
    for relation, name, _expression in reversed(NEW_CHECKS):
        op.execute(f"ALTER TABLE {relation} DROP CONSTRAINT IF EXISTS {name}")
    for child, name, _column, _target in reversed(NEW_FKS):
        op.execute(f"ALTER TABLE {child} DROP CONSTRAINT IF EXISTS {name}")
    op.execute(f"ALTER TABLE {ADJUSTMENT} DROP COLUMN IF EXISTS import_batch_row_id")
    op.execute(f"ALTER TABLE {ADJUSTMENT} DROP COLUMN IF EXISTS import_batch_id")
