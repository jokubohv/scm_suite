"""Tests for migration 0047 — F6 explicit T-05 location on vendor credit lines.

Covers:

* static revision chain (0047 -> 0046_outbox_relay), metadata column/FK shape matching the
  installed DDL convention (nullable ``location_id`` + tenant-scoped composite FK named
  ``fk_location_location_id`` to ``traceability.location (tenant_id, id)``);
* fresh full ``upgrade head`` and downgrade ``0050 -> 0046 -> 0045 -> 0050``;
* dirty ``0046 -> 0047`` upgrade preserving existing credit lines with NULL ``location_id``;
* database-level composite FK enforcement (same-tenant location allowed, cross-tenant/unknown
  rejected) and NULL allowed;
* guarded partial upgrade (column already present), orphan preflight refusal before FK DDL, and
  guarded downgrade when the FK/column are already absent.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    run_alembic,
    seed_core,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0047_vendor_credit_location.py"
HEAD = "0047_vendor_credit_location"
FINAL_HEAD = "0051_receiving_requirements"
PRIOR = "0046_outbox_relay"
PRIOR_0045 = "0045_defaults_approval_rounds"
FK_NAME = "fk_location_location_id"
FK_DEF = "FOREIGN KEY (tenant_id, location_id) REFERENCES traceability.location(tenant_id, id)"
IDENTITY_TABLE = "procurement.vendor_credit_line"


def _load_migration():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("migration_0047_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_0047_static_revision_and_metadata_shape() -> None:
    from sqlalchemy.dialects.postgresql import UUID as PG_UUID

    from app.migrations import chain_guard
    from app.modules.procurement import tables as t

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD and down_revision == PRIOR
    assert len(HEAD) <= 32

    migration = _load_migration()
    assert migration.revision == HEAD and migration.down_revision == PRIOR
    assert migration.TABLE == IDENTITY_TABLE
    assert migration.COLUMN == "location_id"
    assert migration.FK_NAME == FK_NAME
    assert migration.TARGET == "traceability.location"

    table = t.vendor_credit_line
    assert table.fullname == IDENTITY_TABLE
    column = table.c.location_id
    assert isinstance(column.type, PG_UUID)
    assert column.nullable is True

    matching = [
        fk
        for fk in table.foreign_key_constraints
        if {c.name for c in fk.columns} == {"tenant_id", "location_id"}
    ]
    assert len(matching) == 1, [fk.name for fk in table.foreign_key_constraints]
    fk = matching[0]
    assert fk.name == FK_NAME
    elements = list(fk.elements)
    assert [element.target_fullname for element in elements] == [
        "traceability.location.tenant_id",
        "traceability.location.id",
    ]
    # Metadata column/FK are also visible through the procurement module metadata union.
    assert "location_id" in table.c
    assert any(fk.name == FK_NAME for fk in table.foreign_key_constraints)


async def _seed_credit_rows(conn) -> dict[str, uuid.UUID]:
    core = await seed_core(conn, SYSTEM_TENANT_ID)
    suffix = uuid.uuid4().hex[:10]
    vendor_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name) VALUES ($1, $2, $3, $4)",
        vendor_id,
        SYSTEM_TENANT_ID,
        f"F6-V-{suffix}",
        f"F6 vendor {suffix}",
    )
    credit_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor_credit "
        "(id, tenant_id, document_number, vendor_id, vendor_credit_number, transaction_date) "
        "VALUES ($1, $2, $3, $4, $5, DATE '2026-10-23')",
        credit_id,
        SYSTEM_TENANT_ID,
        f"VC-F6-{suffix}",
        vendor_id,
        f"VCN-F6-{suffix}",
    )
    line_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor_credit_line "
        "(id, tenant_id, vendor_credit_id, line_number, item_id, qty, unit_price, amount) "
        "VALUES ($1, $2, $3, 1, $4, 1, 5, 5)",
        line_id,
        SYSTEM_TENANT_ID,
        credit_id,
        core["item_id"],
    )
    return {
        "vendor_id": vendor_id,
        "credit_id": credit_id,
        "line_id": line_id,
        "item_id": core["item_id"],
        "location_id": core["location_id"],
    }


async def _column_info(conn):
    row = await conn.fetchrow(
        "SELECT data_type, udt_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'procurement' AND table_name = 'vendor_credit_line' "
        "AND column_name = 'location_id'"
    )
    return dict(row) if row is not None else None


async def _fk_definition(conn):
    return await conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'procurement.vendor_credit_line'::regclass AND conname = $1",
        FK_NAME,
    )


async def _alembic_version(conn) -> str:
    return await conn.fetchval("SELECT version_num FROM public.alembic_version")


@pytest.mark.integration
async def test_0047_fresh_upgrade_and_downgrade_chain() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_0047_fresh")
    conn = None
    try:
        fresh = run_alembic(url, "upgrade", "head")
        assert fresh.returncode == 0, fresh.stdout + fresh.stderr
        conn = await asyncpg.connect(url)
        assert await _alembic_version(conn) == FINAL_HEAD
        col = await _column_info(conn)
        assert col == {"data_type": "uuid", "udt_name": "uuid", "is_nullable": "YES"}
        assert await _fk_definition(conn) == FK_DEF

        # 0047 -> 0046 removes the FK then the column.
        down_one = run_alembic(url, "downgrade", PRIOR)
        assert down_one.returncode == 0, down_one.stdout + down_one.stderr
        assert await _alembic_version(conn) == PRIOR
        assert await _column_info(conn) is None
        assert await _fk_definition(conn) is None

        down_two = run_alembic(url, "downgrade", PRIOR_0045)
        assert down_two.returncode == 0, down_two.stdout + down_two.stderr
        assert await _alembic_version(conn) == PRIOR_0045

        # Re-upgrade restores the column and FK.
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        assert await _alembic_version(conn) == FINAL_HEAD
        assert (await _column_info(conn) or {}).get("data_type") == "uuid"
        assert await _fk_definition(conn) == FK_DEF
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(db_name)


@pytest.mark.integration
async def test_0047_dirty_upgrade_fk_enforcement_and_guards() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_0047_dirty")
    conn = None
    try:
        prior = run_alembic(url, "upgrade", PRIOR)
        assert prior.returncode == 0, prior.stdout + prior.stderr
        conn = await asyncpg.connect(url)
        assert await _alembic_version(conn) == PRIOR
        # Fresh rebuilds compile the current metadata for the early procurement tables (0017), so
        # the column may already exist at 0046. Emulate a real pre-0047 installed database (upgraded
        # when 0047 did not exist yet) by removing it before seeding legacy rows.
        if await _column_info(conn) is not None:
            if await _fk_definition(conn) is not None:
                await conn.execute(
                    "ALTER TABLE procurement.vendor_credit_line DROP CONSTRAINT fk_location_location_id"
                )
            await conn.execute("ALTER TABLE procurement.vendor_credit_line DROP COLUMN location_id")
        assert await _column_info(conn) is None
        ids = await _seed_credit_rows(conn)

        up = run_alembic(url, "upgrade", HEAD)
        assert up.returncode == 0, up.stdout + up.stderr
        assert await _alembic_version(conn) == HEAD
        assert await _column_info(conn) == {"data_type": "uuid", "udt_name": "uuid", "is_nullable": "YES"}
        assert await _fk_definition(conn) == FK_DEF
        # Existing pre-0047 row survives with NULL location_id.
        assert (
            await conn.fetchval(
                "SELECT location_id FROM procurement.vendor_credit_line WHERE id = $1",
                ids["line_id"],
            )
            is None
        )

        # NULL is allowed; a same-tenant active location is accepted.
        second_line = uuid.uuid4()
        await conn.execute(
            "INSERT INTO procurement.vendor_credit_line "
            "(id, tenant_id, vendor_credit_id, line_number) VALUES ($1, $2, $3, 2)",
            second_line,
            SYSTEM_TENANT_ID,
            ids["credit_id"],
        )
        await conn.execute(
            "UPDATE procurement.vendor_credit_line SET location_id = $1 WHERE id = $2",
            ids["location_id"],
            ids["line_id"],
        )
        assert (
            await conn.fetchval(
                "SELECT location_id FROM procurement.vendor_credit_line WHERE id = $1",
                ids["line_id"],
            )
            == ids["location_id"]
        )

        # Composite tenant FK: tenant B location cannot be attached to tenant A line (even though
        # the location UUID exists), and an unknown location fails too.
        other_tenant = uuid.uuid4()
        await conn.execute(
            "INSERT INTO platform.tenant (id, tenant_id, code, name, base_currency_code, timezone, status) "
            "VALUES ($1, $1, $2, $3, 'USD', 'UTC', 'ACTIVE')",
            other_tenant,
            f"F6T{uuid.uuid4().hex[:5]}",
            "F6 other tenant",
        )
        other_location = uuid.uuid4()
        await conn.execute(
            "INSERT INTO traceability.location (id, tenant_id, code, name, location_type) "
            "VALUES ($1, $2, $3, $4, 'WAREHOUSE')",
            other_location,
            other_tenant,
            f"F6-OLOC-{uuid.uuid4().hex[:5]}",
            "F6 other location",
        )
        for bad_location in (other_location, uuid.uuid4()):
            with pytest.raises(asyncpg.ForeignKeyViolationError):
                await conn.execute(
                    "INSERT INTO procurement.vendor_credit_line "
                    "(id, tenant_id, vendor_credit_id, line_number, location_id) "
                    "VALUES ($1, $2, $3, 3, $4)",
                    uuid.uuid4(),
                    SYSTEM_TENANT_ID,
                    ids["credit_id"],
                    bad_location,
                )

        # Downgrade removes the FK then the column; rows are preserved (explicit values are lost).
        down = run_alembic(url, "downgrade", PRIOR)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await _alembic_version(conn) == PRIOR
        assert await _column_info(conn) is None
        assert await _fk_definition(conn) is None
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM procurement.vendor_credit_line WHERE vendor_credit_id = $1",
                ids["credit_id"],
            )
            == 2
        )

        # Guarded partial upgrade: column already exists (e.g. hand-patched/half-migrated DB).
        await conn.execute("ALTER TABLE procurement.vendor_credit_line ADD COLUMN location_id uuid")
        # Orphan preflight refuses before FK DDL when the existing column holds an invalid value.
        await conn.execute(
            "UPDATE procurement.vendor_credit_line SET location_id = $1 WHERE id = $2",
            uuid.uuid4(),
            ids["line_id"],
        )
        refused = run_alembic(url, "upgrade", HEAD)
        assert refused.returncode != 0
        assert "0047 preflight" in (refused.stdout + refused.stderr)
        assert await _alembic_version(conn) == PRIOR
        assert await _fk_definition(conn) is None
        # Clear the orphan; the guarded upgrade then adds only the FK.
        await conn.execute(
            "UPDATE procurement.vendor_credit_line SET location_id = NULL WHERE id = $1",
            ids["line_id"],
        )
        guarded = run_alembic(url, "upgrade", HEAD)
        assert guarded.returncode == 0, guarded.stdout + guarded.stderr
        assert await _alembic_version(conn) == HEAD
        assert await _fk_definition(conn) == FK_DEF

        # Guarded downgrade when the FK/column are already absent (no error, idempotent).
        await conn.execute("ALTER TABLE procurement.vendor_credit_line DROP CONSTRAINT fk_location_location_id")
        await conn.execute("ALTER TABLE procurement.vendor_credit_line DROP COLUMN location_id")
        guarded_down = run_alembic(url, "downgrade", PRIOR)
        assert guarded_down.returncode == 0, guarded_down.stdout + guarded_down.stderr
        assert await _alembic_version(conn) == PRIOR
        reup = run_alembic(url, "upgrade", HEAD)
        assert reup.returncode == 0, reup.stdout + reup.stderr
        assert await _fk_definition(conn) == FK_DEF
        # Both existing rows survive the cycles with NULL location_id (explicit value was dropped on
        # the first downgrade and never reconstructed).
        rows = await conn.fetch(
            "SELECT location_id FROM procurement.vendor_credit_line WHERE vendor_credit_id = $1",
            ids["credit_id"],
        )
        assert len(rows) == 2 and all(row["location_id"] is None for row in rows)
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(db_name)
