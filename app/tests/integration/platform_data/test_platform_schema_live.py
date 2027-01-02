"""Read-only live schema checks for the FS-00 platform tables (graceful skip without DB)."""

from __future__ import annotations

import asyncio
import os

import pytest

DEFAULT_URL = "postgresql+asyncpg://inventory:inventory-dev-password@localhost:5432/inventory"


def _raw_url() -> str:
    # Contract builders call os.environ.setdefault("DATABASE_URL", "...localhost...") at import
    # time, so in a full suite DATABASE_URL can be the localhost default even when the caller
    # supplied a real TEST_DATABASE_URL. Prefer the explicit test DSN.
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or DEFAULT_URL
    return url.replace("postgresql+asyncpg://", "postgresql://")


def test_raw_url_prefers_test_database_url_over_localhost_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DEFAULT_URL)
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://inventory:inventory@127.0.0.1:55999/inventory_test")
    assert _raw_url() == "postgresql://inventory:inventory@127.0.0.1:55999/inventory_test"


def test_raw_url_falls_back_to_database_url_then_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:55998/db")
    assert _raw_url() == "postgresql://u:p@127.0.0.1:55998/db"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert _raw_url() == DEFAULT_URL.replace("postgresql+asyncpg://", "postgresql://")


async def _try_connect():
    import asyncpg

    try:
        return await asyncpg.connect(_raw_url())
    except (OSError, asyncpg.PostgresError):
        return None


def _run(coro):
    return asyncio.run(coro)


def test_platform_schema_present() -> None:
    async def check():
        conn = await _try_connect()
        if conn is None:
            pytest.skip("database unavailable")
        try:
            head = await conn.fetchval("select version_num from public.alembic_version")
            # Base tables only: exclude inherited month partitions and DEFAULT partitions
            # (P4-4a/0043 adds platform.audit_event_default + outbox_event_default children).
            tables = await conn.fetchval(
                "select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = 'platform' and c.relkind in ('r', 'p') and not c.relispartition"
            )
            assert tables == 35, tables
            assert head in {"0003_platform_events", "0004_item_master", "0005_item_master_uom", "0006_pricing", "0007_traceability_registry", "0008_ledger_core", "0009_ledger_commitment_guards", "0010_ledger_balances", "0011_costing", "0012_costing_standard", "0013_numbered_inventory", "0014_counts", "0015_procurement_vendors", "0016_procurement_ordering", "0017_procurement_billing", "0018_manufacturing_master", "0019_manufacturing_routing", "0020_manufacturing_execution", "0021_planning", "0022_planning_atp", "0023_wms_setup", "0024_wms_inbound", "0025_wms_execution", "0026_quality", "0027_consigned", "0028_extensions", "0029_reporting_views", "0030_rls_grants_verify", "0031_count_post_txn_idx", "0032_currency_global_writes", "0033_posted_link_uniqueness", "0034_posted_link_headers", "0035_fields_fks_identity", "0036_default_partitions", "0037_transfer_stage_links", "0038_import_batch_links", "0039_serial_projection_writers", "0040_phase3_closure", "0041_group_average_consolidation", "0042_source_document_registry", "0043_partition_defaults", "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", "0051_receiving_requirements"}
        finally:
            await conn.close()
    _run(check())


def test_rls_partition_and_trigger_guards() -> None:
    async def check():
        conn = await _try_connect()
        if conn is None:
            pytest.skip("database unavailable")
        try:
            rls = await conn.fetchval(
                "select count(*) from pg_class c join pg_namespace n on n.oid=c.relnamespace "
                "where n.nspname='platform' and c.relrowsecurity"
            )
            policies = await conn.fetchval("select count(*) from pg_policies where schemaname='platform'")
            assert rls >= 32 and policies >= 64
            partitioned = {r["relname"] for r in await conn.fetch(
                "select c.relname from pg_class c join pg_namespace n on n.oid=c.relnamespace "
                "where n.nspname='platform' and c.relkind='p'"
            )}
            assert {"audit_event", "outbox_event"} <= partitioned
            append_triggers = await conn.fetchval(
                "select count(*) from pg_trigger t join pg_class c on c.oid=t.tgrelid "
                "join pg_namespace n on n.oid=c.relnamespace where n.nspname='platform' "
                "and t.tgname like '%append_only%'"
            )
            assert append_triggers >= 5
        finally:
            await conn.close()
    _run(check())


def test_seed_rows_and_identity_columns() -> None:
    async def check():
        conn = await _try_connect()
        if conn is None:
            pytest.skip("database unavailable")
        try:
            assert await conn.fetchval("select count(*) from platform.tenant") >= 1
            assert await conn.fetchval("select count(*) from platform.currency") >= 10
            assert await conn.fetchval("select count(*) from platform.job_definition") >= 4
            cols = {r["column_name"] for r in await conn.fetch(
                "select column_name from information_schema.columns where table_schema='platform' and table_name='app_user'"
            )}
            assert {"identity_id", "membership_status", "token_version", "joined_at"} <= cols
            sso_tables = {r["tablename"] for r in await conn.fetch(
                "select tablename from pg_tables where schemaname='platform'"
            )}
            assert {"tenant_sso_connection", "user_identity_link", "sso_group_role_map", "user_session", "tenant_invitation"} <= sso_tables
        finally:
            await conn.close()
    _run(check())


def test_append_only_triggers_reject_mutation() -> None:
    async def check():
        conn = await _try_connect()
        if conn is None:
            pytest.skip("database unavailable")
        import asyncpg

        try:
            async with conn.transaction():
                system = "00000000-0000-0000-0000-000000000000"
                row_id = "11111111-1111-1111-1111-111111111111"
                await conn.execute(
                    "insert into platform.finance_journal_intent "
                    "(id, tenant_id, intent_line_no, source_doc_type, posting_rule_id, account_ref, "
                    " debit_amount_base, credit_amount_base, currency_code, status) "
                    "values ($1::uuid,$2::uuid,1,'INTEGRATION_TEST','RCPT','ACC',1,0,'USD','RECORDED')",
                    row_id, system,
                )
                with pytest.raises(asyncpg.PostgresError):
                    await conn.execute("update platform.finance_journal_intent set account_ref='X'")
                await conn.execute("rollback")
        finally:
            await conn.close()
    _run(check())
