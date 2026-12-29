"""FS-05 item-level cost-object advisory locking on real Postgres (review 19 observation).

Two separate connections/sessions/transactions post against the same layered cost object through
*different* ``inventory_balance`` rows (inventory statuses at the same location). The second posting
must block on the transaction-scoped ``cost-object:{tenant}:{item}`` advisory lock (not only on the
tenant ledger-sequence lock) until the first transaction commits or rolls back, and the final
``item_cost`` / ``cost_layer`` / ``cost_layer_consumption`` / cost-entry state must be exact.

Each test runs against a throwaway database created on the disposable Postgres named by
``TEST_DATABASE_URL`` / ``DATABASE_URL`` and upgraded to the repo head; the database is dropped by
the module fixture. No commit to the working tree or production database is involved.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import suppress
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.costing.locks import cost_object_item_lock_key
from app.modules.inventory_ledger.facade import PostingPort
from app.tests.integration.inventory_ledger.conftest import _insert_status, seed_world
from app.tests.integration.phase3._helpers import (
    create_temp_db,
    drop_temp_db,
    resolve_test_dsn,
    run_alembic,
)

pytestmark = pytest.mark.integration

DAY = date(2026, 10, 23)
TWELVE = Decimal("0.000000000001")


# --------------------------------------------------------------------------- fixtures --------
@pytest.fixture(scope="module")
def lock_db() -> Any:
    base_dsn = resolve_test_dsn()
    if not base_dsn:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL required for the FS-05 locking temp database")
    db_name, dsn = asyncio.run(create_temp_db(base_dsn, prefix="inv_fs05_lock"))
    try:
        upgraded = run_alembic(dsn, "upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
        yield {"async_url": dsn.replace("postgresql://", "postgresql+asyncpg://", 1), "dsn": dsn}
    finally:
        asyncio.run(drop_temp_db(base_dsn, db_name))


@pytest.fixture()
async def db(lock_db: dict[str, Any]) -> Any:
    engine = create_async_engine(lock_db["async_url"], pool_pre_ping=True)
    try:
        yield {"engine": engine, "Session": async_sessionmaker(engine, expire_on_commit=False)}
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------- seeding --------
async def _create_item(session: Any, tenant_id: uuid.UUID, method: str) -> uuid.UUID:
    from app.modules.item_master.service import ItemMasterService

    item = await ItemMasterService(session, tenant_id).create_item(
        {
            "item_number": f"FS05LCK-{method}-{uuid.uuid4().hex[:8]}",
            "display_name": f"FS-05 lock {method} item",
            "item_type_code": "INVENTORY",
            "inventory": {"costing_method": method},
        }
    )
    await session.flush()
    return uuid.UUID(str(item["id"]))


async def _seed_world(
    Session: Any,
    *,
    methods: tuple[str, ...] = ("FIFO",),
    extra_fifo_items: int = 0,
) -> dict[str, Any]:
    async with Session() as session:
        world = await seed_world(session, code_prefix="FS05LCK")
        await session.flush()
        world["status_b_id"] = await _insert_status(session, world["tenant_id"], code="HOLD")
        world["items"] = {
            method: await _create_item(session, world["tenant_id"], method) for method in methods
        }
        world["extra_items"] = [
            await _create_item(session, world["tenant_id"], "FIFO") for _ in range(extra_fifo_items)
        ]
        await session.commit()
    return world


# --------------------------------------------------------------------------- postings -------
def _receipt_movement(
    world: dict[str, Any], item_id: uuid.UUID, qty: str, unit_cost: str, status_id: uuid.UUID
) -> dict[str, Any]:
    return {
        "item_id": str(item_id),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(status_id),
        "qty": qty,
        "unit_cost": unit_cost,
        "movement_type": "RECEIPT",
        "value_base": str(Decimal(qty) * Decimal(unit_cost)),
    }


def _adjust_movement(
    world: dict[str, Any], item_id: uuid.UUID, qty: str, status_id: uuid.UUID, line_number: int = 1
) -> dict[str, Any]:
    return {
        "item_id": str(item_id),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(status_id),
        "qty": qty,
        "movement_type": "ADJUSTMENT",
        "source_line_ref": str(line_number),
    }


def _revalue_movement(
    world: dict[str, Any], item_id: uuid.UUID, value: str, status_id: uuid.UUID
) -> dict[str, Any]:
    return {
        "item_id": str(item_id),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(status_id),
        "qty": "0",
        "value_base": value,
    }


async def _post(
    session: Any,
    world: dict[str, Any],
    *,
    posting_type: str,
    movements: list[dict[str, Any]],
    idempotency_key: str,
) -> dict[str, Any]:
    port = PostingPort(session, world["tenant_id"])
    return await port.post(
        {
            "posting_type": posting_type,
            "transaction_date": DAY,
            "source_doc_type": None,
            "source_doc_id": None,
            "idempotency_key": idempotency_key,
            "movements": movements,
        }
    )


async def _post_and_commit(
    session: Any,
    world: dict[str, Any],
    *,
    posting_type: str,
    movements: list[dict[str, Any]],
    idempotency_key: str,
) -> dict[str, Any]:
    result = await _post(
        session,
        world,
        posting_type=posting_type,
        movements=movements,
        idempotency_key=idempotency_key,
    )
    await session.commit()
    return result


# --------------------------------------------------------------------------- reads ---------
async def _read_state(Session: Any, world: dict[str, Any], item_id: uuid.UUID) -> dict[str, Any]:
    tenant = world["tenant_id"]
    async with Session() as session:
        costs = [
            dict(row)
            for row in (
                await session.execute(
                    text(
                        "SELECT id, qty_on_hand, value_base, avg_cost, status FROM costing.item_cost "
                        "WHERE tenant_id = :t AND item_id = :i ORDER BY id"
                    ),
                    {"t": tenant, "i": item_id},
                )
            )
            .mappings()
            .all()
        ]
        layers: list[dict[str, Any]] = []
        consumption: list[dict[str, Any]] = []
        entries: list[dict[str, Any]] = []
        if costs:
            cost_id = costs[0]["id"]
            layers = [
                dict(row)
                for row in (
                    await session.execute(
                        text(
                            "SELECT id, layer_seq, qty_original, qty_remaining, unit_cost, value_remaining, status "
                            "FROM costing.cost_layer WHERE tenant_id = :t AND item_cost_id = :c ORDER BY layer_seq"
                        ),
                        {"t": tenant, "c": cost_id},
                    )
                )
                .mappings()
                .all()
            ]
            consumption = [
                dict(row)
                for row in (
                    await session.execute(
                        text(
                            "SELECT c.cost_layer_id, c.qty, c.value, c.consumption_seq, l.layer_seq "
                            "FROM costing.cost_layer_consumption c "
                            "JOIN costing.cost_layer l ON l.tenant_id = c.tenant_id AND l.id = c.cost_layer_id "
                            "WHERE c.tenant_id = :t AND l.item_cost_id = :c "
                            "ORDER BY l.layer_seq, c.consumption_seq"
                        ),
                        {"t": tenant, "c": cost_id},
                    )
                )
                .mappings()
                .all()
            ]
            entries = [
                dict(row)
                for row in (
                    await session.execute(
                        text(
                            "SELECT movement_type, qty_delta, value_delta, unit_cost, layer_id, "
                            "       inventory_transaction_line_id "
                            "FROM costing.cost_ledger_entry WHERE tenant_id = :t AND item_cost_id = :c "
                            "ORDER BY entry_seq"
                        ),
                        {"t": tenant, "c": cost_id},
                    )
                )
                .mappings()
                .all()
            ]
        balance_rows = [
            dict(row)
            for row in (
                await session.execute(
                    text(
                        "SELECT inventory_status_id, qty_on_hand, value_base "
                        "FROM inventory_ledger.inventory_balance "
                        "WHERE tenant_id = :t AND item_id = :i AND location_id = :l AND qty_class = 'ON_HAND' "
                        "AND ownership = 'OWNED' AND lot_id IS NULL AND serial_id IS NULL"
                    ),
                    {"t": tenant, "i": item_id, "l": world["location_id"]},
                )
            )
            .mappings()
            .all()
        ]
        txn_count = int(
            (
                await session.execute(
                    text("SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t"),
                    {"t": tenant},
                )
            ).scalar_one()
        )
    return {
        "costs": costs,
        "layers": layers,
        "consumption": consumption,
        "entries": entries,
        "balances": {str(row["inventory_status_id"]): row for row in balance_rows},
        "txn_count": txn_count,
    }


# --------------------------------------------------------------------------- lock probes ----
async def _backend_pid(session: Any) -> int:
    return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def _lock_hash(Session: Any, key: str) -> int:
    async with Session() as session:
        return int((await session.execute(text("SELECT hashtextextended(:key, 0)"), {"key": key})).scalar_one())


async def _advisory_snapshot(Session: Any, pid: int) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    async with Session() as session:
        rows = [
            dict(row)
            for row in (
                await session.execute(
                    text(
                        "SELECT granted, (classid::bigint << 32) | objid::bigint AS lock_key "
                        "FROM pg_locks WHERE pid = :pid AND locktype = 'advisory' ORDER BY granted, lock_key"
                    ),
                    {"pid": pid},
                )
            )
            .mappings()
            .all()
        ]
        activity = (
            (
                await session.execute(
                    text("SELECT state, wait_event_type, wait_event FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid},
                )
            )
            .mappings()
            .first()
        )
    return rows, (dict(activity) if activity is not None else None)


async def _wait_for_item_lock_wait(
    Session: Any, pid: int, item_key: str, *, timeout: float = 20.0
) -> dict[str, Any]:
    item_hash = await _lock_hash(Session, item_key)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_rows: list[dict[str, Any]] = []
    last_activity: dict[str, Any] | None = None
    while loop.time() < deadline:
        rows, activity = await _advisory_snapshot(Session, pid)
        last_rows, last_activity = rows, activity
        waiting = [int(row["lock_key"]) for row in rows if not row["granted"]]
        if item_hash in waiting:
            held = {int(row["lock_key"]) for row in rows if row["granted"]}
            return {"item_hash": item_hash, "waiting": waiting, "held": held, "activity": activity}
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"backend {pid} never waited on cost-object lock {item_key!r} (hash {item_hash}); "
        f"advisory rows={last_rows} activity={last_activity}"
    )


# --------------------------------------------------------------------------- assertions ----
def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def _q12(value: Decimal) -> Decimal:
    return value.quantize(TWELVE, rounding=ROUND_HALF_UP)


def _assert_layers(layers: list[dict[str, Any]], expected: list[tuple[str, str, str, str]]) -> None:
    assert len(layers) == len(expected), layers
    for layer, (unit_cost, qty_remaining, value_remaining, status) in zip(layers, expected, strict=True):
        assert layer["status"] == status, layer
        assert _dec(layer["unit_cost"]) == Decimal(unit_cost), layer
        assert _dec(layer["qty_remaining"]) == Decimal(qty_remaining), layer
        assert _dec(layer["value_remaining"]) == Decimal(value_remaining), layer


def _assert_projection(cost: dict[str, Any], layers: list[dict[str, Any]]) -> None:
    assert sum((_dec(layer["qty_remaining"]) for layer in layers), Decimal("0")) == _dec(cost["qty_on_hand"])
    assert sum((_dec(layer["value_remaining"]) for layer in layers), Decimal("0")) == _dec(cost["value_base"])


async def _cleanup_sessions(*sessions: Any) -> None:
    for session in sessions:
        with suppress(Exception):
            await session.rollback()
        with suppress(Exception):
            await session.close()


# --------------------------------------------------------------------------- tests ---------
@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_concurrent_same_item_via_different_status_balance_rows_serialize(
    db: dict[str, Any], method: str
) -> None:
    """Two postings for one layered cost object via different status balance rows serialise."""
    Session = db["Session"]
    world = await _seed_world(Session, methods=(method,))
    item_id = world["items"][method]
    async with Session() as setup:
        await _post(
            setup,
            world,
            posting_type="T-01",
            movements=[_receipt_movement(world, item_id, "10", "4", world["status_id"])],
            idempotency_key=f"fs05lck-rcpt-{uuid.uuid4().hex}",
        )
        await _post(
            setup,
            world,
            posting_type="T-01",
            movements=[_receipt_movement(world, item_id, "10", "6", world["status_b_id"])],
            idempotency_key=f"fs05lck-rcpt-{uuid.uuid4().hex}",
        )
        await setup.commit()

    session_a, session_b = Session(), Session()
    task_b: asyncio.Task[dict[str, Any]] | None = None
    try:
        pid_a = await _backend_pid(session_a)
        pid_b = await _backend_pid(session_b)
        result_a = await _post(
            session_a,
            world,
            posting_type="T-07",
            movements=[_adjust_movement(world, item_id, "-3", world["status_id"])],
            idempotency_key=f"fs05lck-adj-a-{uuid.uuid4().hex}",
        )
        assert result_a["status"] == "POSTED"

        item_key = cost_object_item_lock_key(world["tenant_id"], item_id)
        item_hash = await _lock_hash(Session, item_key)
        ledger_seq_hash = await _lock_hash(Session, f"ledger_seq:{world['tenant_id']}")
        rows_a, _activity_a = await _advisory_snapshot(Session, pid_a)
        held_a = {int(row["lock_key"]) for row in rows_a if row["granted"]}
        assert item_hash in held_a, "transaction A must hold the cost-object advisory lock"
        assert ledger_seq_hash in held_a, "ledger-sequence advisory lock is held too"

        task_b = asyncio.create_task(
            _post(
                session_b,
                world,
                posting_type="T-07",
                movements=[_adjust_movement(world, item_id, "-4", world["status_b_id"])],
                idempotency_key=f"fs05lck-adj-b-{uuid.uuid4().hex}",
            )
        )
        observation = await _wait_for_item_lock_wait(Session, pid_b, item_key)
        assert observation["item_hash"] in observation["waiting"]
        # It is the item-level cost-object lock that blocks B; B has not reached the tenant
        # ledger-sequence lock yet. (Without the new lock, B would wait on ledger_seq instead.)
        assert ledger_seq_hash not in observation["waiting"]
        assert not task_b.done()
        activity = observation["activity"]
        assert activity is not None
        assert activity["wait_event_type"] == "Lock"
        assert activity["wait_event"] == "advisory"

        await session_a.commit()
        result_b = await asyncio.wait_for(task_b, timeout=45)
        assert result_b["status"] == "POSTED"
        await session_b.commit()
    finally:
        if task_b is not None and not task_b.done():
            task_b.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task_b
        await _cleanup_sessions(session_b, session_a)

    state = await _read_state(Session, world, item_id)
    assert len(state["costs"]) == 1
    cost = state["costs"][0]
    assert state["balances"][str(world["status_id"])]["qty_on_hand"] == Decimal("7")
    assert state["balances"][str(world["status_b_id"])]["qty_on_hand"] == Decimal("6")
    assert state["txn_count"] == 4  # 2 receipts + 2 adjustments

    if method == "FIFO":
        assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
            Decimal("13"),
            Decimal("72"),
            _q12(Decimal("72") / Decimal("13")),
        )
        _assert_layers(state["layers"], [("4", "3", "12", "OPEN"), ("6", "10", "60", "OPEN")])
        expected_entries = [
            ("IN", "10", "40", "4"),
            ("IN", "10", "60", "6"),
            ("OUT", "-3", "-12", "4"),
            ("OUT", "-4", "-16", "4"),
        ]
        expected_consumption = [(1, "3", "12"), (2, "4", "16")]
        consumed_layer_seq = 1
    else:
        assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
            Decimal("13"),
            Decimal("58"),
            _q12(Decimal("58") / Decimal("13")),
        )
        _assert_layers(state["layers"], [("4", "10", "40", "OPEN"), ("6", "3", "18", "OPEN")])
        expected_entries = [
            ("IN", "10", "40", "4"),
            ("IN", "10", "60", "6"),
            ("OUT", "-3", "-18", "6"),
            ("OUT", "-4", "-24", "6"),
        ]
        expected_consumption = [(1, "3", "18"), (2, "4", "24")]
        consumed_layer_seq = 2

    _assert_projection(cost, state["layers"])
    assert [(e["movement_type"], e["qty_delta"], e["value_delta"], e["unit_cost"]) for e in state["entries"]] == [
        (kind, _dec(qty), _dec(value), _dec(unit)) for kind, qty, value, unit in expected_entries
    ]
    # Both outbounds consumed the same layer; per-layer consumption_seq is 1 then 2 (no lost update,
    # no duplicate sequence from a stale read).
    assert len(state["consumption"]) == 2
    assert {row["layer_seq"] for row in state["consumption"]} == {consumed_layer_seq}
    assert [(int(row["consumption_seq"]), row["qty"], row["value"]) for row in state["consumption"]] == [
        (seq, _dec(qty), _dec(value)) for seq, qty, value in expected_consumption
    ]
    assert len({row["consumption_seq"] for row in state["consumption"]}) == 2


async def test_rollback_releases_cost_object_lock_and_reverts_partial_writes(db: dict[str, Any]) -> None:
    """A rolled-back posting releases the item lock; the waiter proceeds and sees only its own write."""
    Session = db["Session"]
    world = await _seed_world(Session, methods=("FIFO",))
    item_id = world["items"]["FIFO"]
    async with Session() as setup:
        await _post(
            setup,
            world,
            posting_type="T-01",
            movements=[_receipt_movement(world, item_id, "10", "4", world["status_id"])],
            idempotency_key=f"fs05lck-rcpt-{uuid.uuid4().hex}",
        )
        await _post(
            setup,
            world,
            posting_type="T-01",
            movements=[_receipt_movement(world, item_id, "10", "6", world["status_b_id"])],
            idempotency_key=f"fs05lck-rcpt-{uuid.uuid4().hex}",
        )
        await setup.commit()

    session_a, session_b = Session(), Session()
    task_b: asyncio.Task[dict[str, Any]] | None = None
    try:
        pid_b = await _backend_pid(session_b)
        await _post(
            session_a,
            world,
            posting_type="T-07",
            movements=[_adjust_movement(world, item_id, "-2", world["status_id"])],
            idempotency_key=f"fs05lck-rb-a-{uuid.uuid4().hex}",
        )
        item_key = cost_object_item_lock_key(world["tenant_id"], item_id)
        task_b = asyncio.create_task(
            _post(
                session_b,
                world,
                posting_type="T-07",
                movements=[_adjust_movement(world, item_id, "-3", world["status_b_id"])],
                idempotency_key=f"fs05lck-rb-b-{uuid.uuid4().hex}",
            )
        )
        observation = await _wait_for_item_lock_wait(Session, pid_b, item_key)
        assert observation["item_hash"] in observation["waiting"]
        assert not task_b.done()

        await session_a.rollback()
        result_b = await asyncio.wait_for(task_b, timeout=45)
        assert result_b["status"] == "POSTED"
        await session_b.commit()
    finally:
        if task_b is not None and not task_b.done():
            task_b.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task_b
        await _cleanup_sessions(session_b, session_a)

    state = await _read_state(Session, world, item_id)
    assert state["txn_count"] == 3  # 2 receipts + B's adjustment (A rolled back)
    assert len(state["costs"]) == 1
    cost = state["costs"][0]
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"])) == (Decimal("17"), Decimal("88"))
    _assert_layers(state["layers"], [("4", "7", "28", "OPEN"), ("6", "10", "60", "OPEN")])
    _assert_projection(cost, state["layers"])
    # A's rolled-back -2 left no balance/layer/consumption/entry trace.
    assert state["balances"][str(world["status_id"])]["qty_on_hand"] == Decimal("10")
    assert state["balances"][str(world["status_b_id"])]["qty_on_hand"] == Decimal("7")
    assert len(state["consumption"]) == 1
    assert (int(state["consumption"][0]["consumption_seq"]), state["consumption"][0]["qty"]) == (1, Decimal("3"))
    assert [(e["movement_type"], _dec(e["qty_delta"]), _dec(e["value_delta"])) for e in state["entries"]] == [
        ("IN", Decimal("10"), Decimal("40")),
        ("IN", Decimal("10"), Decimal("60")),
        ("OUT", Decimal("-3"), Decimal("-12")),
    ]


async def test_value_only_posting_serializes_with_physical_posting(db: dict[str, Any]) -> None:
    """A T-24 revalue (value-only) blocks behind an in-flight physical posting for the same item."""
    Session = db["Session"]
    world = await _seed_world(Session, methods=("FIFO",))
    item_id = world["items"]["FIFO"]
    async with Session() as setup:
        await _post(
            setup,
            world,
            posting_type="T-01",
            movements=[_receipt_movement(world, item_id, "10", "4", world["status_id"])],
            idempotency_key=f"fs05lck-rcpt-{uuid.uuid4().hex}",
        )
        await setup.commit()

    session_a, session_b = Session(), Session()
    task_b: asyncio.Task[dict[str, Any]] | None = None
    try:
        pid_b = await _backend_pid(session_b)
        await _post(
            session_a,
            world,
            posting_type="T-07",
            movements=[_adjust_movement(world, item_id, "-3", world["status_id"])],
            idempotency_key=f"fs05lck-vo-a-{uuid.uuid4().hex}",
        )
        item_key = cost_object_item_lock_key(world["tenant_id"], item_id)
        task_b = asyncio.create_task(
            _post(
                session_b,
                world,
                posting_type="T-24",
                movements=[_revalue_movement(world, item_id, "10", world["status_id"])],
                idempotency_key=f"fs05lck-vo-b-{uuid.uuid4().hex}",
            )
        )
        observation = await _wait_for_item_lock_wait(Session, pid_b, item_key)
        assert observation["item_hash"] in observation["waiting"]
        assert not task_b.done()

        await session_a.commit()
        result_b = await asyncio.wait_for(task_b, timeout=45)
        assert result_b["status"] == "POSTED"
        assert result_b["value_only"] is True
        await session_b.commit()
    finally:
        if task_b is not None and not task_b.done():
            task_b.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task_b
        await _cleanup_sessions(session_b, session_a)

    state = await _read_state(Session, world, item_id)
    assert state["txn_count"] == 3  # receipt + adjustment + revaluation
    assert len(state["costs"]) == 1
    cost = state["costs"][0]
    # Serialised order is physical -3 first (7 @ 28), then +10 value -> 7 @ 38, unit 38/7.
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("7"),
        Decimal("38"),
        Decimal("5.428571428571"),
    )
    _assert_layers(state["layers"], [("5.428571428571", "7", "38", "OPEN")])
    _assert_projection(cost, state["layers"])
    assert state["balances"][str(world["status_id"])]["qty_on_hand"] == Decimal("7")
    assert len(state["consumption"]) == 1
    assert (int(state["consumption"][0]["consumption_seq"]), state["consumption"][0]["qty"]) == (1, Decimal("3"))
    assert [(e["movement_type"], _dec(e["qty_delta"]), _dec(e["value_delta"])) for e in state["entries"]] == [
        ("IN", Decimal("10"), Decimal("40")),
        ("OUT", Decimal("-3"), Decimal("-12")),
        ("REVALUE", Decimal("0"), Decimal("10")),
    ]
    assert state["entries"][2]["layer_id"] is None


async def test_concurrent_first_receipts_create_one_cost_object_and_sequential_layers(
    db: dict[str, Any],
) -> None:
    """First-receipt get_or_create_item_cost / layer_seq creation is serialised by the item lock."""
    Session = db["Session"]
    world = await _seed_world(Session, methods=("FIFO",))
    item_id = world["items"]["FIFO"]
    # Materialise the tenant's AUTO fiscal period before the race with an unrelated committed receipt.
    async with Session() as setup:
        await _post(
            setup,
            world,
            posting_type="T-01",
            movements=[_receipt_movement(world, world["item_id"], "1", "1", world["status_id"])],
            idempotency_key=f"fs05lck-warm-{uuid.uuid4().hex}",
        )
        await setup.commit()

    session_a, session_b = Session(), Session()
    task_b: asyncio.Task[dict[str, Any]] | None = None
    try:
        pid_b = await _backend_pid(session_b)
        # No item_cost row exists yet for the FIFO item; A creates it inside its open transaction.
        result_a = await _post(
            session_a,
            world,
            posting_type="T-01",
            movements=[_receipt_movement(world, item_id, "10", "4", world["status_id"])],
            idempotency_key=f"fs05lck-first-a-{uuid.uuid4().hex}",
        )
        assert result_a["status"] == "POSTED"
        item_key = cost_object_item_lock_key(world["tenant_id"], item_id)
        task_b = asyncio.create_task(
            _post(
                session_b,
                world,
                posting_type="T-01",
                movements=[_receipt_movement(world, item_id, "10", "6", world["status_b_id"])],
                idempotency_key=f"fs05lck-first-b-{uuid.uuid4().hex}",
            )
        )
        observation = await _wait_for_item_lock_wait(Session, pid_b, item_key)
        assert observation["item_hash"] in observation["waiting"]
        assert not task_b.done()

        await session_a.commit()
        result_b = await asyncio.wait_for(task_b, timeout=45)
        assert result_b["status"] == "POSTED"
        await session_b.commit()
    finally:
        if task_b is not None and not task_b.done():
            task_b.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task_b
        await _cleanup_sessions(session_b, session_a)

    state = await _read_state(Session, world, item_id)
    assert len(state["costs"]) == 1
    cost = state["costs"][0]
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("20"),
        Decimal("100"),
        Decimal("5"),
    )
    _assert_layers(state["layers"], [("4", "10", "40", "OPEN"), ("6", "10", "60", "OPEN")])
    _assert_projection(cost, state["layers"])
    assert state["consumption"] == []
    assert state["balances"][str(world["status_id"])]["qty_on_hand"] == Decimal("10")
    assert state["balances"][str(world["status_b_id"])]["qty_on_hand"] == Decimal("10")
    assert [(e["movement_type"], _dec(e["qty_delta"]), _dec(e["value_delta"])) for e in state["entries"]] == [
        ("IN", Decimal("10"), Decimal("40")),
        ("IN", Decimal("10"), Decimal("60")),
    ]


async def test_multi_item_multi_line_postings_in_opposite_order_do_not_deadlock(db: dict[str, Any]) -> None:
    """Two concurrent multi-line postings listing items in opposite order both succeed (sorted keys)."""
    Session = db["Session"]
    world = await _seed_world(Session, methods=(), extra_fifo_items=2)
    item_a, item_b = world["extra_items"]
    async with Session() as setup:
        for item_id in (item_a, item_b):
            await _post(
                setup,
                world,
                posting_type="T-01",
                movements=[_receipt_movement(world, item_id, "10", "4", world["status_id"])],
                idempotency_key=f"fs05lck-mi-rcpt-{uuid.uuid4().hex}",
            )
        await setup.commit()

    session_a, session_b = Session(), Session()
    task_a: asyncio.Task[dict[str, Any]] | None = None
    task_b: asyncio.Task[dict[str, Any]] | None = None
    try:
        task_a = asyncio.create_task(
            _post_and_commit(
                session_a,
                world,
                posting_type="T-07",
                movements=[
                    _adjust_movement(world, item_a, "-1", world["status_id"], line_number=1),
                    _adjust_movement(world, item_b, "-1", world["status_id"], line_number=2),
                ],
                idempotency_key=f"fs05lck-mi-a-{uuid.uuid4().hex}",
            )
        )
        task_b = asyncio.create_task(
            _post_and_commit(
                session_b,
                world,
                posting_type="T-07",
                movements=[
                    _adjust_movement(world, item_b, "-1", world["status_id"], line_number=1),
                    _adjust_movement(world, item_a, "-1", world["status_id"], line_number=2),
                ],
                idempotency_key=f"fs05lck-mi-b-{uuid.uuid4().hex}",
            )
        )
        results = await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=60)
        assert [result["status"] for result in results] == ["POSTED", "POSTED"]
        assert results[0]["transaction_id"] != results[1]["transaction_id"]
    finally:
        for task in (task_a, task_b):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        await _cleanup_sessions(session_b, session_a)

    for item_id in (item_a, item_b):
        state = await _read_state(Session, world, item_id)
        assert len(state["costs"]) == 1
        cost = state["costs"][0]
        assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
            Decimal("8"),
            Decimal("32"),
            Decimal("4"),
        )
        _assert_layers(state["layers"], [("4", "8", "32", "OPEN")])
        _assert_projection(cost, state["layers"])
        assert state["balances"][str(world["status_id"])]["qty_on_hand"] == Decimal("8")
        # Each item was consumed once by each transaction -> per-layer consumption_seq 1,2.
        assert [(int(row["consumption_seq"]), row["qty"]) for row in state["consumption"]] == [
            (1, Decimal("1")),
            (2, Decimal("1")),
        ]
        assert [(e["movement_type"], _dec(e["qty_delta"]), _dec(e["value_delta"])) for e in state["entries"]] == [
            ("IN", Decimal("10"), Decimal("40")),
            ("OUT", Decimal("-1"), Decimal("-4")),
            ("OUT", Decimal("-1"), Decimal("-4")),
        ]


async def test_single_session_layered_posting_unchanged(db: dict[str, Any]) -> None:
    """The normal single-session FIFO flow is unchanged by the added lock."""
    Session = db["Session"]
    world = await _seed_world(Session, methods=("FIFO",))
    item_id = world["items"]["FIFO"]
    async with Session() as session:
        for qty, unit_cost in (("10", "4"), ("10", "6")):
            await _post(
                session,
                world,
                posting_type="T-01",
                movements=[_receipt_movement(world, item_id, qty, unit_cost, world["status_id"])],
                idempotency_key=f"fs05lck-ss-rcpt-{uuid.uuid4().hex}",
            )
        posted = await _post(
            session,
            world,
            posting_type="T-07",
            movements=[_adjust_movement(world, item_id, "-15", world["status_id"])],
            idempotency_key=f"fs05lck-ss-adj-{uuid.uuid4().hex}",
        )
        assert posted["status"] == "POSTED"
        assert _dec(posted["total_value_base"]) == Decimal("-70")
        await session.commit()

    state = await _read_state(Session, world, item_id)
    assert state["txn_count"] == 3
    assert len(state["costs"]) == 1
    cost = state["costs"][0]
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("5"),
        Decimal("30"),
        Decimal("6"),
    )
    _assert_layers(state["layers"], [("4", "0", "0", "EXHAUSTED"), ("6", "5", "30", "OPEN")])
    _assert_projection(cost, state["layers"])
    assert state["balances"][str(world["status_id"])]["qty_on_hand"] == Decimal("5")
    assert [(int(row["layer_seq"]), int(row["consumption_seq"]), row["qty"], row["value"]) for row in state["consumption"]] == [
        (1, 1, Decimal("10"), Decimal("40")),
        (2, 1, Decimal("5"), Decimal("30")),
    ]
    assert [(e["movement_type"], _dec(e["qty_delta"]), _dec(e["value_delta"])) for e in state["entries"]] == [
        ("IN", Decimal("10"), Decimal("40")),
        ("IN", Decimal("10"), Decimal("60")),
        ("OUT", Decimal("-15"), Decimal("-70")),
    ]
    entry = state["entries"][-1]
    assert entry["movement_type"] == "OUT"
    assert _dec(entry["qty_delta"]) == Decimal("-15")
    assert _dec(entry["value_delta"]) == Decimal("-70")
    assert _dec(entry["unit_cost"]) == Decimal("4.666666666667")
    assert entry["layer_id"] is None
