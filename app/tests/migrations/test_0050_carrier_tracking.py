"""Per-package carrier observations are isolated from other companies and WMS state."""

import uuid

import asyncpg
import pytest

from app.tests.utils.outbox_relay_fixtures import prod_like_database, seed_tenant
from app.tests.utils.phase2_fixtures import run_alembic

PRIOR = "0049_supplier_integrations"
REVISION = "0050_carrier_tracking"


@pytest.mark.integration
async def test_carrier_tracking_upgrade_isolation_and_downgrade() -> None:
    async with prod_like_database("inv_0050", target=PRIOR) as db:
        conn = await asyncpg.connect(db.admin_dsn)
        try:
            tenant, other, shipment, foreign = (uuid.uuid4() for _ in range(4))
            for company, package in ((tenant, shipment), (other, foreign)):
                await seed_tenant(conn, company)
                location = await conn.fetchval(
                    "INSERT INTO traceability.location (id, tenant_id, code, name, location_type) "
                    "VALUES (gen_random_uuid(), $1, 'HOME', 'Receiving', 'WAREHOUSE') RETURNING id",
                    company,
                )
                await conn.execute(
                    "INSERT INTO wms.inbound_shipment (id, tenant_id, shipment_number, location_id, status) "
                    "VALUES ($1, $2, 'SI:PHYSICAL:123', $3, 'IN_TRANSIT')",
                    package,
                    company,
                    location,
                )
            for command, target in (("upgrade", REVISION), ("downgrade", PRIOR), ("upgrade", REVISION)):
                result = run_alembic(db.admin_dsn, command, target)
                assert result.returncode == 0, result.stdout + result.stderr
                exists = await conn.fetchval("SELECT to_regclass('procurement.carrier_tracking') IS NOT NULL")
                assert exists == (command == "upgrade")

            await conn.execute(f'SET ROLE "{db.app_role}"')
            await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(tenant))
            create = (
                "INSERT INTO procurement.carrier_tracking (id, tenant_id, inbound_shipment_id, tracking_key) "
                "VALUES (gen_random_uuid(), $1, $2, repeat('a', 64)) RETURNING failure_count, snapshot, version"
            )
            with pytest.raises(asyncpg.ForeignKeyViolationError):
                await conn.fetchrow(create, tenant, foreign)
            row = await conn.fetchrow(create, tenant, shipment)
            assert tuple(row) == (0, None, 1)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.fetchrow(create, tenant, shipment)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("UPDATE procurement.carrier_tracking SET failure_count=-1")
            await conn.execute(
                """UPDATE procurement.carrier_tracking SET observed_at=now(), snapshot='{"status":"DELIVERED"}'"""
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("DELETE FROM procurement.carrier_tracking")
            await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(other))
            assert await conn.fetchval("SELECT count(*) FROM procurement.carrier_tracking") == 0
            assert await conn.execute("UPDATE procurement.carrier_tracking SET snapshot=NULL") == "UPDATE 0"
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetchrow(create, tenant, shipment)
            await conn.fetchrow(create, other, foreign)
            await conn.execute("RESET ROLE")
            guarded = run_alembic(db.admin_dsn, "downgrade", PRIOR)
            assert guarded.returncode != 0 and "0050 downgrade" in guarded.stderr + guarded.stdout
            assert await conn.fetchval(
                "SELECT snapshot->>'status' FROM procurement.carrier_tracking WHERE tenant_id=$1", tenant
            ) == "DELIVERED"
            assert await conn.fetchval("SELECT status FROM wms.inbound_shipment WHERE id=$1", shipment) == "IN_TRANSIT"
        finally:
            await conn.close()
