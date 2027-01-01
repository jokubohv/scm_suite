"""Supplier storage upgrades existing POs, isolates accounts and retains purchase history."""

import uuid

import asyncpg
import pytest

from app.tests.utils.outbox_relay_fixtures import prod_like_database, seed_tenant
from app.tests.utils.phase2_fixtures import run_alembic

PRIOR = "0048_attribute_libraries"
REVISION = "0049_supplier_integrations"


@pytest.mark.integration
async def test_supplier_upgrade_isolation_and_downgrade() -> None:
    async with prod_like_database("inv_0049", target=PRIOR) as db:
        conn = await asyncpg.connect(db.admin_dsn)
        try:
            tenant, other, vendor, foreign_vendor, first, second = (uuid.uuid4() for _ in range(6))
            for company, supplier in ((tenant, vendor), (other, foreign_vendor)):
                await seed_tenant(conn, company)
                await conn.execute(
                    "INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name) "
                    "VALUES ($1, $2, 'V1', 'Parts')",
                    supplier,
                    company,
                )
            for po, number in ((first, "PO1"), (second, "PO2")):
                await conn.execute(
                    "INSERT INTO procurement.purchase_order (id, tenant_id, vendor_id, document_number, transaction_date) "
                    "VALUES ($1, $2, $3, $4, current_date)",
                    po,
                    tenant,
                    vendor,
                    number,
                )
            for command, target in (("upgrade", REVISION), ("downgrade", PRIOR), ("upgrade", REVISION)):
                assert await conn.fetchval("SELECT to_regclass('procurement.supplier_connection') IS NULL") == (
                    command == "upgrade"
                )
                result = run_alembic(db.admin_dsn, command, target)
                assert result.returncode == 0, result.stdout + result.stderr

            # Exercise the real application grants, including on socket-only test clusters.
            await conn.execute(f'SET ROLE "{db.app_role}"')
            await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(tenant))
            connect = (
                "INSERT INTO procurement.supplier_connection "
                "(id, tenant_id, vendor_id, provider, account_ref, credential_ref) "
                "VALUES (gen_random_uuid(), $1, $2, 'jlcpcb', 'account', 'ref') RETURNING id, status, allow_orders"
            )
            with pytest.raises(asyncpg.ForeignKeyViolationError):
                await conn.fetchrow(connect, tenant, foreign_vendor)
            account, status, enabled = await conn.fetchrow(connect, tenant, vendor)
            assert (status, enabled) == ("INACTIVE", False)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.fetchrow(connect, tenant, vendor)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("UPDATE procurement.supplier_connection SET sync_minutes=0")
            await conn.execute("UPDATE procurement.supplier_connection SET status='ENABLED', tested_at=now()")
            offer = (
                "INSERT INTO procurement.supplier_offer (id, tenant_id, connection_id, code) "
                "VALUES (gen_random_uuid(), $1, $2, 'C123')"
            )
            await conn.execute(offer, tenant, account)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(offer, tenant, account)
            order = (
                "INSERT INTO procurement.supplier_order "
                "(id, tenant_id, connection_id, purchase_order_id, selection, batch_number) "
                "VALUES (gen_random_uuid(), $1, $2, $3, '[]', $4)"
            )
            await conn.execute(order, tenant, account, first, "batch")
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(order, tenant, account, first, None)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(order, tenant, account, second, "batch")
            await conn.execute(
                "INSERT INTO procurement.supplier_sync (id, tenant_id, connection_id, operation) "
                "VALUES (gen_random_uuid(), $1, $2, 'offers')",
                tenant,
                account,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("DELETE FROM procurement.supplier_order")
            await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(other))
            for table in ("supplier_connection", "supplier_offer", "supplier_order", "supplier_sync"):
                assert await conn.fetchval(f"SELECT count(*) FROM procurement.{table}") == 0
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetchrow(connect, tenant, vendor)
            with pytest.raises(asyncpg.ForeignKeyViolationError):
                await conn.execute(offer, other, account)
            await conn.fetchrow(connect, other, foreign_vendor)

            await conn.execute("RESET ROLE")
            guarded = run_alembic(db.admin_dsn, "downgrade", PRIOR)
            assert guarded.returncode != 0 and "0049 downgrade" in guarded.stderr + guarded.stdout
            assert await conn.fetchval("SELECT purchase_order_id FROM procurement.supplier_order") == first
        finally:
            await conn.close()
