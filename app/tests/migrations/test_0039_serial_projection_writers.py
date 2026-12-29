"""Tests for migration 0039: serial projection trigger writers (M-18 / C-08).

Static chain/manifest checks; fresh-head trigger behaviour driven by raw ledger inserts (bins,
T-10 IN_TRANSIT at the D-02 holder, T-11 destination + bin_to, negative-adjustment removal); dirty
0038->0039->0038 downgrade/re-upgrade restoring the 0013 trigger bodies. No table/FK/check/index
changes (catalog counts unchanged).
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    run_alembic,
    seed_core,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0039_serial_projection_writers.py"
HEAD_REVISION = "0039_serial_projection_writers"
PRIOR_REVISION = "0038_import_batch_links"
NEXT_REVISION = "0040_phase3_closure"
FINAL_HEAD = "0045_defaults_approval_rounds"
OLD_FUNCTIONS = ("sync_serial_from_ledger", "sync_serial_from_commitment", "release_serial_from_commitment")


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0039_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- static tests


def test_0039_revises_0038_and_is_registered() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    position = result.revisions.index(HEAD_REVISION)
    assert result.revisions[position - 1] == PRIOR_REVISION
    assert result.revisions[position + 1] == NEXT_REVISION
    assert result.revisions[-1] == FINAL_HEAD

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M23 | `{HEAD_REVISION}` |" in data_model

    migration = _load_migration()
    assert migration.revision == HEAD_REVISION and migration.down_revision == PRIOR_REVISION
    for name in OLD_FUNCTIONS:
        new_sql = getattr(migration, f"NEW_{name.upper()}")
        old_sql = getattr(migration, f"OLD_{name.upper()}")
        assert new_sql.startswith(f"CREATE OR REPLACE FUNCTION traceability.{name}() RETURNS trigger")
        assert old_sql.startswith(f"CREATE OR REPLACE FUNCTION traceability.{name}() RETURNS trigger")
        assert new_sql.endswith("END $$;") and old_sql.endswith("END $$;")
    assert "current_bin_id" in migration.NEW_SYNC_SERIAL_FROM_LEDGER
    assert "current_bin_id" not in migration.OLD_SYNC_SERIAL_FROM_LEDGER
    assert "'IN_TRANSIT'" in migration.NEW_SYNC_SERIAL_FROM_LEDGER
    assert "'IN_TRANSIT'" not in migration.OLD_SYNC_SERIAL_FROM_LEDGER
    assert "identity.state = 'COMMITTED'" in migration.NEW_RELEASE_SERIAL_FROM_COMMITMENT
    assert "identity.state = 'COMMITTED'" not in migration.OLD_RELEASE_SERIAL_FROM_COMMITMENT


def test_serial_enum_and_metadata_are_unchanged() -> None:
    """0039 only replaces trigger bodies: no new SERIAL_EVENTS/STATES, no metadata change."""
    from app.modules.traceability_numbered import tables as numbered

    assert numbered.SERIAL_EVENTS == (
        "RECEIVED", "MOVED", "COMMITTED", "RELEASED", "FULFILLED", "RETURNED", "ADJUSTED", "SCRAPPED"
    )
    assert tuple(numbered.SERIAL_STATES) == (
        "AVAILABLE", "COMMITTED", "IN_TRANSIT", "FULFILLED", "RETURNED", "SCRAPPED", "UNKNOWN"
    )
    history = numbered.metadata.tables["traceability.serial_number_history"]
    checks = {c.name for c in history.constraints if c.__class__.__name__ == "CheckConstraint"}
    assert "ck_serial_number_history_ck_history_event" in checks
    serial = numbered.metadata.tables["traceability.serial_number"]
    assert {"current_bin_id", "current_location_id", "current_status_id", "last_transaction_id"} <= set(serial.c.keys())


# --------------------------------------------------------------------------- raw trigger drivers


async def _function_sources(conn: Any) -> dict[str, str]:
    rows = await conn.fetch(
        "SELECT p.proname, p.prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'traceability' AND p.proname = ANY($1::text[])",
        list(OLD_FUNCTIONS),
    )
    return {row["proname"]: row["prosrc"] for row in rows}


async def _add_location(conn: Any, tenant_id: uuid.UUID, code: str) -> uuid.UUID:
    location_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.location (id, tenant_id, code, name, location_type, is_bins_enabled, "
        "is_statuses_enabled, is_consignment_allowed, allow_commit_from_non_available, timezone, is_unallocated, is_inactive) "
        "VALUES ($1, $2, $3, $3, 'WAREHOUSE', false, false, false, false, 'UTC', false, false)",
        location_id, tenant_id, code,
    )
    return location_id


async def _add_bin(conn: Any, tenant_id: uuid.UUID, location_id: uuid.UUID, code: str) -> uuid.UUID:
    bin_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.bin (id, tenant_id, location_id, code, name, bin_type) "
        "VALUES ($1, $2, $3, $4, $4, 'STORAGE')",
        bin_id, tenant_id, location_id, code,
    )
    return bin_id


async def _add_serial(conn: Any, tenant_id: uuid.UUID, item_id: uuid.UUID, number: str) -> uuid.UUID:
    serial_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.serial_number (id, tenant_id, item_id, serial_number, state, ownership) "
        "VALUES ($1, $2, $3, $4, 'UNKNOWN', 'OWNED')",
        serial_id, tenant_id, item_id, number,
    )
    return serial_id


async def _insert_detail(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    core: dict[str, uuid.UUID],
    serial_id: uuid.UUID,
    qty: int,
    location_id: uuid.UUID,
    qty_class: str,
    movement_type: str,
    bin_id: uuid.UUID | None = None,
    sequence: int,
) -> tuple[uuid.UUID, uuid.UUID]:
    txn_id, line_id = uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction "
        "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, total_qty_base, total_value_base) "
        "VALUES ($1, $2, 'T-01', DATE '2028-02-15', $3, $4, 0)",
        txn_id, tenant_id, sequence, qty,
    )
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction_line "
        "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, inventory_status_id, "
        " ownership, qty_class, qty_uom, conversion_factor, qty_base, value_base, value_txn, movement_type, "
        " movement_direction, cost_estimated, transaction_date) "
        "VALUES ($1, $2, $3, 1, $4, $5, $6, 'OWNED', $7, 1, 1, $8, 0, 0, $9, $10, false, DATE '2028-02-15')",
        line_id, tenant_id, txn_id, core["item_id"], location_id, core["status_id"], qty_class, qty,
        movement_type, "IN" if qty > 0 else "OUT",
    )
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction_detail "
        "(id, tenant_id, inventory_transaction_line_id, inventory_transaction_id, transaction_date, "
        " inventory_status_id, ownership, qty_base, bin_id, serial_id) "
        "VALUES ($1, $2, $3, $4, DATE '2028-02-15', $5, 'OWNED', $6, $7, $8)",
        uuid.uuid4(), tenant_id, line_id, txn_id, core["status_id"], qty, bin_id, serial_id,
    )
    return txn_id, line_id


async def _serial_state(conn: Any, serial_id: uuid.UUID) -> dict[str, Any]:
    row = await conn.fetchrow(
        "SELECT state, current_location_id, current_bin_id, current_status_id, ownership, last_transaction_id "
        "FROM traceability.serial_number WHERE id = $1",
        serial_id,
    )
    return dict(row)


async def _last_history(conn: Any, serial_id: uuid.UUID) -> dict[str, Any]:
    row = await conn.fetchrow(
        "SELECT event, from_location_id, from_bin_id, from_status_id, to_location_id, to_bin_id, to_status_id, "
        "       ownership, inventory_transaction_id, inventory_transaction_line_id, occurred_at "
        "FROM traceability.serial_number_history WHERE serial_id = $1 "
        "ORDER BY occurred_at DESC, id DESC LIMIT 1",
        serial_id,
    )
    return dict(row)


# --------------------------------------------------------------------------- fresh head DB


@pytest.mark.integration
async def test_fresh_head_installs_serial_writers_with_bins_intransit_and_removal() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0039_fresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        sources = await _function_sources(conn)
        assert set(sources) == set(OLD_FUNCTIONS)
        assert "current_bin_id" in sources["sync_serial_from_ledger"]
        assert "IN_TRANSIT" in sources["sync_serial_from_ledger"]

        core = await seed_core(conn)
        tenant = SYSTEM_TENANT_ID
        dest = await _add_location(conn, tenant, f"P39-DEST-{uuid.uuid4().hex[:5]}")
        source = core["location_id"]
        bin_from = await _add_bin(conn, tenant, source, f"P39-BF-{uuid.uuid4().hex[:5]}")
        bin_to = await _add_bin(conn, tenant, dest, f"P39-BT-{uuid.uuid4().hex[:5]}")
        serial_id = await _add_serial(conn, tenant, core["item_id"], f"P39-SN-{uuid.uuid4().hex[:6]}")

        results = []
        # 1. Receipt at source bin -> AVAILABLE, current_bin set, history to_bin set.
        await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=serial_id, qty=1, location_id=source,
            qty_class="ON_HAND", movement_type="RECEIPT", bin_id=bin_from, sequence=1,
        )
        state = await _serial_state(conn, serial_id)
        assert state["state"] == "AVAILABLE" and state["current_location_id"] == source
        assert state["current_bin_id"] == bin_from and state["current_status_id"] == core["status_id"]
        history = await _last_history(conn, serial_id)
        assert history["event"] == "RECEIVED" and history["to_bin_id"] == bin_from
        assert history["from_bin_id"] is None
        results.append("receipt")

        # 2. T-10 fulfilment pair: source on-hand out then IN_TRANSIT in at the holder (dest).
        await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=serial_id, qty=-1, location_id=source,
            qty_class="ON_HAND", movement_type="TO_FULFILLMENT", bin_id=bin_from, sequence=2,
        )
        await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=serial_id, qty=1, location_id=dest,
            qty_class="IN_TRANSIT", movement_type="TO_FULFILLMENT", sequence=4,
        )
        state = await _serial_state(conn, serial_id)
        assert state["state"] == "IN_TRANSIT" and state["current_location_id"] == dest
        assert state["current_bin_id"] is None
        history = await _last_history(conn, serial_id)
        assert history["event"] == "MOVED" and history["to_location_id"] == dest and history["to_bin_id"] is None
        results.append("in_transit")

        # 3. T-11 receive pair: IN_TRANSIT out then destination on-hand in at bin_to.
        await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=serial_id, qty=-1, location_id=dest,
            qty_class="IN_TRANSIT", movement_type="TO_RECEIPT", sequence=5,
        )
        await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=serial_id, qty=1, location_id=dest,
            qty_class="ON_HAND", movement_type="TO_RECEIPT", bin_id=bin_to, sequence=7,
        )
        state = await _serial_state(conn, serial_id)
        assert state["state"] == "AVAILABLE" and state["current_location_id"] == dest
        assert state["current_bin_id"] == bin_to
        history = await _last_history(conn, serial_id)
        assert history["event"] == "MOVED" and history["to_bin_id"] == bin_to
        results.append("received")

        # 4. Negative adjustment: removal -> SCRAPPED, position/bin/status cleared, to_* NULL.
        removed_line_txn, _ = await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=serial_id, qty=-1, location_id=dest,
            qty_class="ON_HAND", movement_type="ADJUSTMENT", bin_id=bin_to, sequence=8,
        )
        state = await _serial_state(conn, serial_id)
        assert state["state"] == "SCRAPPED"
        assert state["current_location_id"] is None and state["current_bin_id"] is None
        assert state["current_status_id"] is None
        history = await _last_history(conn, serial_id)
        assert history["event"] == "ADJUSTED"
        assert history["from_bin_id"] == bin_to and history["to_bin_id"] is None
        assert history["to_location_id"] is None and history["to_status_id"] is None
        assert history["inventory_transaction_id"] == removed_line_txn
        results.append("removed")
        assert results == ["receipt", "in_transit", "received", "removed"]
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


# --------------------------------------------------------------------------- dirty path ----


@pytest.mark.integration
async def test_dirty_0038_downgrade_restores_old_trigger_bodies_and_reupgrade() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0039_dirty")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        sources = await _function_sources(conn)
        assert "current_bin_id" not in sources["sync_serial_from_ledger"]
        assert "IN_TRANSIT" not in sources["sync_serial_from_ledger"]
        assert "identity.state = 'COMMITTED'" not in sources["release_serial_from_commitment"]

        core = await seed_core(conn)
        tenant = SYSTEM_TENANT_ID
        bin_id = await _add_bin(conn, tenant, core["location_id"], f"P39D-B-{uuid.uuid4().hex[:5]}")
        old_serial = await _add_serial(conn, tenant, core["item_id"], f"P39D-OLD-{uuid.uuid4().hex[:6]}")
        # 0038/0013 shape: the old trigger does not write current_bin_id or history bins.
        await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=old_serial, qty=1, location_id=core["location_id"],
            qty_class="ON_HAND", movement_type="RECEIPT", bin_id=bin_id, sequence=1,
        )
        state = await _serial_state(conn, old_serial)
        assert state["state"] == "AVAILABLE" and state["current_bin_id"] is None
        history = await _last_history(conn, old_serial)
        assert history["event"] == "RECEIVED" and history["to_bin_id"] is None

        # Re-upgrade restores the 0039 writers (bins written).
        ok = run_alembic(url, "upgrade", "head")
        assert ok.returncode == 0, ok.stdout + ok.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        sources = await _function_sources(conn)
        assert "current_bin_id" in sources["sync_serial_from_ledger"]
        new_serial = await _add_serial(conn, tenant, core["item_id"], f"P39D-NEW-{uuid.uuid4().hex[:6]}")
        await _insert_detail(
            conn, tenant_id=tenant, core=core, serial_id=new_serial, qty=1, location_id=core["location_id"],
            qty_class="ON_HAND", movement_type="RECEIPT", bin_id=bin_id, sequence=2,
        )
        state = await _serial_state(conn, new_serial)
        assert state["state"] == "AVAILABLE" and state["current_bin_id"] == bin_id
        assert (await _last_history(conn, new_serial))["to_bin_id"] == bin_id
        # Idempotent re-upgrade at head.
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        sources = await _function_sources(conn)
        assert "IN_TRANSIT" in sources["sync_serial_from_ledger"]
        assert len(sources) == 3
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
