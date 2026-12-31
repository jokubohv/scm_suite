"""0047_vendor_credit_location — F6 explicit T-05 posting location on vendor credit lines.

Adds the nullable ``procurement.vendor_credit_line.location_id`` column with a tenant-scoped
composite FK to ``traceability.location (tenant_id, id)`` (constraint name
``fk_location_location_id``, matching the metadata ``_fk("location_id", "traceability", "location")``
convention used by other procurement tables).

Semantics (FS-08 / F6):

* ``location_id`` is optional. NULL (all existing rows, and callers that do not send the field)
  keeps the legacy T-05 resolution: linked vendor return -> receipt -> PO -> bill location, then the
  oldest active non-UNALLOCATED location, with the existing 422 ``VALIDATION_FAILED`` guard when
  only UNALLOCATED is available.
* A non-NULL value is an explicit posting location for that credit line. The procurement service
  validates it against the caller's tenant: unknown/cross-tenant -> 404 ``NOT_FOUND``; inactive or
  UNALLOCATED -> 422 ``VALIDATION_FAILED``. It is re-validated at posting time so a location
  deactivated after creation cannot be posted.
* Resolution precedence is explicit line location -> linked document location -> non-UNALLOCATED
  fallback, resolved per line (multi-line credits with partial explicit locations post each line to
  its own resolved location).

Upgrade is guarded/idempotent (column and FK are each added only when absent); if the column
already exists with non-NULL rows pointing outside the row's tenant (e.g. a hand-patched database)
a clear preflight error is raised before adding the FK. Downgrade drops the FK first (guarded) and
then the column (``IF EXISTS``).

Downgrade caveat: dropping the column discards any explicit per-line location values chosen since
0047. They cannot be reconstructed, so after downgrade credits fall back to the legacy
linked/fallback resolution. No other table/data is touched and metadata is re-installed by the
application (downgrade leaves the SQLAlchemy metadata at 0047, matching prior migration
conventions).
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0047_vendor_credit_location"
down_revision = "0046_outbox_relay"
branch_labels = None
depends_on = None

TABLE = "procurement.vendor_credit_line"
COLUMN = "location_id"
FK_NAME = "fk_location_location_id"
TARGET = "traceability.location"


def _table_exists() -> bool:
    return bool(
        op.get_bind()
        .execute(
            text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'procurement' AND table_name = 'vendor_credit_line'"
            )
        )
        .first()
    )


def _column_exists() -> bool:
    return bool(
        op.get_bind()
        .execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'procurement' AND table_name = 'vendor_credit_line' "
                "AND column_name = 'location_id'"
            )
        )
        .first()
    )


def _preflight_orphans() -> None:
    """Refuse with a clear message when a pre-existing column already holds cross-tenant/orphan ids."""
    orphans = op.get_bind().execute(
        text(
            "SELECT count(*) FROM procurement.vendor_credit_line c "
            "WHERE c.location_id IS NOT NULL AND NOT EXISTS ("
            "  SELECT 1 FROM traceability.location l "
            "   WHERE l.tenant_id = c.tenant_id AND l.id = c.location_id"
            ")"
        )
    ).scalar_one()
    if orphans:
        raise RuntimeError(
            f"0047 preflight: procurement.vendor_credit_line has {orphans} location_id value(s) "
            "that do not reference a traceability.location in the same tenant; resolve them before "
            "adding fk_location_location_id"
        )


def upgrade() -> None:
    if not _table_exists():
        raise RuntimeError(f"0047 preflight: table {TABLE} does not exist")
    if _column_exists():
        _preflight_orphans()
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                 WHERE table_schema = 'procurement'
                   AND table_name = 'vendor_credit_line'
                   AND column_name = 'location_id'
            ) THEN
                ALTER TABLE {TABLE} ADD COLUMN location_id uuid;
            END IF;
        END $$;
        """
    )
    # Re-check after adding the column (new rows can only be NULL here, but keeps the guard
    # symmetric for idempotent re-runs against a partially migrated database).
    _preflight_orphans()
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                 WHERE conname = '{FK_NAME}'
                   AND conrelid = '{TABLE}'::regclass
            ) THEN
                ALTER TABLE {TABLE}
                    ADD CONSTRAINT {FK_NAME}
                    FOREIGN KEY (tenant_id, location_id)
                    REFERENCES {TARGET} (tenant_id, id);
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    if not _table_exists():
        return
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                 WHERE conname = '{FK_NAME}'
                   AND conrelid = '{TABLE}'::regclass
            ) THEN
                ALTER TABLE {TABLE} DROP CONSTRAINT {FK_NAME};
            END IF;
        END $$;
        """
    )
    op.execute(f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS {COLUMN}")
