"""Store the latest tenant-private carrier observation per inbound shipment (FS-08)."""

from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.modules.procurement.tables import carrier_tracking

revision = "0050_carrier_tracking"
down_revision = "0049_supplier_integrations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = postgresql.dialect()
    # Both foreign keys reference tables in other modules' metadata.
    op.execute(str(CreateTable(carrier_tracking, include_foreign_key_constraints=[]).compile(dialect=dialect)))
    for fk in sorted(carrier_tracking.foreign_key_constraints, key=lambda f: f.name):
        schema, target, _ = fk.elements[0].target_fullname.split(".")
        op.create_foreign_key(
            fk.name,
            carrier_tracking.name,
            target,
            list(fk.columns.keys()),
            [column.target_fullname.split(".")[-1] for column in fk.elements],
            source_schema=carrier_tracking.schema,
            referent_schema=schema,
        )
    for index in sorted(carrier_tracking.indexes, key=lambda ix: ix.name):
        op.execute(str(CreateIndex(index).compile(dialect=dialect)))
    op.execute(
        "CREATE TRIGGER trg_carrier_tracking_touch BEFORE UPDATE ON procurement.carrier_tracking "
        "FOR EACH ROW EXECUTE FUNCTION procurement.set_updated_at()"
    )
    op.execute("ALTER TABLE procurement.carrier_tracking ENABLE ROW LEVEL SECURITY")
    predicate = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    op.execute(
        f"CREATE POLICY tenant_isolation ON procurement.carrier_tracking USING ({predicate}) WITH CHECK ({predicate})"
    )
    op.execute("REVOKE ALL ON TABLE procurement.carrier_tracking FROM PUBLIC")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') THEN
                GRANT USAGE ON SCHEMA procurement TO platform_app;
                REVOKE ALL ON TABLE procurement.carrier_tracking FROM platform_app;
                GRANT SELECT, INSERT, UPDATE ON TABLE procurement.carrier_tracking TO platform_app;
            END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.execute("LOCK TABLE procurement.carrier_tracking IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT FROM procurement.carrier_tracking) THEN
                RAISE EXCEPTION '0050 downgrade refused: preserve carrier observations and polling state';
            END IF;
        END $$
        """
    )
    op.drop_table(carrier_tracking.name, schema=carrier_tracking.schema)
