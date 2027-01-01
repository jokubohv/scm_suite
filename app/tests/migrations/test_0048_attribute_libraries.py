"""Install over 0047 data, exercise tenant isolation and guard nonempty rollback."""

import uuid

import asyncpg
import pytest

from app.tests.utils.outbox_relay_fixtures import prod_like_database, seed_tenant
from app.tests.utils.phase2_fixtures import run_alembic

PRIOR = "0047_vendor_credit_location"
REVISION = "0048_attribute_libraries"


@pytest.mark.integration
async def test_attribute_library_upgrade_and_isolation() -> None:
    async with prod_like_database("inv_0048", target=PRIOR) as db:
        conn = await asyncpg.connect(db.admin_dsn)
        try:
            tenant, other, attribute, category, foreign, library = (uuid.uuid4() for _ in range(6))
            for company, group in ((tenant, category), (other, foreign)):
                await seed_tenant(conn, company)
                await conn.execute(
                    "INSERT INTO item_master.item_category (id, tenant_id, code, name) VALUES ($1, $2, 'cpu', 'CPU')",
                    group,
                    company,
                )
            await conn.execute(
                "INSERT INTO manufacturing.compat_attribute_def (id, tenant_id, code, name, data_type) "
                "VALUES ($1, $2, 'socket', 'Socket', 'TEXT')",
                attribute,
                tenant,
            )
            assert await conn.fetchval("SELECT to_regclass('manufacturing.attribute_library')") is None
            for command, target in (("upgrade", REVISION), ("downgrade", PRIOR), ("upgrade", REVISION)):
                migrated = run_alembic(db.admin_dsn, command, target)
                assert migrated.returncode == 0, migrated.stdout + migrated.stderr

            # Use the nonowner product login's privileges even on local Unix socket clusters.
            await conn.execute(f'SET ROLE "{db.app_role}"')
            await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(tenant))
            create_library = (
                "INSERT INTO manufacturing.attribute_library (id, tenant_id, code, revision, manifest) "
                "VALUES ($1, $2, 'computing', $3, '{}')"
            )
            await conn.execute(create_library, library, tenant, 1)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(create_library, uuid.uuid4(), tenant, 2)
            bind = (
                "INSERT INTO manufacturing.attribute_binding "
                "(id, tenant_id, library_id, category_id, attribute_def_id, group_code, label) "
                "VALUES (gen_random_uuid(), $1, $2, $3, $4, 'cpu', 'Socket')"
            )
            with pytest.raises(asyncpg.ForeignKeyViolationError):
                await conn.execute(bind, tenant, library, foreign, attribute)
            await conn.execute(bind, tenant, library, category, attribute)
            await conn.execute("UPDATE manufacturing.attribute_library SET is_current=false WHERE id=$1", library)
            await conn.execute(create_library, uuid.uuid4(), tenant, 2)
            assert await conn.fetchval("SELECT count(*) FROM manufacturing.attribute_library") == 2
            assert await conn.fetchval("SELECT count(*) FROM manufacturing.attribute_binding") == 1
            await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(other))
            assert await conn.fetchval("SELECT count(*) FROM manufacturing.attribute_library") == 0
            assert await conn.fetchval("SELECT count(*) FROM manufacturing.attribute_binding") == 0
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(create_library, uuid.uuid4(), tenant, 3)
            await conn.execute("RESET ROLE")
            guarded = run_alembic(db.admin_dsn, "downgrade", PRIOR)
            assert guarded.returncode != 0 and "0048 downgrade" in guarded.stderr + guarded.stdout
            assert await conn.fetchval("SELECT count(*) FROM manufacturing.attribute_binding") == 1
        finally:
            await conn.close()
