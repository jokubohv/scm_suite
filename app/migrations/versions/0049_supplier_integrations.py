"""Tenant-private supplier observations, order intents and synchronization (FS-08)."""

from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.modules.procurement.tables import REVISION_0049_TABLES

revision = "0049_supplier_integrations"
down_revision = "0048_attribute_libraries"
branch_labels = None
depends_on = None

_TABLE_NAMES = ", ".join(table.fullname for table in REVISION_0049_TABLES)


def upgrade() -> None:
    dialect = postgresql.dialect()
    for table in REVISION_0049_TABLES:
        # The platform tenant FK targets separate metadata, just as in 0015.
        op.execute(str(CreateTable(table, include_foreign_key_constraints=[]).compile(dialect=dialect)))
        for fk in sorted(table.foreign_key_constraints, key=lambda f: f.name):
            schema, target, _ = fk.elements[0].target_fullname.split(".")
            op.create_foreign_key(
                fk.name,
                table.name,
                target,
                list(fk.columns.keys()),
                [column.target_fullname.split(".")[-1] for column in fk.elements],
                source_schema=table.schema,
                referent_schema=schema,
            )
        for index in sorted(table.indexes, key=lambda ix: ix.name):
            op.execute(str(CreateIndex(index).compile(dialect=dialect)))
        op.execute(
            f"CREATE TRIGGER trg_{table.name}_touch BEFORE UPDATE ON {table.fullname} "
            "FOR EACH ROW EXECUTE FUNCTION procurement.set_updated_at()"
        )
        op.execute(f"ALTER TABLE {table.fullname} ENABLE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
        op.execute(f"CREATE POLICY tenant_isolation ON {table.fullname} USING ({predicate}) WITH CHECK ({predicate})")
    op.execute(f"REVOKE ALL ON TABLE {_TABLE_NAMES} FROM PUBLIC")
    op.execute(
        f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') THEN
                GRANT USAGE ON SCHEMA procurement TO platform_app;
                REVOKE ALL ON TABLE {_TABLE_NAMES} FROM platform_app;
                GRANT SELECT, INSERT, UPDATE ON TABLE {_TABLE_NAMES} TO platform_app;
            END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.execute(f"LOCK TABLE {_TABLE_NAMES} IN ACCESS EXCLUSIVE MODE")
    # All supplier records require a connection via a non-null tenant FK.
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT FROM procurement.supplier_connection) THEN
                RAISE EXCEPTION '0049 downgrade refused: preserve supplier accounts and order history';
            END IF;
        END $$
        """
    )
    for table in reversed(REVISION_0049_TABLES):
        op.drop_table(table.name, schema=table.schema)
