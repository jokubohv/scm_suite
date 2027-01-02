"""Opt-in purchase requirements, traceability, incoming evidence and delayed putaway."""

from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.modules.item_master.tables import assembly_tracking
from app.modules.manufacturing.tables import operation_charge_line
from app.modules.procurement.tables import REVISION_0051_TABLES

revision = "0051_receiving_requirements"
down_revision = "0050_carrier_tracking"
branch_labels = None
depends_on = None

TABLES = (assembly_tracking, operation_charge_line, *REVISION_0051_TABLES)


def upgrade() -> None:
    dialect = postgresql.dialect()
    for table in TABLES:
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
        name = table.fullname
        predicate = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_isolation ON {name} USING ({predicate}) WITH CHECK ({predicate})")
        op.execute(f"REVOKE ALL ON TABLE {name} FROM PUBLIC")
        # Decisions are immutable. A superseding observation can only close the previous attempt.
        extra = ", UPDATE(ended_at)" if table.name == "receipt_check" else ""
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') THEN
                    REVOKE ALL ON TABLE {name} FROM platform_app;
                    GRANT SELECT, INSERT{extra} ON TABLE {name} TO platform_app;
                END IF;
            END $$
        """)
    op.execute("ALTER TABLE wms.receiving_order ADD COLUMN putaway_after_post boolean NOT NULL DEFAULT false")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"LOCK TABLE {table.fullname} IN ACCESS EXCLUSIVE MODE")
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (SELECT FROM {table.fullname}) THEN
                    RAISE EXCEPTION '0051 downgrade refused: preserve receiving evidence and tracking';
                END IF;
            END $$
        """)
        op.drop_table(table.name, schema=table.schema)
    op.drop_column("receiving_order", "putaway_after_post", schema="wms")
