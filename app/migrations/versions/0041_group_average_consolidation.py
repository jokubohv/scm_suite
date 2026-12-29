"""0041 — Phase 4 / P4-1 (D-07): consolidate ``group_average_balance`` into canonical ``item_cost``.

Decision: ``inventory-data-model/phase4/PHASE4-PLAN.md`` P4-1 and ``phase3/DECISIONS.md`` D-07.
NetSuite reference: Group Average Costing
(https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4345703444.html) — one average
cost per item across all locations in a location costing group; **locations**, not items, are assigned
to a costing group; the cost is synced across group locations. NetSuite has no separate group-average
balance record. The repo's ``costing.group_average_balance`` was a materialised mirror of the
canonical ``(item, location_costing_group)`` ``item_cost`` row (``location_id IS NULL``); it is
removed here.

A. Removed from metadata / installed schema
-------------------------------------------
* ``costing.group_average_balance`` — table, primary key, unique constraints, both CHECK constraints,
  three FK constraints (tenant, item, location costing group), both explicit indexes and the
  ``trg_group_average_balance_touch`` trigger. ``DROP TABLE`` removes the table's own indexes,
  constraints, FKs, trigger and RLS policies atomically; no other relation references the table.
* Application writers/helpers removed with the same change: ``CostingRepository.sync_group_average_balance``
  (called by ``persist_value_result``) and ``CostingRepository.group_average_projection_drift``;
  the ``/costs/reconcile`` summary no longer returns ``group_average_drift_count``; the
  ``costing.group_average_balance`` currency-usage blocker entry is removed. The canonical group
  average is still refreshed by ``persist_value_result`` through the ``item_cost`` group row, and
  ``GET /api/v1/group-average-balances`` remains a derived read over those rows (same DTO).
* No data migration: the mirror is derived state; the fresh-rebuild path is authoritative
  (Phase 3 exit decision, SCM data disposable). Upgrading an existing 0040 database drops the mirror
  and its rows; the canonical ``item_cost``, ``cost_ledger_entry`` and ``location_costing_group*``
  rows are untouched.

B. Fresh rebuild path
---------------------
``0011_costing`` compiles ``costing.tables.REVISION_0011_TABLES``, which no longer contains
``group_average_balance`` (17 tables instead of 18). On a fresh ``upgrade head`` the table was never
created, so this revision's ``DROP TABLE IF EXISTS`` is a guarded no-op. Direct
``downgrade 0041`` -> ``0040`` restores the 0040 shape (empty; mirror values are not recoverable and
are not needed — they were derived).

Guarded / idempotent: ``DROP TABLE IF EXISTS`` on upgrade; downgrade uses ``CREATE TABLE IF NOT
EXISTS`` plus existence-guarded FK additions, ``CREATE INDEX IF NOT EXISTS``, ``DROP TRIGGER/POLICY
IF EXISTS`` before create, and a role-existence guard for grants. Downgrade restores the exact 0040
shape (columns, defaults, constraint names, index definitions, touch trigger, RLS policies and
``platform_app`` grants) so a downgrade/re-upgrade cycle returns to the same catalog.
"""

from __future__ import annotations

from alembic import op

revision = "0041_group_average_consolidation"
down_revision = "0040_phase3_closure"
branch_labels = None
depends_on = None

TABLE = "costing.group_average_balance"

#: 0040 shape restored on downgrade (exact column order/defaults and constraint names).
_CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    item_id uuid NOT NULL,
    location_costing_group_id uuid NOT NULL,
    qty_on_hand numeric(38,12) DEFAULT 0 NOT NULL,
    value_base numeric(38,12) DEFAULT 0 NOT NULL,
    avg_cost numeric(38,12) DEFAULT 0 NOT NULL,
    last_cost_ledger_seq bigint,
    status text DEFAULT 'CURRENT'::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    created_by uuid,
    updated_by uuid,
    version integer DEFAULT 1 NOT NULL,
    CONSTRAINT pk_group_average_balance PRIMARY KEY (id),
    CONSTRAINT uq_group_average_balance_tenant_id_id UNIQUE (tenant_id, id),
    CONSTRAINT uq_group_balance UNIQUE (tenant_id, item_id, location_costing_group_id),
    CONSTRAINT ck_group_average_balance_ck_group_balance_price CHECK (
        (qty_on_hand <> (0)::numeric) OR (value_base = (0)::numeric)
    ),
    CONSTRAINT ck_group_average_balance_ck_group_balance_status CHECK (
        status = ANY (ARRAY['CURRENT'::text, 'BALANCING'::text, 'UNDERWATER'::text])
    )
)
"""

#: (name, columns, referenced table, referenced columns) — exact 0040 FK names.
_FOREIGN_KEYS: tuple[tuple[str, str, str, str], ...] = (
    ("fk_group_average_balance_tenant", "tenant_id", "platform.tenant", "id"),
    (
        "fk_group_balance_group",
        "tenant_id, location_costing_group_id",
        "costing.location_costing_group",
        "tenant_id, id",
    ),
    ("fk_item_item_id", "tenant_id, item_id", "item_master.item", "tenant_id, id"),
)


def _drop_mirror_table() -> None:
    """Drop the mirror and everything owned by it (indexes, constraints, FKs, trigger, policies).

    Guarded and idempotent: fresh rebuilds never create the table because 0011 no longer compiles it.
    """
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")


def _restore_mirror_table() -> None:
    """Recreate the 0040 shape (empty) on downgrade; mirror values were derived and are not restored."""
    op.execute(_CREATE_TABLE_SQL)
    for name, columns, target, target_columns in _FOREIGN_KEYS:
        op.execute(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                     WHERE conname = '{name}' AND conrelid = '{TABLE}'::regclass
                ) THEN
                    ALTER TABLE {TABLE}
                        ADD CONSTRAINT {name} FOREIGN KEY ({columns})
                        REFERENCES {target} ({target_columns});
                END IF;
            END $$;
            """
        )
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_group_average_balance_group ON {TABLE} "
        "USING btree (tenant_id, location_costing_group_id)"
    )
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_group_balance_noncurrent ON {TABLE} "
        "USING btree (tenant_id, status) WHERE (status <> 'CURRENT'::text)"
    )
    op.execute(f"DROP TRIGGER IF EXISTS trg_group_average_balance_touch ON {TABLE}")
    op.execute(
        f"CREATE TRIGGER trg_group_average_balance_touch BEFORE UPDATE ON {TABLE} "
        "FOR EACH ROW EXECUTE FUNCTION costing.set_updated_at()"
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        "USING (tenant_id = (current_setting('app.tenant_id'::text, true))::uuid) "
        "WITH CHECK (tenant_id = (current_setting('app.tenant_id'::text, true))::uuid)"
    )
    op.execute(f"DROP POLICY IF EXISTS system_tenant_read ON {TABLE}")
    op.execute(
        f"CREATE POLICY system_tenant_read ON {TABLE} FOR SELECT "
        "USING (tenant_id = '00000000-0000-0000-0000-000000000000'::uuid)"
    )
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') THEN
                EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON {TABLE} TO platform_app';
            END IF;
        END $$;
        """
    )


def upgrade() -> None:
    _drop_mirror_table()


def downgrade() -> None:
    _restore_mirror_table()
