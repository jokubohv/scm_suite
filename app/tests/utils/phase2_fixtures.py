"""Shared disposable-Postgres helpers for the Phase 2 slice 3 structural tests.

These helpers create throwaway databases on the server selected by ``TEST_DATABASE_URL`` /
``DATABASE_URL`` and seed only the minimal rows needed to exercise the structural constraints,
C-01/C-02a/C-14/C-16 gates, and partition routing. They never touch an existing application DB.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from app.tests.utils.migration_lock import serialized_migrations

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_URL = "postgresql+asyncpg://inventory:inventory-dev-password@localhost:5432/inventory"
SYSTEM_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")


def raw_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or DEFAULT_URL
    return url.replace("postgresql+asyncpg://", "postgresql://")


def admin_url() -> str:
    prefix, _, _database = raw_url().rpartition("/")
    return f"{prefix}/postgres"


def run_alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = url
    env.pop("DATABASE_URL", None)
    with serialized_migrations():
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )


async def create_temp_db(prefix: str = "inv_p2_s3") -> tuple[str, str]:
    import asyncpg

    db_name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    temp_url = raw_url().rsplit("/", 1)[0] + f"/{db_name}"
    try:
        admin = await asyncpg.connect(admin_url())
    except (OSError, asyncpg.PostgresError) as exc:
        import pytest

        pytest.skip(f"Postgres unavailable; live Phase 2 structural test skipped ({exc})")
    try:
        await admin.execute(f'CREATE DATABASE "{db_name}"')
    except asyncpg.PostgresError as exc:
        import pytest

        pytest.skip(f"Postgres role cannot CREATE DATABASE; live Phase 2 structural test skipped ({exc})")
    finally:
        await admin.close()
    return db_name, temp_url


async def drop_temp_db(db_name: str) -> None:
    import asyncpg

    try:
        admin = await asyncpg.connect(admin_url())
    except (OSError, asyncpg.PostgresError):
        return
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await admin.close()


async def seed_core(conn: Any, tenant_id: uuid.UUID = SYSTEM_TENANT_ID) -> dict[str, uuid.UUID]:
    """Create item type/UoM/item/location/inventory_status rows for structural fixtures."""
    suffix = uuid.uuid4().hex[:10]
    item_type_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.item_type_definition (id, tenant_id, code, name) VALUES ($1, $2, $3, $4)",
        item_type_id,
        tenant_id,
        f"P2S3-IT-{suffix}",
        f"P2S3 item type {suffix}",
    )
    uom_type_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.uom_type (id, tenant_id, name, code) VALUES ($1, $2, $3, $4)",
        uom_type_id,
        tenant_id,
        f"P2S3 uom type {suffix}",
        f"P2S3-UT-{suffix}",
    )
    uom_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.uom (id, tenant_id, uom_type_id, code, name) VALUES ($1, $2, $3, $4, $5)",
        uom_id,
        tenant_id,
        uom_type_id,
        f"P2S3-EA-{suffix}",
        f"P2S3 each {suffix}",
    )
    item_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.item (id, tenant_id, item_number, display_name, item_type_id) "
        "VALUES ($1, $2, $3, $4, $5)",
        item_id,
        tenant_id,
        f"P2S3-ITEM-{suffix}",
        f"P2S3 item {suffix}",
        item_type_id,
    )
    location_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.location (id, tenant_id, code, name, location_type) "
        "VALUES ($1, $2, $3, $4, 'WAREHOUSE')",
        location_id,
        tenant_id,
        f"P2S3-LOC-{suffix}",
        f"P2S3 location {suffix}",
    )
    status_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.inventory_status (id, tenant_id, code, name) VALUES ($1, $2, $3, $4)",
        status_id,
        tenant_id,
        f"P2S3-ST-{suffix}",
        f"P2S3 status {suffix}",
    )
    return {
        "item_type_id": item_type_id,
        "uom_type_id": uom_type_id,
        "uom_id": uom_id,
        "item_id": item_id,
        "location_id": location_id,
        "status_id": status_id,
    }


async def seed_cost_targets(conn: Any, core: dict[str, uuid.UUID], tenant_id: uuid.UUID = SYSTEM_TENANT_ID) -> dict[str, uuid.UUID]:
    """Create item_cost, cost_layer, assembly_item and serial_number rows for fixtures."""
    suffix = uuid.uuid4().hex[:10]
    item_cost_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO costing.item_cost (id, tenant_id, item_id, costing_method) VALUES ($1, $2, $3, 'AVERAGE')",
        item_cost_id,
        tenant_id,
        core["item_id"],
    )
    cost_layer_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO costing.cost_layer "
        "(id, tenant_id, item_cost_id, layer_seq, layer_date, qty_original, qty_remaining, unit_cost, value_remaining) "
        "VALUES ($1, $2, $3, 1, DATE '2028-02-01', 1, 1, 1, 1)",
        cost_layer_id,
        tenant_id,
        item_cost_id,
    )
    assembly_item_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO manufacturing.assembly_item (id, tenant_id, item_id) VALUES ($1, $2, $3)",
        assembly_item_id,
        tenant_id,
        core["item_id"],
    )
    serial_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.serial_number (id, tenant_id, item_id, serial_number) VALUES ($1, $2, $3, $4)",
        serial_id,
        tenant_id,
        core["item_id"],
        f"P2S3-SN-{suffix}",
    )
    return {
        "item_cost_id": item_cost_id,
        "cost_layer_id": cost_layer_id,
        "assembly_item_id": assembly_item_id,
        "serial_id": serial_id,
    }


async def seed_simple_ledger_targets(conn: Any, core: dict[str, uuid.UUID]) -> dict[str, uuid.UUID]:
    """Back-compat alias: seed core targets only (no costing/serial rows)."""
    return core


async def insert_transaction(
    conn: Any,
    *,
    tenant_id: uuid.UUID = SYSTEM_TENANT_ID,
    ledger_sequence: int,
    transaction_type: str = "T-01",
    total_qty_base: Any = 0,
    total_value_base: Any = 0,
    transaction_date: date = date(2028, 2, 15),
) -> uuid.UUID:
    tx_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction "
        "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, total_qty_base, total_value_base) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7)",
        tx_id,
        tenant_id,
        transaction_type,
        transaction_date,
        ledger_sequence,
        total_qty_base,
        total_value_base,
    )
    return tx_id


async def insert_line(
    conn: Any,
    core: dict[str, uuid.UUID],
    transaction_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID = SYSTEM_TENANT_ID,
    line_number: int = 1,
    qty_base: Any = 5,
    value_base: Any = 50,
    movement_type: str = "RECEIPT",
    qty_uom: Any | None = None,
    transaction_date: date = date(2028, 2, 15),
) -> uuid.UUID:
    line_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction_line "
        "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, inventory_status_id, "
        " qty_uom, qty_base, value_base, movement_type, transaction_date) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
        line_id,
        tenant_id,
        transaction_id,
        line_number,
        core["item_id"],
        core["location_id"],
        core["status_id"],
        qty_base if qty_uom is None else qty_uom,
        qty_base,
        value_base,
        movement_type,
        transaction_date,
    )
    return line_id


async def insert_detail(
    conn: Any,
    core: dict[str, uuid.UUID],
    *,
    transaction_id: uuid.UUID,
    line_id: uuid.UUID,
    tenant_id: uuid.UUID = SYSTEM_TENANT_ID,
    qty_base: Any = 5,
    value_base: Any = 50,
    transaction_date: date = date(2028, 2, 15),
) -> uuid.UUID:
    detail_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction_detail "
        "(id, tenant_id, inventory_transaction_line_id, inventory_transaction_id, transaction_date, "
        " inventory_status_id, qty_base, value_base) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
        detail_id,
        tenant_id,
        line_id,
        transaction_id,
        transaction_date,
        core["status_id"],
        qty_base,
        value_base,
    )
    return detail_id
