"""Tenant-private technical attribute libraries and category assignments (FS-09)."""

from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.modules.manufacturing.tables import LIBRARY_TABLES

revision = "0048_attribute_libraries"
down_revision = "0047_vendor_credit_location"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = postgresql.dialect()
    for table in LIBRARY_TABLES:
        # Cross-module targets have separate SQLAlchemy metadata. Resolve them by
        # schema and column name after creating the table, as in 0020.
        op.execute(str(CreateTable(table, include_foreign_key_constraints=[]).compile(dialect=dialect)))
        for fk in sorted(table.foreign_key_constraints, key=lambda f: f.name):
            target_schema, target, _ = fk.elements[0].target_fullname.split(".")
            op.create_foreign_key(
                fk.name, table.name, target, list(fk.columns.keys()),
                [column.target_fullname.split(".")[-1] for column in fk.elements],
                source_schema=table.schema, referent_schema=target_schema,
            )
        for index in sorted(table.indexes, key=lambda ix: ix.name):
            op.execute(str(CreateIndex(index).compile(dialect=dialect)))
        op.execute(f"ALTER TABLE {table.fullname} ENABLE ROW LEVEL SECURITY")
        # Built-ins come from the application catalog. All stored revisions are private.
        predicate = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
        op.execute(f"CREATE POLICY tenant_isolation ON {table.fullname} USING ({predicate}) WITH CHECK ({predicate})")
        op.execute(f"REVOKE ALL ON TABLE {table.fullname} FROM PUBLIC")

    op.execute(
        """
        CREATE TRIGGER trg_attribute_library_touch BEFORE UPDATE ON manufacturing.attribute_library
        FOR EACH ROW EXECUTE FUNCTION manufacturing.set_updated_at()
        """
    )
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') THEN
                GRANT USAGE ON SCHEMA manufacturing TO platform_app;
                REVOKE ALL ON manufacturing.attribute_library, manufacturing.attribute_binding FROM platform_app;
                GRANT SELECT, INSERT ON manufacturing.attribute_library, manufacturing.attribute_binding TO platform_app;
                GRANT UPDATE (is_current, updated_at, updated_by, version)
                    ON manufacturing.attribute_library TO platform_app;
            END IF;
        END $$
        """
    )


def downgrade() -> None:
    # Stop new installs before checking. Protect even inactive historical snapshots.
    op.execute("LOCK TABLE manufacturing.attribute_library, manufacturing.attribute_binding IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT FROM manufacturing.attribute_library) THEN
                RAISE EXCEPTION '0048 downgrade refused: retain installed attribute library history';
            END IF;
        END $$
        """
    )
    op.drop_table("attribute_binding", schema="manufacturing")
    op.drop_table("attribute_library", schema="manufacturing")
