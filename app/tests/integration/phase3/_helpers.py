"""Disposable-Postgres helpers for the Phase 3 check-runner integration tests.

Creates a throwaway database on the server named by ``PHASE3_CHECKS_TEST_DSN`` / ``TEST_DATABASE_URL`` /
``DATABASE_URL``, upgrades it to the repo head, and seeds one realistic, internally consistent tenant
fixture used to prove the runner has no false positives and detects targeted corruptions.

Never point these tests at production: the database is created and dropped by the test module.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg

from app.tests.utils.migration_lock import serialized_migrations
from app.tests.utils.phase2_fixtures import seed_core

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "phase3_checks.py"

DSN_ENV_NAMES = ("PHASE3_CHECKS_TEST_DSN", "TEST_DATABASE_URL", "DATABASE_URL")


# --------------------------------------------------------------------------- DSN / temp DB
def normalise_dsn(raw: str) -> str:
    dsn = (raw or "").strip()
    for prefix in (
        "postgresql+asyncpg://",
        "postgresql+psycopg://",
        "postgresql+psycopg2://",
        "postgres+asyncpg://",
    ):
        if dsn.startswith(prefix):
            return "postgresql://" + dsn[len(prefix) :]
    if dsn.startswith("postgres://"):
        return "postgresql://" + dsn[len("postgres://") :]
    return dsn


def resolve_test_dsn() -> str | None:
    for name in DSN_ENV_NAMES:
        value = os.environ.get(name)
        if value and value.strip():
            return normalise_dsn(value)
    return None


def with_database(dsn: str, database: str) -> str:
    parts = urlsplit(normalise_dsn(dsn))
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


def admin_dsn(dsn: str) -> str:
    return with_database(dsn, "postgres")


async def create_temp_db(base_dsn: str, prefix: str = "inv_p3_gates") -> tuple[str, str]:
    import pytest

    db_name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    temp_dsn = with_database(base_dsn, db_name)
    try:
        admin = await asyncpg.connect(admin_dsn(base_dsn))
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"Postgres unavailable; Phase 3 runner DB tests skipped ({exc})")
    try:
        await admin.execute(f'CREATE DATABASE "{db_name}"')
    except asyncpg.PostgresError as exc:
        pytest.skip(f"Postgres role cannot CREATE DATABASE; Phase 3 runner DB tests skipped ({exc})")
    finally:
        await admin.close()
    return db_name, temp_dsn


async def drop_temp_db(base_dsn: str, db_name: str) -> None:
    try:
        admin = await asyncpg.connect(admin_dsn(base_dsn))
    except (OSError, asyncpg.PostgresError):
        return
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await admin.close()


def run_alembic(dsn: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = dsn
    env.pop("DATABASE_URL", None)
    with serialized_migrations():
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )


def run_tool(dsn: str, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    """Run the phase3_checks CLI as a separate process against the migrated disposable DB."""
    return subprocess.run(
        [sys.executable, str(TOOL), "--dsn", dsn, *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# --------------------------------------------------------------------------- seed helpers
async def _insert(conn: Any, table: str, values: dict[str, Any]) -> None:
    columns = list(values)
    placeholders = ", ".join(f"${index + 1}" for index in range(len(columns)))
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
    await conn.execute(sql, *[values[column] for column in columns])


async def _insert_many(conn: Any, table: str, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        await _insert(conn, table, row)


def _line(
    *,
    tenant_id: uuid.UUID,
    txn_id: uuid.UUID,
    line_number: int,
    item_id: uuid.UUID,
    location_id: uuid.UUID,
    status_id: uuid.UUID,
    uom_id: uuid.UUID,
    qty_class: str,
    qty: Any,
    value: Any,
    movement_type: str,
    lot_id: uuid.UUID | None = None,
    serial_id: uuid.UUID | None = None,
    source_line_ref: str | None = None,
    transaction_date: date = date(2028, 2, 15),
) -> dict[str, Any]:
    lines = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "inventory_transaction_id": txn_id,
        "line_number": line_number,
        "item_id": item_id,
        "location_id": location_id,
        "inventory_status_id": status_id,
        "ownership": "OWNED",
        "qty_class": qty_class,
        "lot_id": lot_id,
        "serial_id": serial_id,
        "uom_id": uom_id,
        "qty_uom": qty,
        "conversion_factor": 1,
        "qty_base": qty,
        "value_base": value,
        "value_txn": value,
        "movement_type": movement_type,
        "movement_direction": "IN",
        "source_line_ref": source_line_ref,
        "transaction_date": transaction_date,
    }
    return lines


def _detail(
    *,
    tenant_id: uuid.UUID,
    line_id: uuid.UUID,
    txn_id: uuid.UUID,
    status_id: uuid.UUID,
    qty: Any,
    value: Any = 0,
    bin_id: uuid.UUID | None = None,
    lot_id: uuid.UUID | None = None,
    serial_id: uuid.UUID | None = None,
    transaction_date: date = date(2028, 2, 15),
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "inventory_transaction_line_id": line_id,
        "inventory_transaction_id": txn_id,
        "transaction_date": transaction_date,
        "bin_id": bin_id,
        "lot_id": lot_id,
        "serial_id": serial_id,
        "inventory_status_id": status_id,
        "ownership": "OWNED",
        "qty_base": qty,
        "value_base": value,
    }


async def _insert_txn(conn: Any, *, tenant_id: uuid.UUID, txn_id: uuid.UUID, **values: Any) -> None:
    row = {
        "id": txn_id,
        "tenant_id": tenant_id,
        "currency_code": "USD",
        "exchange_rate": 1,
        "is_backdated": False,
        "period_shifted": False,
        "backdated_original_date": None,
        "memo": None,
    }
    row.update(values)
    await _insert(conn, "inventory_ledger.inventory_transaction", row)


async def seed_clean_fixture(conn: Any, prefix: str = "P3G") -> dict[str, Any]:
    """Seed one internally consistent tenant fixture covering the C-01..C-17 gate families.

    It intentionally includes shapes that must NOT be gated or that exercise policy:
      * a pre-cutover legacy C-02b row is NOT needed here (all detail values are allocated),
      * an IN_TRANSIT detail carrying a bin_id but no bin row (C-04 must exclude IN_TRANSIT),
      * an unbinned ON_HAND remainder (C-04 report-only),
      * lot balance qty_on_hand = 13 with expiry read from the lot master (C-05; the retired
        qty_committed/expiry_date columns do not exist since 0040),
      * a COMPLETE-mode backordered commitment where qty_committed > qty_on_hand (C-06 policy report),
      * a zero-variance POSTED count with NULL transaction (D-05 legitimate),
      * a zero-variance... plus a real T-20 count with a linked transaction,
      * a real IMPORT adjustment/row/batch transaction chain,
      * a DAP transfer order with one in-transit line and its T-10 legs/stage link.
    """
    suffix = uuid.uuid4().hex[:8].upper()
    tenant_id = uuid.uuid4()
    await _insert(
        conn,
        "platform.tenant",
        {
            "id": tenant_id,
            "tenant_id": tenant_id,
            "code": f"{prefix}-{suffix}",
            "name": f"Phase 3 gates fixture {suffix}",
            "base_currency_code": "USD",
            "status": "ACTIVE",
        },
    )
    core1 = await seed_core(conn, tenant_id)
    core2 = await seed_core(conn, tenant_id)
    core3 = await seed_core(conn, tenant_id)
    item1 = core1["item_id"]
    item2 = core2["item_id"]
    item3 = core3["item_id"]
    loc1 = core1["location_id"]
    loc2 = core2["location_id"]
    status = core1["status_id"]
    uom = core1["uom_id"]
    item_type = core1["item_type_id"]

    # loc2 comes from the second seed_core call; it is a distinct location (needed for TO from <> to).
    bin1, bin2 = uuid.uuid4(), uuid.uuid4()
    await _insert_many(
        conn,
        "traceability.bin",
        [
            {
                "id": bin1,
                "tenant_id": tenant_id,
                "location_id": loc1,
                "code": f"B1-{suffix}",
                "name": f"Bin 1 {suffix}",
                "bin_type": "STORAGE",
            },
            {
                "id": bin2,
                "tenant_id": tenant_id,
                "location_id": loc1,
                "code": f"B2-{suffix}",
                "name": f"Bin 2 {suffix}",
                "bin_type": "STORAGE",
            },
        ],
    )
    lot_id, serial_id = uuid.uuid4(), uuid.uuid4()
    await _insert(
        conn,
        "traceability.lot",
        {
            "id": lot_id,
            "tenant_id": tenant_id,
            "item_id": item1,
            "lot_number": f"LOT-{suffix}",
            "expiry_date": date(2028, 12, 31),
        },
    )
    await _insert(
        conn,
        "traceability.serial_number",
        {
            "id": serial_id,
            "tenant_id": tenant_id,
            "item_id": item1,
            "serial_number": f"SN-{suffix}",
            "state": "AVAILABLE",
            "current_location_id": loc1,
            "current_bin_id": bin2,
            "current_status_id": status,
            "ownership": "OWNED",
        },
    )

    # Auto monthly fiscal period for the fixture dates (repo-default calendar extension, C-20).
    period_id = uuid.uuid4()
    await _insert(
        conn,
        "platform.fiscal_period",
        {
            "id": period_id,
            "tenant_id": tenant_id,
            "period_key": "AUTO-2028-02",
            "start_date": date(2028, 2, 1),
            "end_date": date(2028, 2, 29),
            "status": "OPEN",
        },
    )

    # ------------------------------------------------------------------ T1: receipt (item1, lot1)
    t1 = uuid.uuid4()
    await _insert_txn(
        conn,
        tenant_id=tenant_id,
        txn_id=t1,
        fiscal_period_id=period_id,
        transaction_type="T-01",
        transaction_date=date(2028, 2, 15),
        ledger_sequence=1,
        total_qty_base=13,
        total_value_base=130,
        source_doc_type=None,
        source_doc_id=None,
        import_batch_id=None,
    )
    t1_lines = [
        _line(tenant_id=tenant_id, txn_id=t1, line_number=1, item_id=item1, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=6, value=60, movement_type="RECEIPT", lot_id=lot_id),
        _line(tenant_id=tenant_id, txn_id=t1, line_number=2, item_id=item1, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=4, value=40, movement_type="RECEIPT", lot_id=lot_id),
        _line(tenant_id=tenant_id, txn_id=t1, line_number=3, item_id=item1, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=2, value=20, movement_type="RECEIPT", lot_id=lot_id),
        _line(tenant_id=tenant_id, txn_id=t1, line_number=4, item_id=item1, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=1, value=10, movement_type="RECEIPT", lot_id=lot_id, serial_id=serial_id),
    ]
    await _insert_many(conn, "inventory_ledger.inventory_transaction_line", t1_lines)
    # Costed receipt shape: line has value, detail value is 0 (C-02b report-only gap).
    await _insert_many(
        conn,
        "inventory_ledger.inventory_transaction_detail",
        [
            _detail(tenant_id=tenant_id, line_id=t1_lines[0]["id"], txn_id=t1, status_id=status, qty=6, value=60, bin_id=bin1, lot_id=lot_id),
            _detail(tenant_id=tenant_id, line_id=t1_lines[1]["id"], txn_id=t1, status_id=status, qty=4, value=40, bin_id=bin2, lot_id=lot_id),
            _detail(tenant_id=tenant_id, line_id=t1_lines[2]["id"], txn_id=t1, status_id=status, qty=2, value=20, bin_id=None, lot_id=lot_id),
            _detail(tenant_id=tenant_id, line_id=t1_lines[3]["id"], txn_id=t1, status_id=status, qty=1, value=10, bin_id=bin2, lot_id=lot_id, serial_id=serial_id),
        ],
    )
    # Serial projection (C-08): latest positioning event is the T-1 receipt at loc1/bin2/status.
    await _insert(
        conn,
        "traceability.serial_number_history",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "serial_id": serial_id,
            "inventory_transaction_id": t1,
            "inventory_transaction_line_id": t1_lines[3]["id"],
            "event": "RECEIVED",
            "to_location_id": loc1,
            "to_bin_id": bin2,
            "to_status_id": status,
            "ownership": "OWNED",
            "occurred_at": datetime.now(UTC),
        },
    )

    # ------------------------------------------------------------------ TO + T2: DAP in-transit
    to_id, to_line_id, transit_id, stage_link_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _insert(
        conn,
        "inventory_ledger.transfer_order",
        {
            "id": to_id,
            "tenant_id": tenant_id,
            "document_number": f"TO-CLEAN-{suffix}",
            "status": "FULFILLED",
            "transaction_date": date(2028, 2, 16),
            "from_location_id": loc1,
            "to_location_id": loc2,
            "fulfilment_status": "FULFILLED",
            "receipt_status": "PENDING",
            "in_transit_ownership": "DAP",
        },
    )
    await _insert(
        conn,
        "inventory_ledger.transfer_order_line",
        {
            "id": to_line_id,
            "tenant_id": tenant_id,
            "transfer_order_id": to_id,
            "line_number": 1,
            "item_id": item1,
            "qty_requested": 3,
            "qty_fulfilled": 3,
            "qty_in_transit": 3,
            "qty_received": 0,
            "qty_closed": 0,
            "lot_id": lot_id,
            "bin_from_id": bin1,
            "is_closed": False,
        },
    )
    t2 = uuid.uuid4()
    await _insert_txn(
        conn,
        tenant_id=tenant_id,
        txn_id=t2,
        fiscal_period_id=period_id,
        transaction_type="T-10",
        transaction_date=date(2028, 2, 16),
        ledger_sequence=2,
        total_qty_base=0,
        total_value_base=0,
        source_doc_type="TRANSFER_ORDER",
        source_doc_id=to_id,
        import_batch_id=None,
    )
    t2_lines = [
        _line(tenant_id=tenant_id, txn_id=t2, line_number=1, item_id=item1, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=-3, value=-30, movement_type="TO_FULFILLMENT", lot_id=lot_id, source_line_ref="1", transaction_date=date(2028, 2, 16)),
        _line(tenant_id=tenant_id, txn_id=t2, line_number=2, item_id=item1, location_id=loc1, status_id=status, uom_id=uom, qty_class="IN_TRANSIT", qty=3, value=30, movement_type="TO_FULFILLMENT", lot_id=lot_id, source_line_ref="1", transaction_date=date(2028, 2, 16)),
    ]
    await _insert_many(conn, "inventory_ledger.inventory_transaction_line", t2_lines)
    await _insert_many(
        conn,
        "inventory_ledger.inventory_transaction_detail",
        [
            _detail(tenant_id=tenant_id, line_id=t2_lines[0]["id"], txn_id=t2, status_id=status, qty=-3, value=-30, bin_id=bin1, lot_id=lot_id, transaction_date=date(2028, 2, 16)),
            # Synthetic edge: an IN_TRANSIT detail carries bin_id (no bin row exists for it). C-04
            # must filter to ON_HAND truth and must not treat this as an expected bin movement.
            _detail(tenant_id=tenant_id, line_id=t2_lines[1]["id"], txn_id=t2, status_id=status, qty=3, value=30, bin_id=bin1, lot_id=lot_id, transaction_date=date(2028, 2, 16)),
        ],
    )
    await _insert(
        conn,
        "inventory_ledger.inventory_in_transit",
        {
            "id": transit_id,
            "tenant_id": tenant_id,
            "transfer_order_line_id": to_line_id,
            "item_id": item1,
            "from_location_id": loc1,
            "to_location_id": loc2,
            "qty_in_transit": 3,
            "value_base": 30,
            "status": "IN_TRANSIT",
            "in_transit_ownership": "DAP",
            "holder_location_id": loc1,
        },
    )
    await _insert(
        conn,
        "inventory_ledger.transfer_order_stage_link",
        {
            "id": stage_link_id,
            "tenant_id": tenant_id,
            "transfer_order_id": to_id,
            "transfer_order_line_id": to_line_id,
            "line_number": 1,
            "role": "FULFILL",
            "inventory_transaction_id": t2,
            "qty": 3,
            "source_doc_type": "TRANSFER_ORDER",
            "source_doc_id": to_id,
            "source_line_ref": "1",
        },
    )

    # ------------------------------------------------------------------ T3: item2 receipt + commitments
    t3 = uuid.uuid4()
    await _insert_txn(
        conn,
        tenant_id=tenant_id,
        txn_id=t3,
        fiscal_period_id=period_id,
        transaction_type="T-01",
        transaction_date=date(2028, 2, 17),
        ledger_sequence=3,
        total_qty_base=10,
        total_value_base=100,
        source_doc_type=None,
        source_doc_id=None,
        import_batch_id=None,
    )
    t3_line = _line(tenant_id=tenant_id, txn_id=t3, line_number=1, item_id=item2, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=10, value=100, movement_type="RECEIPT")
    await _insert(conn, "inventory_ledger.inventory_transaction_line", t3_line)
    await _insert(conn, "inventory_ledger.inventory_transaction_detail", _detail(tenant_id=tenant_id, line_id=t3_line["id"], txn_id=t3, status_id=status, qty=10, value=100))
    commitments = []
    for index, (qty, fulfilled, backordered, state) in enumerate(
        [(4, 0, 0, "ACTIVE"), (3, 1, 0, "PARTIALLY_FULFILLED"), (2, 2, 0, "FULFILLED"), (5, 0, 5, "ACTIVE")]
    ):
        commitments.append(
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant_id,
                "source_type": "OTHER",
                "source_line_ref": f"SO-{index + 1}-{suffix}",
                "item_id": item2,
                "location_id": loc1,
                "inventory_status_id": status,
                "ownership": "OWNED",
                "qty_committed": qty,
                "qty_fulfilled": fulfilled,
                "qty_backordered": backordered,
                "status": state,
            }
        )
    await _insert_many(conn, "inventory_ledger.inventory_commitment", commitments)

    # ------------------------------------------------------------------ T4: import adjustment chain
    batch_id, row_id, adj_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _insert(
        conn,
        "inventory_ledger.import_batch",
        {
            "id": batch_id,
            "tenant_id": tenant_id,
            "import_type": "ADJUSTMENT",
            "status": "POSTED",
            "row_count": 1,
            "success_count": 1,
            "error_count": 0,
            "idempotency_key": f"clean-import-{suffix}",
        },
    )
    t4 = uuid.uuid4()
    await _insert_txn(
        conn,
        tenant_id=tenant_id,
        txn_id=t4,
        fiscal_period_id=period_id,
        transaction_type="T-07",
        transaction_date=date(2028, 2, 18),
        ledger_sequence=4,
        total_qty_base=2,
        total_value_base=20,
        source_doc_type="INVENTORY_ADJUSTMENT",
        source_doc_id=adj_id,
        import_batch_id=batch_id,
    )
    await _insert(
        conn,
        "inventory_ledger.import_batch_row",
        {
            "id": row_id,
            "tenant_id": tenant_id,
            "import_batch_id": batch_id,
            "row_number": 1,
            "status": "POSTED",
            "entity_type": "INVENTORY_ADJUSTMENT",
            "entity_id": adj_id,
            "inventory_transaction_id": t4,
        },
    )
    await _insert(
        conn,
        "inventory_ledger.inventory_adjustment",
        {
            "id": adj_id,
            "tenant_id": tenant_id,
            "document_number": f"IMP-CLEAN-{suffix}",
            "status": "POSTED",
            "transaction_date": date(2028, 2, 18),
            "adjustment_source": "IMPORT",
            "posted_transaction_id": t4,
            "import_batch_id": batch_id,
            "import_batch_row_id": row_id,
        },
    )
    t4_line = _line(tenant_id=tenant_id, txn_id=t4, line_number=1, item_id=item3, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=2, value=20, movement_type="ADJUSTMENT", source_line_ref="1", transaction_date=date(2028, 2, 18))
    await _insert(conn, "inventory_ledger.inventory_transaction_line", t4_line)
    await _insert(conn, "inventory_ledger.inventory_transaction_detail", _detail(tenant_id=tenant_id, line_id=t4_line["id"], txn_id=t4, status_id=status, qty=2, value=20, transaction_date=date(2028, 2, 18)))

    # ------------------------------------------------------------------ T5 + counts (item3)
    count1_id, count2_id = uuid.uuid4(), uuid.uuid4()
    snapshot1_id, snapshot2_id = uuid.uuid4(), uuid.uuid4()
    count1_line_id, count2_line_id = uuid.uuid4(), uuid.uuid4()
    t5 = uuid.uuid4()
    await _insert(
        conn,
        "counts.inventory_count",
        {
            "id": count1_id,
            "tenant_id": tenant_id,
            "count_number": f"CNT-CLEAN-{suffix}-1",
            "count_type": "MANUAL",
            "status": "POSTED",
            "count_date": date(2028, 2, 19),
            "posted_transaction_id": t5,
        },
    )
    await _insert(
        conn,
        "counts.inventory_count_snapshot",
        {
            "id": snapshot1_id,
            "tenant_id": tenant_id,
            "inventory_count_id": count1_id,
            "item_id": item3,
            "location_id": loc1,
            "bin_id": None,
            "lot_id": None,
            "serial_id": None,
            "inventory_status_id": status,
            "ownership": "OWNED",
            "uom_id": uom,
            "qty_class": "ON_HAND",
            "snapshot_qty": 2,
        },
    )
    await _insert(
        conn,
        "counts.inventory_count_line",
        {
            "id": count1_line_id,
            "tenant_id": tenant_id,
            "inventory_count_id": count1_id,
            "line_number": 1,
            "item_id": item3,
            "location_id": loc1,
            "bin_id": None,
            "lot_id": None,
            "serial_id": None,
            "inventory_status_id": status,
            "ownership": "OWNED",
            "uom_id": uom,
            "snapshot_qty": 2,
            "counted_qty": 4,
            "count_status": "COUNTED",
        },
    )
    await _insert_txn(
        conn,
        tenant_id=tenant_id,
        txn_id=t5,
        fiscal_period_id=period_id,
        transaction_type="T-20",
        transaction_date=date(2028, 2, 19),
        ledger_sequence=5,
        total_qty_base=2,
        total_value_base=0,
        source_doc_type="INVENTORY_COUNT",
        source_doc_id=count1_id,
        import_batch_id=None,
    )
    t5_line = _line(tenant_id=tenant_id, txn_id=t5, line_number=1, item_id=item3, location_id=loc1, status_id=status, uom_id=uom, qty_class="ON_HAND", qty=2, value=0, movement_type="COUNT_VARIANCE", source_line_ref=str(count1_line_id), transaction_date=date(2028, 2, 19))
    await _insert(conn, "inventory_ledger.inventory_transaction_line", t5_line)
    await _insert(conn, "inventory_ledger.inventory_transaction_detail", _detail(tenant_id=tenant_id, line_id=t5_line["id"], txn_id=t5, status_id=status, qty=2, transaction_date=date(2028, 2, 19)))

    # Zero-variance POSTED count with NULL posted_transaction_id (D-05 legitimate).
    await _insert(
        conn,
        "counts.inventory_count",
        {
            "id": count2_id,
            "tenant_id": tenant_id,
            "count_number": f"CNT-CLEAN-{suffix}-2",
            "count_type": "MANUAL",
            "status": "POSTED",
            "count_date": date(2028, 2, 19),
            "posted_transaction_id": None,
        },
    )
    await _insert(
        conn,
        "counts.inventory_count_snapshot",
        {
            "id": snapshot2_id,
            "tenant_id": tenant_id,
            "inventory_count_id": count2_id,
            "item_id": item2,
            "location_id": loc1,
            "bin_id": None,
            "lot_id": None,
            "serial_id": None,
            "inventory_status_id": status,
            "ownership": "OWNED",
            "uom_id": uom,
            "qty_class": "ON_HAND",
            "snapshot_qty": 10,
        },
    )
    await _insert(
        conn,
        "counts.inventory_count_line",
        {
            "id": count2_line_id,
            "tenant_id": tenant_id,
            "inventory_count_id": count2_id,
            "line_number": 1,
            "item_id": item2,
            "location_id": loc1,
            "bin_id": None,
            "lot_id": None,
            "serial_id": None,
            "inventory_status_id": status,
            "ownership": "OWNED",
            "uom_id": uom,
            "snapshot_qty": 10,
            "counted_qty": 10,
            "count_status": "COUNTED",
        },
    )

    # C-07 allocation rows for the seeded commitments:
    #   c1 ACTIVE 4 -> allocated 4 (backordered 0)
    #   c2 PARTIALLY_FULFILLED (3 committed, 1 fulfilled -> outstanding 2) -> allocated 2
    #   c3 FULFILLED 2 -> historical allocation row released (active sum 0)
    #   c4 ACTIVE 5 COMPLETE -> no allocation (backordered 5)
    allocation_rows = [
        {"tenant_id": tenant_id, "commitment_id": commitments[0]["id"], "allocation_seq": 1,
         "qty": 4, "bin_id": None, "lot_id": None, "serial_id": None, "released_at": None},
        {"tenant_id": tenant_id, "commitment_id": commitments[1]["id"], "allocation_seq": 1,
         "qty": 2, "bin_id": None, "lot_id": None, "serial_id": None, "released_at": None},
        {"tenant_id": tenant_id, "commitment_id": commitments[2]["id"], "allocation_seq": 1,
         "qty": 2, "bin_id": None, "lot_id": None, "serial_id": None,
         "released_at": datetime.now(UTC)},
    ]
    await _insert_many(conn, "inventory_ledger.inventory_commitment_allocation", allocation_rows)

    # ------------------------------------------------------------------ balances / bins / lot
    balance_rows = [
        # item1: ON_HAND 9 (lot, no serial) + 1 (serial) + IN_TRANSIT 3 = lot 13.
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item1, "location_id": loc1, "inventory_status_id": status, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": lot_id, "serial_id": None, "qty_on_hand": 9, "qty_committed": 0, "qty_backordered": 0},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item1, "location_id": loc1, "inventory_status_id": status, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": lot_id, "serial_id": serial_id, "qty_on_hand": 1, "qty_committed": 0, "qty_backordered": 0},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item1, "location_id": loc1, "inventory_status_id": status, "ownership": "OWNED", "qty_class": "IN_TRANSIT", "lot_id": lot_id, "serial_id": None, "qty_on_hand": 3, "qty_committed": 0, "qty_backordered": 0},
        # item2: on hand 10, commitments outstanding 4 + 2 + 5 = 11, backordered 5 (COMPLETE mode).
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item2, "location_id": loc1, "inventory_status_id": status, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 10, "qty_committed": 11, "qty_backordered": 5},
        # item3: 2 (T4) + 2 (T5 count variance) = 4.
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item3, "location_id": loc1, "inventory_status_id": status, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 4, "qty_committed": 0, "qty_backordered": 0},
    ]
    await _insert_many(conn, "inventory_ledger.inventory_balance", balance_rows)
    # W1 / 0040: inventory_balance.value_base is the derived detail-truth value of physical units
    # (SUM(detail.value_base) per balance key). The fixture seeds detail truth directly, so align
    # the derived projection with it exactly as the posting writer would.
    await conn.execute(
        """
        UPDATE inventory_ledger.inventory_balance b
           SET value_base = t.value
          FROM (
              SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                     l.qty_class, d.lot_id, d.serial_id, SUM(d.value_base) AS value
                FROM inventory_ledger.inventory_transaction_detail d
                JOIN inventory_ledger.inventory_transaction_line l
                  ON l.tenant_id = d.tenant_id AND l.id = d.inventory_transaction_line_id
               WHERE l.tenant_id = $1 AND l.qty_base <> 0
               GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                        l.qty_class, d.lot_id, d.serial_id
          ) t
         WHERE b.tenant_id = t.tenant_id AND b.item_id = t.item_id
           AND b.location_id = t.location_id AND b.inventory_status_id = t.inventory_status_id
           AND b.ownership = t.ownership AND b.qty_class = t.qty_class
           AND b.lot_id IS NOT DISTINCT FROM t.lot_id
           AND b.serial_id IS NOT DISTINCT FROM t.serial_id
        """,
        tenant_id,
    )
    bin_rows = [
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item1, "location_id": loc1, "bin_id": bin1, "inventory_status_id": status, "ownership": "OWNED", "lot_id": lot_id, "serial_id": None, "qty_on_hand": 3},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item1, "location_id": loc1, "bin_id": bin2, "inventory_status_id": status, "ownership": "OWNED", "lot_id": lot_id, "serial_id": None, "qty_on_hand": 4},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item1, "location_id": loc1, "bin_id": bin2, "inventory_status_id": status, "ownership": "OWNED", "lot_id": lot_id, "serial_id": serial_id, "qty_on_hand": 1},
    ]
    await _insert_many(conn, "inventory_ledger.inventory_balance_bin", bin_rows)
    lot_balance_id = uuid.uuid4()
    await _insert(
        conn,
        "inventory_ledger.inventory_balance_lot",
        {
            "id": lot_balance_id,
            "tenant_id": tenant_id,
            "item_id": item1,
            "location_id": loc1,
            "lot_id": lot_id,
            "inventory_status_id": status,
            "ownership": "OWNED",
            "qty_on_hand": 13,
        },
    )

    return {
        "tenant_id": tenant_id,
        "suffix": suffix,
        "item1_id": item1,
        "item2_id": item2,
        "item3_id": item3,
        "item_type_id": item_type,
        "location1_id": loc1,
        "location2_id": loc2,
        "status_id": status,
        "uom_id": uom,
        "bin1_id": bin1,
        "bin2_id": bin2,
        "lot_id": lot_id,
        "serial_id": serial_id,
        "transactions": {"t1": t1, "t2": t2, "t3": t3, "t4": t4, "t5": t5},
        "period_id": period_id,
        "transfer_order_id": to_id,
        "transfer_order_line_id": to_line_id,
        "inventory_in_transit_id": transit_id,
        "stage_link_id": stage_link_id,
        "import_batch_id": batch_id,
        "import_row_id": row_id,
        "adjustment_id": adj_id,
        "count1_id": count1_id,
        "count2_id": count2_id,
        "count1_line_id": count1_line_id,
        "count2_line_id": count2_line_id,
        "snapshot1_id": snapshot1_id,
        "snapshot2_id": snapshot2_id,
        "commitment_ids": [row["id"] for row in commitments],
        "balance_ids": [row["id"] for row in balance_rows],
        "bin_row_ids": {"b1": bin_rows[0]["id"], "b2": bin_rows[1]["id"], "b2_serial": bin_rows[2]["id"]},
        "lot_balance_id": lot_balance_id,
    }


async def seed_costing_fixture(conn: Any, prefix: str = "P3C") -> dict[str, Any]:
    """Seed a consistent costing tenant for C-10 / C-20 / C-21.

    Covers: the canonical D-07 group-average ``item_cost`` object (30 qty / 210 value across two
    group locations) and its cost-ledger facts (the P4-1/0041 removal means there is no separate
    mirror row); GROUP_AVERAGE fallback to AVERAGE at a non-group
    location; a FIFO cost object with matching open layers; a STANDARD cost object with two cost
    versions (superseded + active), a STANDARD_CHANGE T-24 revaluation + REVALUE entry + linked
    revaluation document/lines and standard_cost.revalued outbox events; all cost entries and the
    T-24 transaction carry the AUTO-2026-12 period.
    """
    suffix = uuid.uuid4().hex[:8].upper()
    tenant_id = uuid.uuid4()
    await _insert(
        conn,
        "platform.tenant",
        {
            "id": tenant_id,
            "tenant_id": tenant_id,
            "code": f"{prefix}-{suffix}",
            "name": f"Phase 3 costing fixture {suffix}",
            "base_currency_code": "USD",
            "status": "ACTIVE",
        },
    )
    core_g = await seed_core(conn, tenant_id)     # group item + group location loc_a
    core_b = await seed_core(conn, tenant_id)     # extra group location loc_b
    core_f = await seed_core(conn, tenant_id)     # fallback item + non-group location loc_c
    core_l = await seed_core(conn, tenant_id)     # FIFO layer item + location loc_l
    core_s = await seed_core(conn, tenant_id)     # STANDARD item + location loc_s
    item_g, loc_a = core_g["item_id"], core_g["location_id"]
    loc_b = core_b["location_id"]
    item_f, loc_c = core_f["item_id"], core_f["location_id"]
    item_l, loc_l = core_l["item_id"], core_l["location_id"]
    item_s, loc_s = core_s["item_id"], core_s["location_id"]
    status_g = core_g["status_id"]
    status_f = core_f["status_id"]
    status_l = core_l["status_id"]
    status_s, uom_s = core_s["status_id"], core_s["uom_id"]

    for item_id, method in (
        (item_g, "GROUP_AVERAGE"),
        (item_f, "GROUP_AVERAGE"),
        (item_l, "FIFO"),
        (item_s, "STANDARD"),
    ):
        await _insert(
            conn,
            "item_master.item_inventory",
            {"tenant_id": tenant_id, "item_id": item_id, "costing_method": method},
        )

    group_id = uuid.uuid4()
    await _insert(
        conn,
        "costing.location_costing_group",
        {
            "id": group_id,
            "tenant_id": tenant_id,
            "code": f"{prefix}-GRP-{suffix}",
            "name": f"Costing group {suffix}",
            "currency_code": "USD",
            "include_in_transit_value": False,
            "status": "ACTIVE",
            "is_active": True,
        },
    )
    await _insert_many(
        conn,
        "costing.location_costing_group_member",
        [
            {"id": uuid.uuid4(), "tenant_id": tenant_id, "location_costing_group_id": group_id, "location_id": loc_a},
            {"id": uuid.uuid4(), "tenant_id": tenant_id, "location_costing_group_id": group_id, "location_id": loc_b},
        ],
    )

    period_id = uuid.uuid4()
    await _insert(
        conn,
        "platform.fiscal_period",
        {
            "id": period_id,
            "tenant_id": tenant_id,
            "period_key": "AUTO-2026-12",
            "start_date": date(2026, 12, 1),
            "end_date": date(2026, 12, 31),
            "status": "OPEN",
        },
    )
    category_id = uuid.uuid4()
    await _insert(
        conn,
        "costing.cost_category",
        {
            "id": category_id,
            "tenant_id": tenant_id,
            "code": f"MAT-{suffix}",
            "name": f"Material {suffix}",
            "category_type": "MATERIAL",
            "is_rollup_input": True,
        },
    )

    # ---- cost versions + standard costs + T-24 standard revaluation --------------------------
    v1, v2 = uuid.uuid4(), uuid.uuid4()
    await _insert_many(
        conn,
        "costing.cost_version",
        [
            {
                "id": v1, "tenant_id": tenant_id, "code": f"V1-{suffix}", "name": "Standard V1",
                "status": "SUPERSEDED", "effective_from": date(2026, 1, 1),
                "effective_to": None, "activated_at": datetime(2026, 1, 1, tzinfo=UTC),
            },
            {
                "id": v2, "tenant_id": tenant_id, "code": f"V2-{suffix}", "name": "Standard V2",
                "status": "ACTIVE", "effective_from": date(2026, 12, 1),
                "effective_to": None, "activated_at": datetime(2026, 12, 1, tzinfo=UTC),
            },
        ],
    )
    await _insert_many(
        conn,
        "costing.standard_cost",
        [
            {
                "id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_s,
                "cost_category_id": category_id, "cost_version_id": v1,
                "unit_cost": 5, "effective_from": date(2026, 1, 1),
                "effective_to": date(2026, 11, 30), "source": "MANUAL",
            },
            {
                "id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_s,
                "cost_category_id": category_id, "cost_version_id": v2,
                "unit_cost": 6, "effective_from": date(2026, 12, 1),
                "effective_to": None, "source": "MANUAL",
            },
        ],
    )

    reval_id = uuid.uuid4()
    t24 = uuid.uuid4()
    await _insert_txn(
        conn,
        tenant_id=tenant_id,
        txn_id=t24,
        transaction_type="T-24",
        transaction_date=date(2026, 12, 1),
        ledger_sequence=1,
        total_qty_base=0,
        total_value_base=10,
        source_doc_type="COST_REVALUATION",
        source_doc_id=reval_id,
        import_batch_id=None,
        fiscal_period_id=period_id,
    )
    t24_line_id = uuid.uuid4()
    await _insert(
        conn,
        "inventory_ledger.inventory_transaction_line",
        {
            "id": t24_line_id,
            "tenant_id": tenant_id,
            "inventory_transaction_id": t24,
            "line_number": 1,
            "item_id": item_s,
            "location_id": loc_s,
            "inventory_status_id": status_s,
            "ownership": "OWNED",
            "qty_class": "ON_HAND",
            "lot_id": None,
            "serial_id": None,
            "uom_id": uom_s,
            "qty_uom": 0,
            "conversion_factor": 1,
            "qty_base": 0,
            "value_base": 10,
            "value_txn": 10,
            "movement_type": "REVALUATION",
            "movement_direction": "VALUE_ONLY",
            "source_line_ref": "1",
            "transaction_date": date(2026, 12, 1),
        },
    )
    await _insert(
        conn,
        "costing.cost_revaluation",
        {
            "id": reval_id,
            "tenant_id": tenant_id,
            "revaluation_type": "STANDARD_CHANGE",
            "cost_version_id": v2,
            "status": "POSTED",
            "posted_transaction_id": t24,
            "reason": "standard cost activation",
            "document_number": f"REVAL-{prefix}-{suffix}",
        },
    )
    await _insert(
        conn,
        "costing.cost_revaluation_line",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "cost_revaluation_id": reval_id,
            "item_id": item_s,
            "location_id": loc_s,
            "work_order_id": None,
            "old_cost": 5,
            "new_cost": 6,
            "qty": 10,
            "value_delta": 10,
            "inventory_transaction_id": t24,
        },
    )

    # ---- item_cost rows and matching cost ledger facts ---------------------------------------
    cost_g, cost_f, cost_l, cost_s = (uuid.uuid4() for _ in range(4))
    await _insert_many(
        conn,
        "costing.item_cost",
        [
            {
                "id": cost_g, "tenant_id": tenant_id, "item_id": item_g,
                "location_id": None, "location_costing_group_id": group_id,
                "lot_id": None, "serial_id": None, "costing_method": "GROUP_AVERAGE",
                "qty_on_hand": 30, "value_base": 210, "avg_cost": 7, "status": "CURRENT",
            },
            {
                "id": cost_f, "tenant_id": tenant_id, "item_id": item_f,
                "location_id": loc_c, "location_costing_group_id": None,
                "lot_id": None, "serial_id": None, "costing_method": "AVERAGE",
                "qty_on_hand": 4, "value_base": 12, "avg_cost": 3, "status": "CURRENT",
            },
            {
                "id": cost_l, "tenant_id": tenant_id, "item_id": item_l,
                "location_id": loc_l, "location_costing_group_id": None,
                "lot_id": None, "serial_id": None, "costing_method": "FIFO",
                "qty_on_hand": 5, "value_base": 50, "avg_cost": 10, "status": "CURRENT",
            },
            {
                "id": cost_s, "tenant_id": tenant_id, "item_id": item_s,
                "location_id": loc_s, "location_costing_group_id": None,
                "lot_id": None, "serial_id": None, "costing_method": "STANDARD",
                "qty_on_hand": 10, "value_base": 60, "avg_cost": 6, "status": "CURRENT",
            },
        ],
    )
    entry_rows = [
        # group: 10 @5 + 20 @8 = 30 qty / 210 value
        {"item_cost_id": cost_g, "movement_type": "IN", "qty_delta": 10, "unit_cost": 5, "value_delta": 50, "costing_method": "GROUP_AVERAGE", "effective_date": date(2026, 12, 1), "fiscal_period_id": period_id},
        {"item_cost_id": cost_g, "movement_type": "IN", "qty_delta": 20, "unit_cost": 8, "value_delta": 160, "costing_method": "GROUP_AVERAGE", "effective_date": date(2026, 12, 2), "fiscal_period_id": period_id},
        # fallback AVERAGE at (item, location): 4 @3 = 12
        {"item_cost_id": cost_f, "movement_type": "IN", "qty_delta": 4, "unit_cost": 3, "value_delta": 12, "costing_method": "AVERAGE", "effective_date": date(2026, 12, 1), "fiscal_period_id": period_id},
        # FIFO layer: 5 @10 = 50
        {"item_cost_id": cost_l, "movement_type": "IN", "qty_delta": 5, "unit_cost": 10, "value_delta": 50, "costing_method": "FIFO", "effective_date": date(2026, 12, 1), "fiscal_period_id": period_id},
        # STANDARD: old cost 10 @5 = 50, then T-24 REVALUE +10 -> 60
        {"item_cost_id": cost_s, "movement_type": "IN", "qty_delta": 10, "unit_cost": 5, "value_delta": 50, "costing_method": "STANDARD", "effective_date": date(2026, 12, 1), "fiscal_period_id": period_id},
        {"item_cost_id": cost_s, "movement_type": "REVALUE", "qty_delta": 0, "unit_cost": 1, "value_delta": 10, "costing_method": "STANDARD", "effective_date": date(2026, 12, 1), "fiscal_period_id": period_id, "inventory_transaction_id": t24, "inventory_transaction_line_id": t24_line_id},
    ]
    for seq, row in enumerate(entry_rows, start=1):
        await _insert(
            conn,
            "costing.cost_ledger_entry",
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant_id,
                "entry_seq": seq,
                "cost_run_id": uuid.uuid4(),
                "inventory_transaction_id": row.pop("inventory_transaction_id", None),
                "inventory_transaction_line_id": row.pop("inventory_transaction_line_id", None),
                **row,
            },
        )
    layer_id = uuid.uuid4()
    await _insert(
        conn,
        "costing.cost_layer",
        {
            "id": layer_id,
            "tenant_id": tenant_id,
            "item_cost_id": cost_l,
            "layer_seq": 1,
            "layer_date": date(2026, 12, 1),
            "qty_original": 5,
            "qty_remaining": 5,
            "unit_cost": 10,
            "value_remaining": 50,
            "status": "OPEN",
        },
    )
    balance_rows = [
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_g, "location_id": loc_a, "inventory_status_id": status_g, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 10, "qty_committed": 0, "qty_backordered": 0},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_g, "location_id": loc_b, "inventory_status_id": status_g, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 20, "qty_committed": 0, "qty_backordered": 0},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_f, "location_id": loc_c, "inventory_status_id": status_f, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 4, "qty_committed": 0, "qty_backordered": 0},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_l, "location_id": loc_l, "inventory_status_id": status_l, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 5, "qty_committed": 0, "qty_backordered": 0},
        {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_s, "location_id": loc_s, "inventory_status_id": status_s, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 10, "qty_committed": 0, "qty_backordered": 0},
    ]
    await _insert_many(conn, "inventory_ledger.inventory_balance", balance_rows)

    # ---- POSTED landed cost with a T-26 transaction carrying the same fiscal period -----------
    landed_id, t26 = uuid.uuid4(), uuid.uuid4()
    await _insert_txn(
        conn,
        tenant_id=tenant_id,
        txn_id=t26,
        transaction_type="T-26",
        transaction_date=date(2026, 12, 15),
        ledger_sequence=2,
        total_qty_base=0,
        total_value_base=0,
        source_doc_type="LANDED_COST",
        source_doc_id=landed_id,
        import_batch_id=None,
        fiscal_period_id=period_id,
    )
    await _insert(
        conn,
        "costing.landed_cost",
        {
            "id": landed_id,
            "tenant_id": tenant_id,
            "document_number": f"LC-{prefix}-{suffix}",
            "transaction_date": date(2026, 12, 15),
            "allocation_basis": "QUANTITY",
            "status": "POSTED",
            "total_amount": 0,
            "currency_code": "USD",
            "estimated": False,
            "posted_transaction_id": t26,
            "fiscal_period_id": period_id,
        },
    )

    # ---- standard_cost.revalued outbox events for both activated versions --------------------
    for version_id in (v1, v2):
        event_id = uuid.uuid4()
        await _insert(
            conn,
            "platform.outbox_event",
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant_id,
                "event_id": event_id,
                "aggregate_type": "cost_version",
                "aggregate_id": version_id,
                "aggregate_version": 1,
                "event_type": "standard_cost.revalued",
                "event_version": "1.0.0",
                "payload": json.dumps(
                    {
                        "event_id": str(event_id),
                        "event_type": "standard_cost.revalued",
                        "event_version": "1.0.0",
                        "tenant_id": str(tenant_id),
                        "data": {
                            "cost_version_id": str(version_id),
                            "scope": {"cost_version_id": str(version_id), "revaluation_id": str(reval_id)},
                        },
                    }
                ),
            },
        )

    return {
        "tenant_id": tenant_id,
        "suffix": suffix,
        "item_group_id": item_g,
        "item_fallback_id": item_f,
        "item_layer_id": item_l,
        "item_standard_id": item_s,
        "location_a": loc_a,
        "location_b": loc_b,
        "location_c": loc_c,
        "location_layer": loc_l,
        "location_standard": loc_s,
        "group_id": group_id,
        "period_id": period_id,
        "category_id": category_id,
        "version_superseded_id": v1,
        "version_active_id": v2,
        "revaluation_id": reval_id,
        "t24_transaction_id": t24,
        "landed_cost_id": landed_id,
        "t26_transaction_id": t26,
        "item_cost_group_id": cost_g,
        "item_cost_fallback_id": cost_f,
        "item_cost_layer_id": cost_l,
        "item_cost_standard_id": cost_s,
        "layer_id": layer_id,
    }



async def seed_wip_fixture(conn: Any, prefix: str = "P3W", *, omit_events: tuple[str, ...] = ()) -> dict[str, Any]:
    """Seed a consistent manufacturing/WIP tenant for C-19 (plus C-11/C-15/C-20/C-02b).

    Release -> issue -> complete -> close on-hand flow represented by final rows: a WIP work order
    (10 built/closed), one component (20 issued, commitment FULFILLED, component qty_committed 0),
    T-01 receipt of the component (20 @5), T-17 issue (-20 @5), T-18 completion (+10 @4), T-19
    value-only close (qty 0 / value 60), POSTED ISSUE/COMPLETION/CLOSE wip transactions with lines
    (CLOSE header-only), a CLOSED wip_balance with wip_value 0, and the required outbox events.
    """
    suffix = uuid.uuid4().hex[:8].upper()
    tenant_id = uuid.uuid4()
    await _insert(
        conn,
        "platform.tenant",
        {
            "id": tenant_id,
            "tenant_id": tenant_id,
            "code": f"{prefix}-{suffix}",
            "name": f"Phase 3 WIP fixture {suffix}",
            "base_currency_code": "USD",
            "status": "ACTIVE",
        },
    )
    core_a = await seed_core(conn, tenant_id)
    core_c = await seed_core(conn, tenant_id)
    item_a, loc_a, status_a, uom_a = (
        core_a["item_id"], core_a["location_id"], core_a["status_id"], core_a["uom_id"],
    )
    item_c, status_c, uom_c = core_c["item_id"], core_c["status_id"], core_c["uom_id"]
    period_id = uuid.uuid4()
    await _insert(
        conn,
        "platform.fiscal_period",
        {
            "id": period_id,
            "tenant_id": tenant_id,
            "period_key": "AUTO-2026-12",
            "start_date": date(2026, 12, 1),
            "end_date": date(2026, 12, 31),
            "status": "OPEN",
        },
    )
    asm_id = uuid.uuid4()
    await _insert(
        conn,
        "manufacturing.assembly_item",
        {"id": asm_id, "tenant_id": tenant_id, "item_id": item_a, "assembly_type": "WIP"},
    )
    wo_id, wol_id, comp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _insert(
        conn,
        "manufacturing.work_order",
        {
            "id": wo_id,
            "tenant_id": tenant_id,
            "document_number": f"WO-{prefix}-{suffix}",
            "transaction_date": date(2026, 12, 1),
            "status": "CLOSED",
            "assembly_item_id": asm_id,
            "wo_type": "WIP",
            "qty_ordered": 10,
            "qty_built": 10,
            "qty_scrapped": 0,
            "uom_id": uom_a,
            "wip_location_id": loc_a,
            "start_date": date(2026, 12, 1),
            "end_date": date(2026, 12, 5),
            "firm_planned_at": datetime(2026, 12, 1, tzinfo=UTC),
            "released_at": datetime(2026, 12, 1, tzinfo=UTC),
        },
    )
    await _insert(
        conn,
        "manufacturing.work_order_line",
        {
            "id": wol_id,
            "tenant_id": tenant_id,
            "work_order_id": wo_id,
            "line_number": 1,
            "assembly_item_id": asm_id,
            "qty_ordered": 10,
            "qty_built": 10,
            "qty_scrapped": 0,
            "uom_id": uom_a,
            "due_date": date(2026, 12, 5),
            "status": "CLOSED",
        },
    )
    await _insert(
        conn,
        "manufacturing.work_order_component",
        {
            "id": comp_id,
            "tenant_id": tenant_id,
            "work_order_line_id": wol_id,
            "line_number": 1,
            "component_item_id": item_c,
            "qty_required": 20,
            "qty_issued": 20,
            "qty_committed": 0,
            "uom_id": uom_c,
        },
    )
    commitment_wip_id = uuid.uuid4()
    await _insert(
        conn,
        "inventory_ledger.inventory_commitment",
        {
            "id": commitment_wip_id,
            "tenant_id": tenant_id,
            "source_type": "WORK_ORDER",
            "source_line_ref": str(comp_id),
            "external_ref": str(wo_id),
            "item_id": item_c,
            "location_id": loc_a,
            "inventory_status_id": status_c,
            "ownership": "OWNED",
            "qty_committed": 20,
            "qty_fulfilled": 20,
            "qty_backordered": 0,
            "released_qty": 0,
            "status": "FULFILLED",
        },
    )
    # ---- T-01 component receipt, T-17 issue, T-18 completion, T-19 value-only close ----------
    t01, t17, t18, t19 = (uuid.uuid4() for _ in range(4))
    wt_issue, wt_completion, wt_close = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for txn_id, txn_type, seq, qty, value, source_type, source_id in (
        (t01, "T-01", 1, 20, 100, "ITEM_RECEIPT", None),
        (t17, "T-17", 2, -20, -100, "WIP_TRANSACTION", wt_issue),
        (t18, "T-18", 3, 10, 40, "WIP_TRANSACTION", wt_completion),
        (t19, "T-19", 4, 0, 60, "WIP_TRANSACTION", wt_close),
    ):
        await _insert_txn(
            conn,
            tenant_id=tenant_id,
            txn_id=txn_id,
            transaction_type=txn_type,
            transaction_date=date(2026, 12, 1),
            ledger_sequence=seq,
            total_qty_base=qty,
            total_value_base=value,
            source_doc_type=source_type,
            source_doc_id=source_id,
            import_batch_id=None,
            fiscal_period_id=period_id,
        )
    t01_line = _line(
        tenant_id=tenant_id, txn_id=t01, line_number=1, item_id=item_c, location_id=loc_a,
        status_id=status_c, uom_id=uom_c, qty_class="ON_HAND", qty=20, value=100,
        movement_type="RECEIPT", transaction_date=date(2026, 12, 1),
    )
    t17_line = _line(
        tenant_id=tenant_id, txn_id=t17, line_number=1, item_id=item_c, location_id=loc_a,
        status_id=status_c, uom_id=uom_c, qty_class="ON_HAND", qty=-20, value=-100,
        movement_type="WIP_ISSUE", transaction_date=date(2026, 12, 1),
    )
    t18_line = _line(
        tenant_id=tenant_id, txn_id=t18, line_number=1, item_id=item_a, location_id=loc_a,
        status_id=status_a, uom_id=uom_a, qty_class="ON_HAND", qty=10, value=40,
        movement_type="WIP_COMPLETION", transaction_date=date(2026, 12, 1),
    )
    t19_line = _line(
        tenant_id=tenant_id, txn_id=t19, line_number=1, item_id=item_a, location_id=loc_a,
        status_id=status_a, uom_id=uom_a, qty_class="ON_HAND", qty=0, value=60,
        movement_type="COST_ONLY", transaction_date=date(2026, 12, 1),
    )
    t19_line["movement_direction"] = "VALUE_ONLY"
    await _insert_many(
        conn,
        "inventory_ledger.inventory_transaction_line",
        [t01_line, t17_line, t18_line, t19_line],
    )
    await _insert_many(
        conn,
        "inventory_ledger.inventory_transaction_detail",
        [
            _detail(tenant_id=tenant_id, line_id=t01_line["id"], txn_id=t01, status_id=status_c, qty=20, value=100, transaction_date=date(2026, 12, 1)),
            _detail(tenant_id=tenant_id, line_id=t17_line["id"], txn_id=t17, status_id=status_c, qty=-20, value=-100, transaction_date=date(2026, 12, 1)),
            _detail(tenant_id=tenant_id, line_id=t18_line["id"], txn_id=t18, status_id=status_a, qty=10, value=40, transaction_date=date(2026, 12, 1)),
        ],
    )
    await _insert_many(
        conn,
        "inventory_ledger.inventory_balance",
        [
            {"id": uuid.uuid4(), "tenant_id": tenant_id, "item_id": item_a, "location_id": loc_a, "inventory_status_id": status_a, "ownership": "OWNED", "qty_class": "ON_HAND", "lot_id": None, "serial_id": None, "qty_on_hand": 10, "qty_committed": 0, "qty_backordered": 0},
        ],
    )

    # ---- WIP transactions (ISSUE/COMPLETION with lines, CLOSE header-only) -------------------
    await _insert_many(
        conn,
        "manufacturing.wip_transaction",
        [
            {
                "id": wt_issue, "tenant_id": tenant_id, "document_number": f"WT-ISS-{prefix}-{suffix}",
                "transaction_date": date(2026, 12, 1), "status": "POSTED",
                "wip_transaction_type": "ISSUE", "work_order_id": wo_id,
                "posted_transaction_id": t17,
            },
            {
                "id": wt_completion, "tenant_id": tenant_id, "document_number": f"WT-CMP-{prefix}-{suffix}",
                "transaction_date": date(2026, 12, 1), "status": "POSTED",
                "wip_transaction_type": "COMPLETION", "work_order_id": wo_id,
                "posted_transaction_id": t18,
            },
            {
                "id": wt_close, "tenant_id": tenant_id, "document_number": f"WT-CLS-{prefix}-{suffix}",
                "transaction_date": date(2026, 12, 1), "status": "POSTED",
                "wip_transaction_type": "CLOSE", "work_order_id": wo_id,
                "posted_transaction_id": t19,
            },
        ],
    )
    await _insert_many(
        conn,
        "manufacturing.wip_transaction_line",
        [
            {
                "id": uuid.uuid4(), "tenant_id": tenant_id, "wip_transaction_id": wt_issue,
                "line_number": 1, "item_id": item_c, "qty": 20, "uom_id": uom_c,
                "unit_cost": 5, "value_base": 100, "is_assembly_output": False,
                "work_order_component_id": comp_id, "location_id": loc_a,
                "inventory_status_id": status_c,
            },
            {
                "id": uuid.uuid4(), "tenant_id": tenant_id, "wip_transaction_id": wt_completion,
                "line_number": 1, "item_id": item_a, "qty": 10, "uom_id": uom_a,
                "unit_cost": 4, "value_base": 40, "is_assembly_output": True,
                "work_order_component_id": None, "location_id": loc_a,
                "inventory_status_id": status_a,
            },
        ],
    )
    wip_balance_id = uuid.uuid4()
    await _insert(
        conn,
        "manufacturing.work_order_wip_balance",
        {
            "id": wip_balance_id,
            "tenant_id": tenant_id,
            "work_order_id": wo_id,
            "qty_issued": 20,
            "value_issued": 100,
            "qty_completed": 10,
            "value_completed": 40,
            "wip_value": 0,
            "status": "CLOSED",
            "last_ledger_sequence": 4,
        },
    )

    # ---- required outbox events (T-15..T-19 + close/lifecycle) -------------------------------
    events = [
        ("work_order.released", "WORK_ORDER", wo_id),
        ("work_order.built", "WORK_ORDER", wo_id),
        ("work_order.closed", "WORK_ORDER", wo_id),
        ("wip.issued", "WIP_TRANSACTION", wt_issue),
        ("wip.completed", "WIP_TRANSACTION", wt_completion),
        ("wip.closed", "WIP_TRANSACTION", wt_close),
        ("inventory.value.posted", "inventory_transaction", t19),
    ]
    for event_type, aggregate_type, aggregate_id in events:
        if event_type in omit_events:
            continue
        event_id = uuid.uuid4()
        await _insert(
            conn,
            "platform.outbox_event",
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant_id,
                "event_id": event_id,
                "aggregate_type": aggregate_type,
                "aggregate_id": aggregate_id,
                "aggregate_version": 1,
                "event_type": event_type,
                "event_version": "1.0.0",
                "payload": json.dumps(
                    {
                        "event_id": str(event_id),
                        "event_type": event_type,
                        "event_version": "1.0.0",
                        "tenant_id": str(tenant_id),
                        "data": {
                            "work_order_id": str(wo_id),
                            "wip_transaction_id": str(wt_close) if aggregate_type == "WIP_TRANSACTION" else None,
                            "transaction_id": str(t19) if event_type == "inventory.value.posted" else None,
                        },
                    }
                ),
            },
        )
    return {
        "tenant_id": tenant_id,
        "suffix": suffix,
        "period_id": period_id,
        "assembly_item_id": asm_id,
        "assembly_item_master_id": item_a,
        "component_item_id": item_c,
        "work_order_id": wo_id,
        "work_order_line_id": wol_id,
        "component_id": comp_id,
        "commitment_id": commitment_wip_id,
        "wip_issue_id": wt_issue,
        "wip_completion_id": wt_completion,
        "wip_close_id": wt_close,
        "wip_balance_id": wip_balance_id,
        "txn_receipt_id": t01,
        "txn_issue_id": t17,
        "txn_completion_id": t18,
        "txn_close_id": t19,
        "events": [event[0] for event in events if event[0] not in omit_events],
    }
