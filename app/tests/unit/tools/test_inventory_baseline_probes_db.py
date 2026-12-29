"""Disposable-DB regression tests for baseline probes CNT-03 / CNT-04 (D-15 / M-17 re-scope).

Runs only when ``INVENTORY_BASELINE_TEST_DSN`` points at a disposable, migrated database. Every
seeded row lives in a transaction that is rolled back at the end of the test; nothing is committed.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.modules.counts import tables as ct
from app.tests.integration.counts.conftest import (
    _enable_flag,
    _seed_item_master,
    _seed_location_status,
    _seed_tenant,
    seed_balance,
)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[4]
DSN_ENV = "INVENTORY_BASELINE_TEST_DSN"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "inventory_baseline_probe_under_test", ROOT / "tools" / "inventory_baseline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ib = _load_tool()


def _async_url(dsn: str) -> str:
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    if dsn.startswith("postgresql://"):
        return "postgresql+asyncpg://" + dsn[len("postgresql://") :]
    if dsn.startswith("postgresql+psycopg2://"):
        return "postgresql+asyncpg://" + dsn[len("postgresql+psycopg2://") :]
    return dsn


@pytest.fixture()
async def world():
    dsn = os.environ.get(DSN_ENV)
    if not dsn:
        pytest.skip(f"{DSN_ENV} not set; skipping disposable-database probe test")
    engine = create_async_engine(_async_url(dsn), pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            session = AsyncSession(
                bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            try:
                suffix = uuid4().hex[:8].upper()
                tenant, item, item2, location, status = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
                await _seed_tenant(session, tenant, f"BL{suffix[:6]}")
                await _seed_item_master(session, tenant, suffix=suffix, item_ids=(item, item2))
                await _seed_location_status(
                    session, tenant, location_id=location, status_id=status, suffix=suffix
                )
                await _enable_flag(session, tenant, True)
                await session.flush()
                uom = (
                    await session.execute(
                        text(
                            "SELECT base_uom_id FROM item_master.item "
                            "WHERE tenant_id = :t AND id = :i"
                        ),
                        {"t": tenant, "i": item},
                    )
                ).scalar_one()
                yield SimpleNamespace(
                    session=session, tenant=tenant, item=item, item2=item2,
                    location=location, status=status, uom=uom,
                )
            finally:
                await session.close()
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        await engine.dispose()


async def _columns(world: SimpleNamespace) -> dict[str, set[str]]:
    schema_list = ",".join(f"'{schema}'" for schema in ib.CORE_SCHEMAS)
    rows = (
        await world.session.execute(
            text(
                "SELECT table_schema, table_name, column_name FROM information_schema.columns "
                f"WHERE table_schema IN ({schema_list})"
            )
        )
    ).all()
    columns: dict[str, set[str]] = {}
    for schema, table, column in rows:
        columns.setdefault(f"{schema}.{table}", set()).add(column)
    return columns


def _spec(probe_id: str):
    return next(item for item in ib.PROBES if item.id == probe_id)


async def _probe_count(world: SimpleNamespace, probe_id: str) -> int:
    spec = _spec(probe_id)
    assert ib.requirements_missing(spec, await _columns(world)) == []
    sql = ib.build_probe_sql(spec, 10)["count"]
    return int((await world.session.execute(text(sql))).scalar_one())


async def _probe_ids(world: SimpleNamespace, probe_id: str) -> set[str]:
    spec = _spec(probe_id)
    sql = ib.build_probe_sql(spec, 10)["sample"]
    values = (await world.session.execute(text(sql))).scalars().all()
    return {str(value) for value in values}


async def _count(world: SimpleNamespace, *, status: str = "POSTED", posted_transaction_id=None, count_id=None):
    count_id = count_id or uuid4()
    await world.session.execute(
        ct.inventory_count.insert().values(
            id=count_id,
            tenant_id=world.tenant,
            count_number=f"CNT-{uuid4().hex[:12].upper()}",
            count_type="MANUAL",
            status=status,
            count_date=date(2026, 10, 23),
            version=1,
            posted_transaction_id=posted_transaction_id,
        )
    )
    return count_id


async def _line(
    world: SimpleNamespace,
    count_id,
    *,
    item=None,
    ownership: str = "OWNED",
    snapshot: str = "10",
    counted: str | None = "7",
    line_number: int = 1,
):
    line_id = uuid4()
    await world.session.execute(
        ct.inventory_count_line.insert().values(
            id=line_id,
            tenant_id=world.tenant,
            inventory_count_id=count_id,
            line_number=line_number,
            item_id=item or world.item,
            location_id=world.location,
            inventory_status_id=world.status,
            ownership=ownership,
            uom_id=world.uom,
            snapshot_qty=Decimal(snapshot),
            counted_qty=None if counted is None else Decimal(counted),
            count_status="COUNTED" if counted is not None else "PENDING",
        )
    )
    return line_id


async def _txn(world: SimpleNamespace, *, transaction_type: str, source_doc_id, ledger_sequence: int):
    txn_id = uuid4()
    await world.session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, source_doc_type, "
            " source_doc_id, idempotency_key) "
            "VALUES (:id, :tenant_id, :transaction_type, :transaction_date, :ledger_sequence, "
            "'INVENTORY_COUNT', :source_doc_id, :idempotency_key)"
        ),
        {
            "id": txn_id,
            "tenant_id": world.tenant,
            "transaction_type": transaction_type,
            "transaction_date": date(2026, 10, 23),
            "ledger_sequence": ledger_sequence,
            "source_doc_id": source_doc_id,
            "idempotency_key": f"probe-{uuid4().hex}",
        },
    )
    return txn_id


async def test_cnt03_does_not_flag_on_hand_line_with_separate_in_transit_balance(world) -> None:
    """A count line at a position that also holds IN_TRANSIT stock is ON_HAND-derived and valid."""
    await seed_balance(
        world.session, tenant_id=world.tenant, item_id=world.item, location_id=world.location,
        status_id=world.status, qty="10", value="40", qty_class="ON_HAND",
    )
    await seed_balance(
        world.session, tenant_id=world.tenant, item_id=world.item, location_id=world.location,
        status_id=world.status, qty="4", value="16", qty_class="IN_TRANSIT",
    )
    await world.session.flush()
    count_id = await _count(world, status="OPEN")
    await _line(world, count_id, item=world.item, snapshot="10", counted=None)
    assert await _probe_count(world, "CNT-03") == 0


async def test_cnt03_flags_line_at_in_transit_only_position(world) -> None:
    """A non-zero snapshot at a position that only exists as IN_TRANSIT is the M-17 broken state."""
    await seed_balance(
        world.session, tenant_id=world.tenant, item_id=world.item, location_id=world.location,
        status_id=world.status, qty="10", value="40", qty_class="ON_HAND",
    )
    await seed_balance(
        world.session, tenant_id=world.tenant, item_id=world.item, location_id=world.location,
        status_id=world.status, qty="4", value="16", qty_class="IN_TRANSIT",
    )
    await seed_balance(
        world.session, tenant_id=world.tenant, item_id=world.item2, location_id=world.location,
        status_id=world.status, qty="4", value="16", qty_class="IN_TRANSIT",
    )
    await world.session.flush()
    count_id = await _count(world, status="OPEN")
    await _line(world, count_id, item=world.item, snapshot="10", counted=None, line_number=1)
    bad_line = await _line(world, count_id, item=world.item2, snapshot="4", counted=None, line_number=2)
    assert await _probe_count(world, "CNT-03") == 1
    assert await _probe_ids(world, "CNT-03") == {str(bad_line)}


async def test_cnt04_valid_posted_shapes_not_flagged(world) -> None:
    """T-20 (owned), T-23 (consigned-only), mixed T-20+T-23 source link, and zero-variance NULL txn."""
    # (a) owned non-zero variance, T-20 as posted_transaction_id.
    owned = uuid4()
    owned_txn = await _txn(world, transaction_type="T-20", source_doc_id=owned, ledger_sequence=1)
    await _count(world, count_id=owned, posted_transaction_id=owned_txn)
    await _line(world, owned, ownership="OWNED", snapshot="10", counted="7")

    # (b) consigned-only non-zero variance, T-23 as posted_transaction_id (D-15 valid).
    consigned_only = uuid4()
    consigned_txn = await _txn(
        world, transaction_type="T-23", source_doc_id=consigned_only, ledger_sequence=2
    )
    await _count(world, count_id=consigned_only, posted_transaction_id=consigned_txn)
    await _line(world, consigned_only, ownership="CONSIGNED", snapshot="2", counted="1")

    # (c) zero-variance POSTED count with NULL txn.
    zero = await _count(world)
    await _line(world, zero, ownership="OWNED", snapshot="10", counted="10")

    # (d) mixed count: T-20 primary link, T-23 linked by source_doc (INVENTORY_COUNT / count id).
    mixed = uuid4()
    mixed_t20 = await _txn(world, transaction_type="T-20", source_doc_id=mixed, ledger_sequence=3)
    await _txn(world, transaction_type="T-23", source_doc_id=mixed, ledger_sequence=4)
    await _count(world, count_id=mixed, posted_transaction_id=mixed_t20)
    await _line(world, mixed, ownership="OWNED", snapshot="10", counted="7", line_number=1)
    await _line(world, mixed, ownership="CONSIGNED", snapshot="2", counted="1", line_number=2)

    assert await _probe_count(world, "CNT-04") == 0


async def test_cnt04_flags_missing_required_transactions(world) -> None:
    """Owned needs posted->T-20; consigned needs a T-23 (posted link or count source doc)."""
    # owned non-zero, no transaction at all.
    owned_missing = await _count(world)
    await _line(world, owned_missing, ownership="OWNED", snapshot="10", counted="7")

    # owned non-zero, T-20 exists by source doc but posted_transaction_id is NULL (link missing).
    owned_unlinked = await _count(world)
    await _line(world, owned_unlinked, ownership="OWNED", snapshot="10", counted="7")
    await _txn(world, transaction_type="T-20", source_doc_id=owned_unlinked, ledger_sequence=1)

    # consigned non-zero, only a T-20 posted (no T-23) -> D-15 violation.
    consigned_wrong = uuid4()
    wrong_txn = await _txn(
        world, transaction_type="T-20", source_doc_id=consigned_wrong, ledger_sequence=2
    )
    await _count(world, count_id=consigned_wrong, posted_transaction_id=wrong_txn)
    await _line(world, consigned_wrong, ownership="CONSIGNED", snapshot="2", counted="1")

    # consigned non-zero, no transaction at all.
    consigned_missing = await _count(world)
    await _line(world, consigned_missing, ownership="CONSIGNED", snapshot="2", counted="1")

    assert await _probe_count(world, "CNT-04") == 4
    assert await _probe_ids(world, "CNT-04") == {
        str(owned_missing), str(owned_unlinked), str(consigned_wrong), str(consigned_missing)
    }
