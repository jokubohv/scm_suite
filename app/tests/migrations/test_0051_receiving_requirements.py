"""Previous-head upgrade and rollback safety with real PostgreSQL privileges."""

import uuid

import asyncpg
import pytest

from app.tests.utils.outbox_relay_fixtures import prod_like_database, seed_tenant
from app.tests.utils.phase2_fixtures import run_alembic


@pytest.mark.integration
async def test_upgrade_receiving_policy_isolation_and_preserved_history():
    prior = "0050_carrier_tracking"
    async with prod_like_database("inv_0051", target=prior) as db:
        conn = await asyncpg.connect(db.admin_dsn)
        try:
            tenant = uuid.uuid4()
            await seed_tenant(conn, tenant)
            for command, rev in [("upgrade", "head"), ("downgrade", prior), ("upgrade", "head")]:
                assert await conn.fetchval(
                    "SELECT EXISTS (SELECT FROM information_schema.columns WHERE table_schema='wms' "
                    "AND table_name='receiving_order' AND column_name='putaway_after_post')"
                ) == (command == "downgrade")
                result = run_alembic(db.admin_dsn, command, rev)
                assert result.returncode == 0, result.stderr
                assert await conn.fetchval("SELECT to_regclass('procurement.receipt_check') IS NOT NULL") == (
                    command == "upgrade"
                )
            await conn.execute(f'SET ROLE "{db.app_role}"')
            await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(tenant))
            for name in ("receiving_requirement_revision", "po_line_receiving_snapshot", "receipt_check"):
                assert await conn.fetchval(f"SELECT count(*) FROM procurement.{name}") == 0
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(f"DELETE FROM procurement.{name}")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(
                    "INSERT INTO procurement.receiving_requirement_revision(id,tenant_id,item_id,revision,policy) "
                    "VALUES(gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),1,'{}')"
                )
        finally:
            await conn.close()
