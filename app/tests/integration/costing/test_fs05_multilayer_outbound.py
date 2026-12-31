"""FS-05 multi-layer FIFO/LIFO outbound + post-closure follow-ups on real Postgres.

Covers the shared costing writer beyond T-08 worksheets (T-08 itself is covered in
``app/tests/integration/phase4/test_phase4_worksheet_residual.py``):

* T-07 adjustment and T-20 count variance multi-layer outbound: ONE aggregate OUT cost entry
  (qty/value totals, weighted-average unit cost, ``layer_id`` NULL for multiple layers);
* T-09 transfer with a multi-layer source: value conserved across source/destination, destination
  layer created at the weighted average, consumption trail linked to the source OUT entry; non-exact
  weighted averages carry the exact consumed value (no 5e-12 drift; header total 0 exactly);
* ledger reversal of a multi-layer T-07 posting: posts without the old ``uq_entry_line_run``
  collision, conserves value exactly and creates a compensating layer at the weighted-average cost;
  partial non-exact reversal restores the exact value (70, not 70.000000000005); a reversed T-09
  transfer restores the source exactly and zeroes the destination with a zero-value header;
* T-08 worksheets on FIFO/LIFO average cost and lose layer history (NetSuite parity): all old
  layers EXHAUSTED, one new layer at the average, one aggregate OUT/IN rollover entry, exact
  non-exact-average rounding, and reversal creating a new layer without restoring history;
* per-layer ``consumption_seq`` is monotonic under repeated consumption of the same layer in the
  same database transaction (not the layer's own ``layer_seq``);
* T-24 revaluation and T-26 landed cost persist the updated layer values/unit costs (DM-COST-02);
* estimated remainder (negative position) is folded into the aggregate OUT entry with
  ``estimated=true`` while the consumption trail records only the layer portion.
* review 20 residual notes: a partial single-layer take splits by the FS-05 §5.4 value ratio
  ``value_remaining × take / qty_remaining`` (exact 15/70 layer take 3 -> 14, remainder 56; revalued
  3/10 layer take 2 -> 6.666666666667, remainder 3.333333333333), while whole-layer and exact-cost
  takes are unchanged;
* review 20 residual note 3: a paired transfer from a WARN/estimated source propagates
  ``estimated=true`` to the destination IN cost entry and layer (exact value still carried, header
  zero); normal known-cost transfers stay ``estimated=false``. Reversal **inbound** legs carry the
  exact reversed value and do not propagate ``exact_inbound_estimated`` (scope: paired TRANSFER
  inbound only), while a reversal OUT leg that consumes an estimated destination layer is still
  marked ``estimated=true`` by the engine's existing layer-estimated rule.
* estimated-flag persistence: ``inventory_transaction.cost_estimated`` / ``inventory_transaction_line.cost_estimated``
  and the reporting ``v_stock_ledger`` row + typed ``StockLedgerRow`` DTO are ``true`` for an estimated
  posting (WARN negative outbound and paired transfer), while normal receipts/transfers, value-only
  postings and non-estimated reversal legs stay ``false``. Reversing an estimated T-09 yields header
  ``cost_estimated=true`` (OR of lines), source inbound line/entry ``false``, destination outbound
  line/entry ``true`` (review 21 M1 pinning test).
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from app.api.schemas.reporting import StockLedgerRow
from app.modules.costing.engine import q12
from app.modules.inventory_ledger.facade import PostingPort
from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world

pytestmark = pytest.mark.integration

DAY = date(2026, 10, 23)

#: Receipts 10 @ 4 + 10 @ 6, outbound 15. Keyed by layer unit cost.
MULTI_LAYER = {
    "FIFO": {
        "out_value": Decimal("-70"),
        "unit_cost": Decimal("4.666666666667"),
        "item_value": Decimal("30"),
        "item_avg": Decimal("6"),
        "layers": {
            Decimal("4"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
            Decimal("6"): (Decimal("5"), Decimal("30"), "OPEN"),
        },
        "consumed": {Decimal("4"): (Decimal("10"), Decimal("40")), Decimal("6"): (Decimal("5"), Decimal("30"))},
    },
    "LIFO": {
        "out_value": Decimal("-80"),
        "unit_cost": Decimal("5.333333333333"),
        "item_value": Decimal("20"),
        "item_avg": Decimal("4"),
        "layers": {
            Decimal("4"): (Decimal("5"), Decimal("20"), "OPEN"),
            Decimal("6"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
        },
        "consumed": {Decimal("4"): (Decimal("5"), Decimal("20")), Decimal("6"): (Decimal("10"), Decimal("60"))},
    },
}


@pytest.fixture()
async def ml_world(db_session: Any) -> dict[str, Any]:
    world = await seed_world(db_session, code_prefix="FS05ML")
    await db_session.flush()
    return world


async def _item(session: Any, world: dict[str, Any], method: str) -> uuid.UUID:
    from app.modules.item_master.service import ItemMasterService

    item = await ItemMasterService(session, world["tenant_id"]).create_item(
        {
            "item_number": f"FS05ML-{method}-{uuid.uuid4().hex[:6]}",
            "display_name": f"FS-05 multi-layer {method} item",
            "item_type_code": "INVENTORY",
            "inventory": {"costing_method": method},
        }
    )
    await session.flush()
    return uuid.UUID(str(item["id"]))


async def _receipt(
    port: PostingPort,
    world: dict[str, Any],
    *,
    item_id: uuid.UUID,
    qty: str,
    unit_cost: str,
) -> dict[str, Any]:
    return await port.post_receipt(
        transaction_date=DAY,
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"fs05ml-rcpt-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": qty,
                "unit_cost": unit_cost,
                "movement_type": "RECEIPT",
                "value_base": str(Decimal(qty) * Decimal(unit_cost)),
            }
        ],
    )


async def _adjust(
    port: PostingPort,
    world: dict[str, Any],
    *,
    item_id: uuid.UUID,
    qty: str,
    movement_type: str = "ADJUSTMENT",
    location_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    post = port.post_count_variance if movement_type == "COUNT_VARIANCE" else port.post_adjustment
    return await post(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ml-adj-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(location_id or world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": qty,
                "movement_type": movement_type,
                "source_line_ref": "1",
            }
        ],
    )


async def _on_hand(
    session: Any,
    world: dict[str, Any],
    *,
    item_id: uuid.UUID,
    location_id: uuid.UUID | None = None,
    ownership: str = "OWNED",
) -> Decimal:
    value = await session.execute(
        text(
            "SELECT coalesce(sum(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
            "WHERE tenant_id = :t AND item_id = :i AND location_id = :l AND ownership = :o "
            "AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
        ),
        {
            "t": world["tenant_id"],
            "i": item_id,
            "l": location_id or world["location_id"],
            "o": ownership,
        },
    )
    return Decimal(str(value.scalar_one()))


async def _txn_lines(session: Any, world: dict[str, Any], transaction_id: Any) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT l.id AS line_id, l.line_number, l.item_id, l.location_id, l.movement_type, "
            "       l.qty_base, l.value_base, l.unit_cost, l.cost_estimated "
            "  FROM inventory_ledger.inventory_transaction_line l "
            " WHERE l.tenant_id = :t AND l.inventory_transaction_id = :txn "
            " ORDER BY l.line_number"
        ),
        {"t": world["tenant_id"], "txn": uuid.UUID(str(transaction_id))},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _txn_header(session: Any, world: dict[str, Any], transaction_id: Any) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "SELECT id, transaction_type, reversal_of_transaction_id, cost_estimated "
                "  FROM inventory_ledger.inventory_transaction "
                " WHERE tenant_id = :t AND id = :txn"
            ),
            {"t": world["tenant_id"], "txn": uuid.UUID(str(transaction_id))},
        )
    ).mappings().one()
    return dict(row)


async def _stock_ledger_rows(
    session: Any, world: dict[str, Any], transaction_id: Any
) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT * FROM reporting.v_stock_ledger "
            " WHERE tenant_id = :t AND transaction_id = :txn ORDER BY line_id"
        ),
        {"t": world["tenant_id"], "txn": uuid.UUID(str(transaction_id))},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _cost_row(
    session: Any,
    world: dict[str, Any],
    *,
    item_id: uuid.UUID,
    location_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    row = (
        (
            await session.execute(
                text(
                    "SELECT id, qty_on_hand, value_base, avg_cost, status FROM costing.item_cost "
                    " WHERE tenant_id = :t AND item_id = :i AND location_id = :l"
                ),
                {"t": world["tenant_id"], "i": item_id, "l": location_id or world["location_id"]},
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


async def _layer_rows(session: Any, world: dict[str, Any], item_cost_id: Any) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT id, layer_seq, qty_original, qty_remaining, unit_cost, value_remaining, status, estimated "
            "  FROM costing.cost_layer WHERE tenant_id = :t AND item_cost_id = :c ORDER BY layer_seq"
        ),
        {"t": world["tenant_id"], "c": uuid.UUID(str(item_cost_id))},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _entry_rows(
    session: Any,
    world: dict[str, Any],
    *,
    transaction_id: Any | None = None,
    item_cost_id: Any | None = None,
) -> list[dict[str, Any]]:
    clauses = ["tenant_id = :t"]
    params: dict[str, Any] = {"t": world["tenant_id"]}
    if transaction_id is not None:
        clauses.append("inventory_transaction_id = :txn")
        params["txn"] = uuid.UUID(str(transaction_id))
    if item_cost_id is not None:
        clauses.append("item_cost_id = :cost")
        params["cost"] = uuid.UUID(str(item_cost_id))
    rows = await session.execute(
        text(
            "SELECT id, inventory_transaction_id, inventory_transaction_line_id, movement_type, "
            "       qty_delta, unit_cost, value_delta, layer_id, estimated, rounding_residual "
            "  FROM costing.cost_ledger_entry "
            " WHERE " + " AND ".join(clauses) + " ORDER BY entry_seq"
        ),
        params,
    )
    return [dict(row) for row in rows.mappings().all()]


async def _consumption_rows(
    session: Any,
    world: dict[str, Any],
    *,
    consuming_line_id: Any | None = None,
    item_cost_id: Any | None = None,
) -> list[dict[str, Any]]:
    clauses = ["c.tenant_id = :t"]
    params: dict[str, Any] = {"t": world["tenant_id"]}
    if consuming_line_id is not None:
        clauses.append("c.consuming_transaction_line_id = :line")
        params["line"] = uuid.UUID(str(consuming_line_id))
    if item_cost_id is not None:
        clauses.append("l.item_cost_id = :cost")
        params["cost"] = uuid.UUID(str(item_cost_id))
    rows = await session.execute(
        text(
            "SELECT c.cost_layer_id, c.consuming_transaction_line_id, c.qty, c.value, "
            "       c.consumption_seq, c.cost_ledger_entry_id, l.layer_seq, "
            "       l.unit_cost AS layer_unit_cost "
            "  FROM costing.cost_layer_consumption c "
            "  JOIN costing.cost_layer l ON l.tenant_id = c.tenant_id AND l.id = c.cost_layer_id "
            " WHERE "
            + " AND ".join(clauses)
            + " ORDER BY l.layer_seq, c.consumption_seq"
        ),
        params,
    )
    return [dict(row) for row in rows.mappings().all()]


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def _layer_projection(cost: dict[str, Any], layers: list[dict[str, Any]]) -> None:
    """DM-COST-02: remaining layers sum exactly to item_cost qty/value for layer methods."""
    assert sum((_dec(layer["qty_remaining"]) for layer in layers), Decimal("0")) == _dec(cost["qty_on_hand"])
    assert sum((_dec(layer["value_remaining"]) for layer in layers), Decimal("0")) == _dec(cost["value_base"])


async def _assert_single_out_entry(
    session: Any,
    world: dict[str, Any],
    *,
    transaction_id: Any,
    item_cost_id: Any,
    qty: str,
    value: str,
    unit_cost: str,
) -> dict[str, Any]:
    entries = await _entry_rows(session, world, transaction_id=transaction_id)
    assert len(entries) == 1, entries
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert _dec(entry["qty_delta"]) == Decimal(qty)
    assert _dec(entry["value_delta"]) == Decimal(value)
    assert _dec(entry["unit_cost"]) == Decimal(unit_cost)
    assert entry["layer_id"] is None
    assert entry["estimated"] is False
    assert entry["rounding_residual"] is False
    return entry


async def _assert_layers(
    session: Any,
    world: dict[str, Any],
    *,
    item_cost_id: Any,
    expected: dict[Decimal, tuple[Decimal, Decimal, str]],
) -> list[dict[str, Any]]:
    layers = await _layer_rows(session, world, item_cost_id)
    assert len(layers) == len(expected)
    for layer in layers:
        remaining, remaining_value, status = expected[_dec(layer["unit_cost"])]
        assert _dec(layer["qty_remaining"]) == remaining
        assert _dec(layer["value_remaining"]) == remaining_value
        assert layer["status"] == status
    return layers


# --------------------------------------------------------------------------- T-07 / T-20 -------
@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_multi_layer_outbound_via_adjustment_posts_one_aggregate_entry(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    expected = MULTI_LAYER[method]
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")

    result = await _adjust(port, ml_world, item_id=item_id, qty="-15")
    assert result["status"] == "POSTED"
    assert result["transaction_type"] == "T-07"
    assert _dec(result["total_value_base"]) == expected["out_value"]
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    assert len(lines) == 1
    assert lines[0]["movement_type"] == "ADJUSTMENT"
    assert _dec(lines[0]["qty_base"]) == Decimal("-15")
    assert _dec(lines[0]["value_base"]) == expected["out_value"]

    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(cost["qty_on_hand"]) == Decimal("5")
    assert _dec(cost["value_base"]) == expected["item_value"]
    assert _dec(cost["avg_cost"]) == expected["item_avg"]
    layers = await _assert_layers(db_session, ml_world, item_cost_id=cost["id"], expected=expected["layers"])
    _layer_projection(cost, layers)

    entry = await _assert_single_out_entry(
        db_session,
        ml_world,
        transaction_id=result["transaction_id"],
        item_cost_id=cost["id"],
        qty="-15",
        value=str(expected["out_value"]),
        unit_cost=str(expected["unit_cost"]),
    )
    assert str(entry["inventory_transaction_line_id"]) == str(lines[0]["line_id"])
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 2
    for row in consumptions:
        assert str(row["cost_ledger_entry_id"]) == str(entry["id"])
        assert int(row["consumption_seq"]) == 1
        expected_qty, expected_value = expected["consumed"][_dec(row["layer_unit_cost"])]
        assert _dec(row["qty"]) == expected_qty
        assert _dec(row["value"]) == expected_value
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("5")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_multi_layer_outbound_via_count_variance_posts_one_aggregate_entry(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    expected = MULTI_LAYER[method]
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")

    result = await _adjust(port, ml_world, item_id=item_id, qty="-15", movement_type="COUNT_VARIANCE")
    assert result["status"] == "POSTED"
    assert result["transaction_type"] == "T-20"
    assert _dec(result["total_value_base"]) == expected["out_value"]
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    assert len(lines) == 1 and lines[0]["movement_type"] == "COUNT_VARIANCE"

    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    layers = await _assert_layers(db_session, ml_world, item_cost_id=cost["id"], expected=expected["layers"])
    _layer_projection(cost, layers)
    entry = await _assert_single_out_entry(
        db_session,
        ml_world,
        transaction_id=result["transaction_id"],
        item_cost_id=cost["id"],
        qty="-15",
        value=str(expected["out_value"]),
        unit_cost=str(expected["unit_cost"]),
    )
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 2
    assert all(str(row["cost_ledger_entry_id"]) == str(entry["id"]) for row in consumptions)
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("5")


# --------------------------------------------------------------------------- T-09 transfer -----
TRANSFER_CASES = {
    "FIFO": {
        "out_value": Decimal("-60"),
        "unit_cost": Decimal("4"),
        "source_item": (Decimal("5"), Decimal("40"), Decimal("8")),
        "source_layers": {
            Decimal("2"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
            Decimal("8"): (Decimal("5"), Decimal("40"), "OPEN"),
        },
        "dest_value": Decimal("60"),
        "consumed": {Decimal("2"): (Decimal("10"), Decimal("20")), Decimal("8"): (Decimal("5"), Decimal("40"))},
    },
    "LIFO": {
        "out_value": Decimal("-90"),
        "unit_cost": Decimal("6"),
        "source_item": (Decimal("5"), Decimal("10"), Decimal("2")),
        "source_layers": {
            Decimal("2"): (Decimal("5"), Decimal("10"), "OPEN"),
            Decimal("8"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
        },
        "dest_value": Decimal("90"),
        "consumed": {Decimal("2"): (Decimal("5"), Decimal("10")), Decimal("8"): (Decimal("10"), Decimal("80"))},
    },
}


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_multi_layer_source_transfer_conserves_value_and_creates_destination_layer(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    expected = TRANSFER_CASES[method]
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="2")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="8")
    destination = await _insert_location(db_session, ml_world["tenant_id"], code=f"FS05ML-DEST-{uuid.uuid4().hex[:5]}")

    result = await port.post_transfer(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ml-trf-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-15",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(destination),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "15",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    assert result["status"] == "POSTED"
    assert result["transaction_type"] == "T-09"
    assert _dec(result["total_qty_base"]) == Decimal("0")
    assert _dec(result["total_value_base"]) == Decimal("0")  # paired legs conserve value exactly
    header = await _txn_header(db_session, ml_world, result["transaction_id"])
    assert header["cost_estimated"] is False
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    assert len(lines) == 2
    assert all(row["cost_estimated"] is False for row in lines)
    source_line = next(row for row in lines if row["location_id"] == ml_world["location_id"])
    dest_line = next(row for row in lines if row["location_id"] == destination)
    assert _dec(source_line["qty_base"]) == Decimal("-15")
    assert _dec(source_line["value_base"]) == expected["out_value"]
    assert _dec(dest_line["qty_base"]) == Decimal("15")
    assert _dec(dest_line["value_base"]) == expected["dest_value"]

    source_cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost["qty_on_hand"]),
        _dec(source_cost["value_base"]),
        _dec(source_cost["avg_cost"]),
    ) == expected["source_item"]
    source_layers = await _assert_layers(
        db_session, ml_world, item_cost_id=source_cost["id"], expected=expected["source_layers"]
    )
    _layer_projection(source_cost, source_layers)

    dest_cost = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert _dec(dest_cost["qty_on_hand"]) == Decimal("15")
    assert _dec(dest_cost["value_base"]) == expected["dest_value"]
    assert _dec(dest_cost["avg_cost"]) == expected["unit_cost"]
    dest_layers = await _layer_rows(db_session, ml_world, dest_cost["id"])
    assert len(dest_layers) == 1
    dest_layer = dest_layers[0]
    assert _dec(dest_layer["qty_original"]) == Decimal("15")
    assert _dec(dest_layer["qty_remaining"]) == Decimal("15")
    assert _dec(dest_layer["value_remaining"]) == expected["dest_value"]
    assert _dec(dest_layer["unit_cost"]) == expected["unit_cost"]
    assert dest_layer["status"] == "OPEN"
    assert dest_layer["estimated"] is False  # known-cost source transfer stays non-estimated
    _layer_projection(dest_cost, dest_layers)

    entries = await _entry_rows(db_session, ml_world, transaction_id=result["transaction_id"])
    assert len(entries) == 2
    out_entry = next(row for row in entries if row["movement_type"] == "OUT")
    in_entry = next(row for row in entries if row["movement_type"] == "IN")
    assert str(out_entry["inventory_transaction_line_id"]) == str(source_line["line_id"])
    assert _dec(out_entry["qty_delta"]) == Decimal("-15")
    assert _dec(out_entry["value_delta"]) == expected["out_value"]
    assert _dec(out_entry["unit_cost"]) == expected["unit_cost"]
    assert out_entry["layer_id"] is None
    assert out_entry["estimated"] is False
    assert str(in_entry["inventory_transaction_line_id"]) == str(dest_line["line_id"])
    assert _dec(in_entry["qty_delta"]) == Decimal("15")
    assert _dec(in_entry["value_delta"]) == expected["dest_value"]
    assert _dec(in_entry["unit_cost"]) == expected["unit_cost"]
    assert str(in_entry["layer_id"]) == str(dest_layer["id"])
    assert in_entry["estimated"] is False

    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=source_line["line_id"])
    assert len(consumptions) == 2
    for row in consumptions:
        assert str(row["cost_ledger_entry_id"]) == str(out_entry["id"])
        assert int(row["consumption_seq"]) == 1
        expected_qty, expected_value = expected["consumed"][_dec(row["layer_unit_cost"])]
        assert _dec(row["qty"]) == expected_qty
        assert _dec(row["value"]) == expected_value
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("15")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == -expected["out_value"]
    assert await _consumption_rows(db_session, ml_world, consuming_line_id=dest_line["line_id"]) == []
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("5")
    assert await _on_hand(db_session, ml_world, item_id=item_id, location_id=destination) == Decimal("15")
    ledger_rows = await _stock_ledger_rows(db_session, ml_world, result["transaction_id"])
    assert len(ledger_rows) == 2
    assert all(row["cost_estimated"] is False for row in ledger_rows)
    assert all(StockLedgerRow.model_validate(row).cost_estimated is False for row in ledger_rows)


# --------------------------------------------------------------------------- non-exact transfer -----
NON_EXACT_TRANSFER_CASES = {
    "FIFO": {
        "out_value": Decimal("-70"),
        "unit_cost": Decimal("4.666666666667"),
        "source_item": (Decimal("5"), Decimal("30"), Decimal("6")),
        "source_layers": {
            Decimal("4"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
            Decimal("6"): (Decimal("5"), Decimal("30"), "OPEN"),
        },
        "dest_value": Decimal("70"),
        "consumed": {Decimal("4"): (Decimal("10"), Decimal("40")), Decimal("6"): (Decimal("5"), Decimal("30"))},
    },
    "LIFO": {
        "out_value": Decimal("-80"),
        "unit_cost": Decimal("5.333333333333"),
        "source_item": (Decimal("5"), Decimal("20"), Decimal("4")),
        "source_layers": {
            Decimal("4"): (Decimal("5"), Decimal("20"), "OPEN"),
            Decimal("6"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
        },
        "dest_value": Decimal("80"),
        "consumed": {Decimal("4"): (Decimal("5"), Decimal("20")), Decimal("6"): (Decimal("10"), Decimal("60"))},
    },
}


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_non_exact_multi_layer_transfer_carries_exact_consumed_value_and_zeroes_header(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """Review 19 M1: receipts 10@4 + 10@6, transfer 15 (70/15 = 4.666666666667 FIFO; 80/15 LIFO).

    The destination layer/item value is the exact consumed value (70 / 80) and the T-09 header
    ``total_value_base`` is 0 exactly (not 5e-12). Source consumption rows stay linked to the
    source OUT entry and the destination IN entry is linked to the destination layer.
    """
    expected = NON_EXACT_TRANSFER_CASES[method]
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    destination = await _insert_location(db_session, ml_world["tenant_id"], code=f"FS05NX-DEST-{uuid.uuid4().hex[:5]}")

    result = await port.post_transfer(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05nx-trf-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-15",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(destination),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "15",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    assert result["status"] == "POSTED"
    assert result["transaction_type"] == "T-09"
    assert _dec(result["total_qty_base"]) == Decimal("0")
    assert _dec(result["total_value_base"]) == Decimal("0")  # exact — no 5e-12 drift
    header = await _txn_header(db_session, ml_world, result["transaction_id"])
    assert header["cost_estimated"] is False
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    assert len(lines) == 2
    assert all(row["cost_estimated"] is False for row in lines)
    source_line = next(row for row in lines if row["location_id"] == ml_world["location_id"])
    dest_line = next(row for row in lines if row["location_id"] == destination)
    assert _dec(source_line["qty_base"]) == Decimal("-15")
    assert _dec(source_line["value_base"]) == expected["out_value"]
    assert _dec(dest_line["qty_base"]) == Decimal("15")
    assert _dec(dest_line["value_base"]) == expected["dest_value"]
    assert _dec(source_line["value_base"]) + _dec(dest_line["value_base"]) == Decimal("0")

    source_cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost["qty_on_hand"]),
        _dec(source_cost["value_base"]),
        _dec(source_cost["avg_cost"]),
    ) == expected["source_item"]
    source_layers = await _assert_layers(
        db_session, ml_world, item_cost_id=source_cost["id"], expected=expected["source_layers"]
    )
    _layer_projection(source_cost, source_layers)

    dest_cost = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert _dec(dest_cost["qty_on_hand"]) == Decimal("15")
    assert _dec(dest_cost["value_base"]) == expected["dest_value"]
    assert _dec(dest_cost["avg_cost"]) == expected["unit_cost"]
    dest_layers = await _layer_rows(db_session, ml_world, dest_cost["id"])
    assert len(dest_layers) == 1
    dest_layer = dest_layers[0]
    assert _dec(dest_layer["qty_original"]) == Decimal("15")
    assert _dec(dest_layer["qty_remaining"]) == Decimal("15")
    # Exact layer value (70 / 80), not q12(15 x 4.666666666667) = 70.000000000005.
    assert _dec(dest_layer["value_remaining"]) == expected["dest_value"]
    assert _dec(dest_layer["unit_cost"]) == expected["unit_cost"]
    assert dest_layer["status"] == "OPEN"
    assert dest_layer["estimated"] is False  # non-exact but known-cost source stays non-estimated
    _layer_projection(dest_cost, dest_layers)

    entries = await _entry_rows(db_session, ml_world, transaction_id=result["transaction_id"])
    assert len(entries) == 2
    out_entry = next(row for row in entries if row["movement_type"] == "OUT")
    in_entry = next(row for row in entries if row["movement_type"] == "IN")
    assert str(out_entry["inventory_transaction_line_id"]) == str(source_line["line_id"])
    assert _dec(out_entry["qty_delta"]) == Decimal("-15")
    assert _dec(out_entry["value_delta"]) == expected["out_value"]
    assert _dec(out_entry["unit_cost"]) == expected["unit_cost"]
    assert out_entry["layer_id"] is None
    assert out_entry["estimated"] is False
    assert str(in_entry["inventory_transaction_line_id"]) == str(dest_line["line_id"])
    assert _dec(in_entry["qty_delta"]) == Decimal("15")
    assert _dec(in_entry["value_delta"]) == expected["dest_value"]
    assert _dec(in_entry["unit_cost"]) == expected["unit_cost"]
    assert str(in_entry["layer_id"]) == str(dest_layer["id"])
    assert in_entry["estimated"] is False

    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=source_line["line_id"])
    assert len(consumptions) == 2
    for row in consumptions:
        assert str(row["cost_ledger_entry_id"]) == str(out_entry["id"])
        assert int(row["consumption_seq"]) == 1
        expected_qty, expected_value = expected["consumed"][_dec(row["layer_unit_cost"])]
        assert _dec(row["qty"]) == expected_qty
        assert _dec(row["value"]) == expected_value
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("15")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == -expected["out_value"]
    assert await _consumption_rows(db_session, ml_world, consuming_line_id=dest_line["line_id"]) == []
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("5")
    assert await _on_hand(db_session, ml_world, item_id=item_id, location_id=destination) == Decimal("15")


async def test_average_method_non_exact_transfer_pairs_exact_value_with_zero_header(
    db_session: Any, ml_world: dict[str, Any]
) -> None:
    """AVERAGE item 3 units / 10 value (avg 3.333333333333), transfer 2: paired values exact.

    Source outbound is q12(-2 x 3.333333333333) = -6.666666666666; the inbound leg carries that exact
    value (unit 3.333333333333), so the T-09 header total is 0 exactly with no 5e-12 drift.
    """
    item_id = await _item(db_session, ml_world, "AVERAGE")
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="2", unit_cost="3")
    await _receipt(port, ml_world, item_id=item_id, qty="1", unit_cost="4")
    source_cost_before = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost_before["qty_on_hand"]),
        _dec(source_cost_before["value_base"]),
        _dec(source_cost_before["avg_cost"]),
    ) == (Decimal("3"), Decimal("10"), Decimal("3.333333333333"))
    destination = await _insert_location(db_session, ml_world["tenant_id"], code=f"FS05AV-DEST-{uuid.uuid4().hex[:5]}")

    result = await port.post_transfer(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05av-trf-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-2",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(destination),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "2",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    assert result["status"] == "POSTED"
    assert _dec(result["total_qty_base"]) == Decimal("0")
    assert _dec(result["total_value_base"]) == Decimal("0")
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    source_line = next(row for row in lines if row["location_id"] == ml_world["location_id"])
    dest_line = next(row for row in lines if row["location_id"] == destination)
    assert _dec(source_line["value_base"]) == Decimal("-6.666666666666")
    assert _dec(dest_line["value_base"]) == Decimal("6.666666666666")

    source_cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost["qty_on_hand"]),
        _dec(source_cost["value_base"]),
        _dec(source_cost["avg_cost"]),
    ) == (Decimal("1"), Decimal("3.333333333334"), Decimal("3.333333333334"))
    dest_cost = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert _dec(dest_cost["qty_on_hand"]) == Decimal("2")
    assert _dec(dest_cost["value_base"]) == Decimal("6.666666666666")
    assert _dec(dest_cost["avg_cost"]) == Decimal("3.333333333333")
    assert await _layer_rows(db_session, ml_world, source_cost["id"]) == []
    assert await _layer_rows(db_session, ml_world, dest_cost["id"]) == []

    entries = await _entry_rows(db_session, ml_world, transaction_id=result["transaction_id"])
    assert len(entries) == 2
    out_entry = next(row for row in entries if row["movement_type"] == "OUT")
    in_entry = next(row for row in entries if row["movement_type"] == "IN")
    assert _dec(out_entry["qty_delta"]) == Decimal("-2")
    assert _dec(out_entry["value_delta"]) == Decimal("-6.666666666666")
    assert _dec(out_entry["unit_cost"]) == Decimal("3.333333333333")
    assert _dec(in_entry["qty_delta"]) == Decimal("2")
    assert _dec(in_entry["value_delta"]) == Decimal("6.666666666666")
    assert _dec(in_entry["unit_cost"]) == Decimal("3.333333333333")
    assert all(row["layer_id"] is None for row in entries)
    assert await _consumption_rows(db_session, ml_world, consuming_line_id=source_line["line_id"]) == []
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("1")
    assert await _on_hand(db_session, ml_world, item_id=item_id, location_id=destination) == Decimal("2")


# --------------------------------------------------------------------------- reversal ----------
@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_multi_layer_posting_reversal_conserves_value_without_unique_collision(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """T-07 layer-retaining multi-layer outbound reversed: exact full value, one new layer."""
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    posted = await _adjust(port, ml_world, item_id=item_id, qty="-20")
    assert posted["status"] == "POSTED"
    assert posted["transaction_type"] == "T-07"
    assert _dec(posted["total_value_base"]) == Decimal("-100")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("0")

    reversal = await port.reverse(
        str(posted["transaction_id"]),
        reason="multi-layer reversal",
        idempotency_key=f"fs05ml-rev-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    assert reversal["transaction_type"] == "T-07"  # REVERSAL_TYPE keeps T-07, reversal_of is set
    assert str(reversal["reversal_of_transaction_id"]) == str(posted["transaction_id"])
    assert reversal["transaction_id"] != posted["transaction_id"]
    assert _dec(reversal["total_value_base"]) == Decimal("100")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("20")

    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(cost["qty_on_hand"]) == Decimal("20")
    assert _dec(cost["value_base"]) == Decimal("100")
    assert _dec(cost["avg_cost"]) == Decimal("5")
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 3
    assert [(layer["status"], _dec(layer["qty_remaining"]), _dec(layer["value_remaining"])) for layer in layers[:2]] == [
        ("EXHAUSTED", Decimal("0"), Decimal("0")),
        ("EXHAUSTED", Decimal("0"), Decimal("0")),
    ]
    compensating = layers[2]
    assert compensating["layer_seq"] == 3
    assert compensating["status"] == "OPEN"
    assert _dec(compensating["qty_original"]) == Decimal("20")
    assert _dec(compensating["qty_remaining"]) == Decimal("20")
    assert _dec(compensating["value_remaining"]) == Decimal("100")
    assert _dec(compensating["unit_cost"]) == Decimal("5")
    _layer_projection(cost, layers)

    original_lines = await _txn_lines(db_session, ml_world, posted["transaction_id"])
    reversal_lines = await _txn_lines(db_session, ml_world, reversal["transaction_id"])
    assert len(original_lines) == 1 and len(reversal_lines) == 1
    assert (await _txn_header(db_session, ml_world, reversal["transaction_id"]))["cost_estimated"] is False
    assert reversal_lines[0]["cost_estimated"] is False
    original_entry = await _assert_single_out_entry(
        db_session,
        ml_world,
        transaction_id=posted["transaction_id"],
        item_cost_id=cost["id"],
        qty="-20",
        value="-100",
        unit_cost="5",
    )
    reversal_entries = await _entry_rows(db_session, ml_world, transaction_id=reversal["transaction_id"])
    assert len(reversal_entries) == 1
    reversal_entry = reversal_entries[0]
    assert reversal_entry["movement_type"] == "IN"
    assert _dec(reversal_entry["qty_delta"]) == Decimal("20")
    assert _dec(reversal_entry["value_delta"]) == Decimal("100")
    assert _dec(reversal_entry["unit_cost"]) == Decimal("5")
    assert str(reversal_entry["layer_id"]) == str(compensating["id"])
    assert reversal_entry["estimated"] is False
    assert str(reversal_entry["inventory_transaction_line_id"]) == str(reversal_lines[0]["line_id"])

    # INV-10: all ledger entries for the cost object replay to item_cost qty/value and layers; the
    # original consumption trail is append-only (reversal adds none and leaves the two rows linked).
    entries = await _entry_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert sum((_dec(row["qty_delta"]) for row in entries), Decimal("0")) == _dec(cost["qty_on_hand"])
    assert sum((_dec(row["value_delta"]) for row in entries), Decimal("0")) == _dec(cost["value_base"])
    consumptions = await _consumption_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert len(consumptions) == 2
    assert all(str(row["cost_ledger_entry_id"]) == str(original_entry["id"]) for row in consumptions)
    assert all(str(row["consuming_transaction_line_id"]) == str(original_lines[0]["line_id"]) for row in consumptions)
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("20")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == Decimal("100")


PARTIAL_REVERSAL_CASES = {
    "FIFO": {
        "out_value": Decimal("-70"),
        "unit_cost": Decimal("4.666666666667"),
        "layers": [
            (1, "EXHAUSTED", Decimal("0"), Decimal("0"), Decimal("4")),
            (2, "OPEN", Decimal("5"), Decimal("30"), Decimal("6")),
            (3, "OPEN", Decimal("15"), Decimal("70"), Decimal("4.666666666667")),
        ],
        "consumed": {Decimal("4"): (Decimal("10"), Decimal("40")), Decimal("6"): (Decimal("5"), Decimal("30"))},
    },
    "LIFO": {
        "out_value": Decimal("-80"),
        "unit_cost": Decimal("5.333333333333"),
        "layers": [
            (1, "OPEN", Decimal("5"), Decimal("20"), Decimal("4")),
            (2, "EXHAUSTED", Decimal("0"), Decimal("0"), Decimal("6")),
            (3, "OPEN", Decimal("15"), Decimal("80"), Decimal("5.333333333333")),
        ],
        "consumed": {Decimal("4"): (Decimal("5"), Decimal("20")), Decimal("6"): (Decimal("10"), Decimal("60"))},
    },
}


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_partial_multi_layer_reversal_restores_exact_value_without_rounding_drift(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """Review 19 M1: reversing a partial multi-layer T-07 restores the exact consumed value.

    T-07 -15 on 10@4 + 10@6 posts -15/-70 FIFO (unit 4.666666666667) or -15/-80 LIFO (unit
    5.333333333333). The reversal carries the exact value (+70 / +80) into a new compensating layer,
    so item_cost/layers/entries restore 20 / 100 exactly (not 100.000000000005); the consumption
    trail stays append-only and linked to the original OUT entry (INV-10).
    """
    expected = PARTIAL_REVERSAL_CASES[method]
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    posted = await _adjust(port, ml_world, item_id=item_id, qty="-15")
    assert posted["status"] == "POSTED"
    assert posted["transaction_type"] == "T-07"
    assert _dec(posted["total_value_base"]) == expected["out_value"]
    reversal = await port.reverse(
        str(posted["transaction_id"]),
        reason="partial multi-layer reversal",
        idempotency_key=f"fs05ml-rev-part-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    assert reversal["transaction_type"] == "T-07"
    assert _dec(reversal["total_value_base"]) == -expected["out_value"]
    assert _dec(reversal["total_value_base"]) == (Decimal("70") if method == "FIFO" else Decimal("80"))
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("20")

    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(cost["qty_on_hand"]) == Decimal("20")
    assert _dec(cost["value_base"]) == Decimal("100")  # not 100.000000000005
    assert _dec(cost["avg_cost"]) == Decimal("5")
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 3
    assert [
        (
            int(layer["layer_seq"]),
            layer["status"],
            _dec(layer["qty_remaining"]),
            _dec(layer["value_remaining"]),
            _dec(layer["unit_cost"]),
        )
        for layer in layers
    ] == expected["layers"]
    assert _dec(layers[2]["value_remaining"]) == -expected["out_value"]
    _layer_projection(cost, layers)

    original_lines = await _txn_lines(db_session, ml_world, posted["transaction_id"])
    reversal_lines = await _txn_lines(db_session, ml_world, reversal["transaction_id"])
    assert len(original_lines) == 1 and len(reversal_lines) == 1
    assert (await _txn_header(db_session, ml_world, reversal["transaction_id"]))["cost_estimated"] is False
    assert reversal_lines[0]["cost_estimated"] is False
    original_entry = await _assert_single_out_entry(
        db_session,
        ml_world,
        transaction_id=posted["transaction_id"],
        item_cost_id=cost["id"],
        qty="-15",
        value=str(expected["out_value"]),
        unit_cost=str(expected["unit_cost"]),
    )
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=original_lines[0]["line_id"])
    assert len(consumptions) == 2
    for row in consumptions:
        assert str(row["cost_ledger_entry_id"]) == str(original_entry["id"])
        assert int(row["consumption_seq"]) == 1
        expected_qty, expected_value = expected["consumed"][_dec(row["layer_unit_cost"])]
        assert _dec(row["qty"]) == expected_qty
        assert _dec(row["value"]) == expected_value
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("15")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == -expected["out_value"]

    all_entries = await _entry_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert sum((_dec(row["qty_delta"]) for row in all_entries), Decimal("0")) == _dec(cost["qty_on_hand"])
    assert sum((_dec(row["value_delta"]) for row in all_entries), Decimal("0")) == _dec(cost["value_base"])
    assert sum((_dec(row["value_delta"]) for row in all_entries), Decimal("0")) == Decimal("100")
    reversal_entries = await _entry_rows(db_session, ml_world, transaction_id=reversal["transaction_id"])
    assert len(reversal_entries) == 1
    reversal_entry = reversal_entries[0]
    assert reversal_entry["movement_type"] == "IN"
    assert _dec(reversal_entry["qty_delta"]) == Decimal("15")
    assert _dec(reversal_entry["value_delta"]) == -expected["out_value"]
    assert _dec(reversal_entry["unit_cost"]) == expected["unit_cost"]
    assert str(reversal_entry["layer_id"]) == str(layers[2]["id"])
    assert reversal_entry["estimated"] is False
    assert str(reversal_entry["inventory_transaction_line_id"]) == str(reversal_lines[0]["line_id"])
    assert _dec(reversal_lines[0]["value_base"]) == -expected["out_value"]
    assert len(await _consumption_rows(db_session, ml_world, item_cost_id=cost["id"])) == 2


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_reversal_of_non_exact_transfer_restores_source_exactly_and_zeroes_destination(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """Reversing both legs of a non-exact T-09: source back to 20/100 exact, dest 0/0, header 0."""
    expected = NON_EXACT_TRANSFER_CASES[method]
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    destination = await _insert_location(db_session, ml_world["tenant_id"], code=f"FS05TR-DEST-{uuid.uuid4().hex[:5]}")
    transfer = await port.post_transfer(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05tr-trf-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-15",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(destination),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "15",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    assert _dec(transfer["total_value_base"]) == Decimal("0")
    dest_cost_mid = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert _dec(dest_cost_mid["value_base"]) == expected["dest_value"]
    dest_layer_mid = (await _layer_rows(db_session, ml_world, dest_cost_mid["id"]))[0]
    assert _dec(dest_layer_mid["value_remaining"]) == expected["dest_value"]

    reversal = await port.reverse(
        str(transfer["transaction_id"]),
        reason="reverse non-exact transfer",
        idempotency_key=f"fs05tr-rev-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    assert reversal["transaction_type"] == "T-09"
    assert str(reversal["reversal_of_transaction_id"]) == str(transfer["transaction_id"])
    assert _dec(reversal["total_qty_base"]) == Decimal("0")
    assert _dec(reversal["total_value_base"]) == Decimal("0")  # exact paired reversal, no drift
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("20")
    assert await _on_hand(db_session, ml_world, item_id=item_id, location_id=destination) == Decimal("0")
    reversal_lines = await _txn_lines(db_session, ml_world, reversal["transaction_id"])
    assert len(reversal_lines) == 2
    reversal_header = await _txn_header(db_session, ml_world, reversal["transaction_id"])
    assert reversal_header["cost_estimated"] is False
    assert all(row["cost_estimated"] is False for row in reversal_lines)
    source_rev_line = next(row for row in reversal_lines if row["location_id"] == ml_world["location_id"])
    dest_rev_line = next(row for row in reversal_lines if row["location_id"] == destination)
    assert _dec(source_rev_line["qty_base"]) == Decimal("15")
    assert _dec(source_rev_line["value_base"]) == expected["dest_value"]
    assert _dec(dest_rev_line["qty_base"]) == Decimal("-15")
    assert _dec(dest_rev_line["value_base"]) == expected["out_value"]
    assert _dec(source_rev_line["value_base"]) + _dec(dest_rev_line["value_base"]) == Decimal("0")

    source_cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost["qty_on_hand"]),
        _dec(source_cost["value_base"]),
        _dec(source_cost["avg_cost"]),
    ) == (Decimal("20"), Decimal("100"), Decimal("5"))
    source_layers = await _layer_rows(db_session, ml_world, source_cost["id"])
    assert len(source_layers) == 3
    expected_source_layers = [
        (*expected["source_layers"][Decimal("4")], Decimal("4")),
        (*expected["source_layers"][Decimal("6")], Decimal("6")),
        (Decimal("15"), expected["dest_value"], "OPEN", expected["unit_cost"]),
    ]
    assert [
        (
            _dec(layer["qty_remaining"]),
            _dec(layer["value_remaining"]),
            layer["status"],
            _dec(layer["unit_cost"]),
        )
        for layer in source_layers
    ] == expected_source_layers
    assert _dec(source_layers[2]["layer_seq"]) == Decimal("3")
    assert source_layers[2]["status"] == "OPEN"
    assert _dec(source_layers[2]["qty_original"]) == Decimal("15")
    assert _dec(source_layers[2]["qty_remaining"]) == Decimal("15")
    assert _dec(source_layers[2]["value_remaining"]) == expected["dest_value"]
    assert _dec(source_layers[2]["unit_cost"]) == expected["unit_cost"]
    _layer_projection(source_cost, source_layers)

    dest_cost = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert (_dec(dest_cost["qty_on_hand"]), _dec(dest_cost["value_base"])) == (Decimal("0"), Decimal("0"))
    dest_layers = await _layer_rows(db_session, ml_world, dest_cost["id"])
    assert len(dest_layers) == 1
    assert dest_layers[0]["status"] == "EXHAUSTED"
    assert (_dec(dest_layers[0]["qty_remaining"]), _dec(dest_layers[0]["value_remaining"])) == (
        Decimal("0"), Decimal("0"),
    )
    _layer_projection(dest_cost, dest_layers)

    source_entries = await _entry_rows(db_session, ml_world, item_cost_id=source_cost["id"])
    # Receipts (2 IN) + original transfer OUT + reversal IN = 4 entries; replay equals item_cost.
    assert len(source_entries) == 4
    source_in_rev = next(
        row for row in source_entries
        if str(row["inventory_transaction_line_id"]) == str(source_rev_line["line_id"])
    )
    assert source_in_rev["movement_type"] == "IN"
    assert _dec(source_in_rev["qty_delta"]) == Decimal("15")
    assert _dec(source_in_rev["value_delta"]) == expected["dest_value"]
    assert _dec(source_in_rev["unit_cost"]) == expected["unit_cost"]
    assert str(source_in_rev["layer_id"]) == str(source_layers[2]["id"])
    assert source_in_rev["estimated"] is False  # reversal inbound leg keeps non-estimated behavior
    assert sum((_dec(row["qty_delta"]) for row in source_entries), Decimal("0")) == Decimal("20")
    assert sum((_dec(row["value_delta"]) for row in source_entries), Decimal("0")) == Decimal("100")

    dest_entries = await _entry_rows(db_session, ml_world, item_cost_id=dest_cost["id"])
    assert len(dest_entries) == 2
    dest_out_rev = next(
        row for row in dest_entries
        if str(row["inventory_transaction_line_id"]) == str(dest_rev_line["line_id"])
    )
    assert dest_out_rev["movement_type"] == "OUT"
    assert _dec(dest_out_rev["qty_delta"]) == Decimal("-15")
    assert _dec(dest_out_rev["value_delta"]) == expected["out_value"]
    assert _dec(dest_out_rev["unit_cost"]) == expected["unit_cost"]
    assert str(dest_out_rev["layer_id"]) == str(dest_layers[0]["id"])
    assert dest_out_rev["estimated"] is False
    assert sum((_dec(row["qty_delta"]) for row in dest_entries), Decimal("0")) == Decimal("0")
    assert sum((_dec(row["value_delta"]) for row in dest_entries), Decimal("0")) == Decimal("0")
    dest_cons = await _consumption_rows(db_session, ml_world, consuming_line_id=dest_rev_line["line_id"])
    assert len(dest_cons) == 1
    assert _dec(dest_cons[0]["qty"]) == Decimal("15")
    assert _dec(dest_cons[0]["value"]) == expected["dest_value"]
    assert str(dest_cons[0]["cost_ledger_entry_id"]) == str(dest_out_rev["id"])
    assert int(dest_cons[0]["consumption_seq"]) == 1

    source_transfer_line = next(
        row for row in await _txn_lines(db_session, ml_world, transfer["transaction_id"])
        if row["location_id"] == ml_world["location_id"]
    )
    source_cons = await _consumption_rows(db_session, ml_world, consuming_line_id=source_transfer_line["line_id"])
    assert len(source_cons) == 2
    source_transfer_entry = next(
        row for row in source_entries
        if str(row["inventory_transaction_line_id"]) == str(source_transfer_line["line_id"])
    )
    assert all(str(row["cost_ledger_entry_id"]) == str(source_transfer_entry["id"]) for row in source_cons)
    assert sum((_dec(row["qty"]) for row in source_cons), Decimal("0")) == Decimal("15")
    assert sum((_dec(row["value"]) for row in source_cons), Decimal("0")) == -expected["out_value"]


# --------------------------------------------------------------------------- averaged T-08 -------
@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_worksheet_multi_layer_average_posts_one_aggregate_entry_and_replaces_layers(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """NetSuite parity: T-08 target 5 on 10@4 + 10@6 averages to 5, exhausts old layers, creates 5@5."""
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    posted = await port.post_worksheet(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ws-avg-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-15",
                "movement_type": "WORKSHEET",
                "source_line_ref": "1",
            }
        ],
    )
    assert posted["status"] == "POSTED"
    assert posted["transaction_type"] == "T-08"
    assert _dec(posted["total_value_base"]) == Decimal("-75")
    lines = await _txn_lines(db_session, ml_world, posted["transaction_id"])
    assert len(lines) == 1
    assert _dec(lines[0]["qty_base"]) == Decimal("-15")
    assert _dec(lines[0]["value_base"]) == Decimal("-75")

    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("5")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("5"), Decimal("25"), Decimal("5"),
    )
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 3
    assert [(layer["status"], _dec(layer["qty_remaining"]), _dec(layer["value_remaining"])) for layer in layers] == [
        ("EXHAUSTED", Decimal("0"), Decimal("0")),
        ("EXHAUSTED", Decimal("0"), Decimal("0")),
        ("OPEN", Decimal("5"), Decimal("25")),
    ]
    assert [_dec(layer["unit_cost"]) for layer in layers] == [Decimal("4"), Decimal("6"), Decimal("5")]
    assert _dec(layers[2]["layer_seq"]) == Decimal("3")
    assert _dec(layers[2]["qty_original"]) == Decimal("5")
    _layer_projection(cost, layers)

    entry = await _assert_single_out_entry(
        db_session,
        ml_world,
        transaction_id=posted["transaction_id"],
        item_cost_id=cost["id"],
        qty="-15",
        value="-75",
        unit_cost="5",
    )
    assert str(entry["inventory_transaction_line_id"]) == str(lines[0]["line_id"])
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 2
    assert sorted(
        (_dec(row["layer_unit_cost"]), _dec(row["qty"]), _dec(row["value"])) for row in consumptions
    ) == [(Decimal("4"), Decimal("10"), Decimal("40")), (Decimal("6"), Decimal("10"), Decimal("60"))]
    for row in consumptions:
        assert str(row["cost_ledger_entry_id"]) == str(entry["id"])
        assert int(row["consumption_seq"]) == 1
        assert str(row["cost_layer_id"]) in {str(layers[0]["id"]), str(layers[1]["id"])}
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("20")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == Decimal("100")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_worksheet_multi_layer_average_target_zero_exhausts_all_layers(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    posted = await port.post_worksheet(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ws-zero-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-20",
                "movement_type": "WORKSHEET",
                "source_line_ref": "1",
            }
        ],
    )
    assert posted["status"] == "POSTED"
    assert _dec(posted["total_value_base"]) == Decimal("-100")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("0")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"])) == (Decimal("0"), Decimal("0"))
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 2
    assert all(layer["status"] == "EXHAUSTED" for layer in layers)
    assert all(
        _dec(layer["qty_remaining"]) == Decimal("0") and _dec(layer["value_remaining"]) == Decimal("0")
        for layer in layers
    )
    entry = await _assert_single_out_entry(
        db_session,
        ml_world,
        transaction_id=posted["transaction_id"],
        item_cost_id=cost["id"],
        qty="-20",
        value="-100",
        unit_cost="5",
    )
    lines = await _txn_lines(db_session, ml_world, posted["transaction_id"])
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 2
    assert all(str(row["cost_ledger_entry_id"]) == str(entry["id"]) for row in consumptions)
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("20")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == Decimal("100")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_worksheet_multi_layer_average_target_above_current_posts_positive_rollover(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """Target 25 on 20/100 averages at 5: one aggregate IN entry +5/+25; consumption links to it."""
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    posted = await port.post_worksheet(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ws-up-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "5",
                "movement_type": "WORKSHEET",
                "source_line_ref": "1",
            }
        ],
    )
    assert posted["status"] == "POSTED"
    assert _dec(posted["total_value_base"]) == Decimal("25")
    lines = await _txn_lines(db_session, ml_world, posted["transaction_id"])
    assert _dec(lines[0]["qty_base"]) == Decimal("5")
    assert _dec(lines[0]["value_base"]) == Decimal("25")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("25")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("25"), Decimal("125"), Decimal("5"),
    )
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 3
    assert all(layer["status"] == "EXHAUSTED" for layer in layers[:2])
    new_layer = layers[2]
    assert _dec(new_layer["layer_seq"]) == Decimal("3")
    assert new_layer["status"] == "OPEN"
    assert (
        _dec(new_layer["qty_original"]),
        _dec(new_layer["qty_remaining"]),
        _dec(new_layer["value_remaining"]),
        _dec(new_layer["unit_cost"]),
    ) == (Decimal("25"), Decimal("25"), Decimal("125"), Decimal("5"))
    _layer_projection(cost, layers)

    entries = await _entry_rows(db_session, ml_world, transaction_id=posted["transaction_id"])
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "IN"
    assert _dec(entry["qty_delta"]) == Decimal("5")
    assert _dec(entry["value_delta"]) == Decimal("25")
    assert _dec(entry["unit_cost"]) == Decimal("5")
    assert entry["layer_id"] is None
    assert entry["estimated"] is False
    assert str(entry["inventory_transaction_line_id"]) == str(lines[0]["line_id"])
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 2
    for row in consumptions:
        assert str(row["cost_ledger_entry_id"]) == str(entry["id"])  # linked to positive IN rollover
        assert int(row["consumption_seq"]) == 1
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("20")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == Decimal("100")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_worksheet_average_non_exact_average_keeps_item_and_layer_exact(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """3 units / 10 value (avg 3.333333333333), target 2: layer value == item value exactly."""
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="2", unit_cost="3")
    await _receipt(port, ml_world, item_id=item_id, qty="1", unit_cost="4")
    before = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(before["qty_on_hand"]),
        _dec(before["value_base"]),
        _dec(before["avg_cost"]),
    ) == (Decimal("3"), Decimal("10"), Decimal("3.333333333333"))
    posted = await port.post_worksheet(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ws-ne-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-1",
                "movement_type": "WORKSHEET",
                "source_line_ref": "1",
            }
        ],
    )
    assert posted["status"] == "POSTED"
    assert _dec(posted["total_value_base"]) == Decimal("-3.333333333334")
    lines = await _txn_lines(db_session, ml_world, posted["transaction_id"])
    assert _dec(lines[0]["qty_base"]) == Decimal("-1")
    assert _dec(lines[0]["value_base"]) == Decimal("-3.333333333334")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(cost["qty_on_hand"]),
        _dec(cost["value_base"]),
        _dec(cost["avg_cost"]),
    ) == (Decimal("2"), Decimal("6.666666666666"), Decimal("3.333333333333"))
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 3
    assert all(layer["status"] == "EXHAUSTED" for layer in layers[:2])
    assert [
        (
            _dec(layer["qty_original"]),
            _dec(layer["qty_remaining"]),
            _dec(layer["value_remaining"]),
            _dec(layer["unit_cost"]),
        )
        for layer in layers[2:]
    ] == [(Decimal("2"), Decimal("2"), Decimal("6.666666666666"), Decimal("3.333333333333"))]
    _layer_projection(cost, layers)
    entries = await _entry_rows(db_session, ml_world, transaction_id=posted["transaction_id"])
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert _dec(entry["qty_delta"]) == Decimal("-1")
    assert _dec(entry["value_delta"]) == Decimal("-3.333333333334")
    assert _dec(entry["unit_cost"]) == Decimal("3.333333333334")
    assert entry["layer_id"] is None
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 2
    assert sorted(
        (_dec(row["qty"]), _dec(row["value"])) for row in consumptions
    ) == [(Decimal("1"), Decimal("4")), (Decimal("2"), Decimal("6"))]
    assert all(str(row["cost_ledger_entry_id"]) == str(entry["id"]) for row in consumptions)
    all_entries = await _entry_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert sum((_dec(row["qty_delta"]) for row in all_entries), Decimal("0")) == Decimal("2")
    assert sum((_dec(row["value_delta"]) for row in all_entries), Decimal("0")) == Decimal("6.666666666666")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_reversal_of_averaged_worksheet_does_not_restore_history_and_carries_exact_value(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """Reversing an averaged T-08 restores 20/100 exactly via one new 15@5 layer (history stays lost)."""
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    posted = await port.post_worksheet(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ws-rev-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-15",
                "movement_type": "WORKSHEET",
                "source_line_ref": "1",
            }
        ],
    )
    assert _dec(posted["total_value_base"]) == Decimal("-75")
    reversal = await port.reverse(
        str(posted["transaction_id"]),
        reason="reverse averaged worksheet",
        idempotency_key=f"fs05ws-rev-txn-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    assert reversal["transaction_type"] == "T-08"
    assert str(reversal["reversal_of_transaction_id"]) == str(posted["transaction_id"])
    assert _dec(reversal["total_value_base"]) == Decimal("75")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("20")
    reversal_lines = await _txn_lines(db_session, ml_world, reversal["transaction_id"])
    assert len(reversal_lines) == 1
    assert _dec(reversal_lines[0]["qty_base"]) == Decimal("15")
    assert _dec(reversal_lines[0]["value_base"]) == Decimal("75")
    assert (await _txn_header(db_session, ml_world, reversal["transaction_id"]))["cost_estimated"] is False
    assert reversal_lines[0]["cost_estimated"] is False

    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("20"), Decimal("100"), Decimal("5"),
    )
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 4
    assert all(layer["status"] == "EXHAUSTED" for layer in layers[:2])
    assert [
        (
            int(layer["layer_seq"]),
            layer["status"],
            _dec(layer["qty_remaining"]),
            _dec(layer["value_remaining"]),
            _dec(layer["unit_cost"]),
        )
        for layer in layers
    ] == [
        (1, "EXHAUSTED", Decimal("0"), Decimal("0"), Decimal("4")),
        (2, "EXHAUSTED", Decimal("0"), Decimal("0"), Decimal("6")),
        (3, "OPEN", Decimal("5"), Decimal("25"), Decimal("5")),
        (4, "OPEN", Decimal("15"), Decimal("75"), Decimal("5")),
    ]
    _layer_projection(cost, layers)
    reversal_entry = next(
        row
        for row in await _entry_rows(db_session, ml_world, item_cost_id=cost["id"])
        if str(row["inventory_transaction_line_id"]) == str(reversal_lines[0]["line_id"])
    )
    assert reversal_entry["movement_type"] == "IN"
    assert _dec(reversal_entry["qty_delta"]) == Decimal("15")
    assert _dec(reversal_entry["value_delta"]) == Decimal("75")
    assert _dec(reversal_entry["unit_cost"]) == Decimal("5")
    assert str(reversal_entry["layer_id"]) == str(layers[3]["id"])
    assert reversal_entry["estimated"] is False
    all_entries = await _entry_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert sum((_dec(row["qty_delta"]) for row in all_entries), Decimal("0")) == Decimal("20")
    assert sum((_dec(row["value_delta"]) for row in all_entries), Decimal("0")) == Decimal("100")
    assert len(await _consumption_rows(db_session, ml_world, item_cost_id=cost["id"])) == 2


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_reversal_of_non_exact_averaged_worksheet_restores_exact_original_value(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """3/10 average: T-08 target 2 (-1/-3.333333333334) reversed restores item 3 / 10 exactly."""
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="2", unit_cost="3")
    await _receipt(port, ml_world, item_id=item_id, qty="1", unit_cost="4")
    posted = await port.post_worksheet(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ws-nerev-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-1",
                "movement_type": "WORKSHEET",
                "source_line_ref": "1",
            }
        ],
    )
    assert _dec(posted["total_value_base"]) == Decimal("-3.333333333334")
    reversal = await port.reverse(
        str(posted["transaction_id"]),
        reason="reverse non-exact averaged worksheet",
        idempotency_key=f"fs05ws-nerev-txn-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    assert _dec(reversal["total_value_base"]) == Decimal("3.333333333334")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("3")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(cost["qty_on_hand"]),
        _dec(cost["value_base"]),
        _dec(cost["avg_cost"]),
    ) == (Decimal("3"), Decimal("10"), Decimal("3.333333333333"))
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert len(layers) == 4
    assert all(layer["status"] == "EXHAUSTED" for layer in layers[:2])
    assert [
        (
            int(layer["layer_seq"]),
            layer["status"],
            _dec(layer["qty_remaining"]),
            _dec(layer["value_remaining"]),
            _dec(layer["unit_cost"]),
        )
        for layer in layers[2:]
    ] == [
        (3, "OPEN", Decimal("2"), Decimal("6.666666666666"), Decimal("3.333333333333")),
        (4, "OPEN", Decimal("1"), Decimal("3.333333333334"), Decimal("3.333333333334")),
    ]
    _layer_projection(cost, layers)
    assert sum((_dec(layer["value_remaining"]) for layer in layers), Decimal("0")) == Decimal("10")
    all_entries = await _entry_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert sum((_dec(row["qty_delta"]) for row in all_entries), Decimal("0")) == Decimal("3")
    assert sum((_dec(row["value_delta"]) for row in all_entries), Decimal("0")) == Decimal("10.000000000000")
    assert len(await _consumption_rows(db_session, ml_world, item_cost_id=cost["id"])) == 2


# --------------------------------------------------------------------------- consumption seq ----
async def test_consumption_sequence_is_per_layer_and_monotonic_in_one_transaction(
    db_session: Any, ml_world: dict[str, Any]
) -> None:
    item_id = await _item(db_session, ml_world, "FIFO")
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")

    first = await _adjust(port, ml_world, item_id=item_id, qty="-15")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=cost["id"],
        expected={Decimal("4"): (Decimal("0"), Decimal("0"), "EXHAUSTED"), Decimal("6"): (Decimal("5"), Decimal("30"), "OPEN")},
    )
    first_lines = await _txn_lines(db_session, ml_world, first["transaction_id"])
    first_entry = await _assert_single_out_entry(
        db_session,
        ml_world,
        transaction_id=first["transaction_id"],
        item_cost_id=cost["id"],
        qty="-15",
        value="-70",
        unit_cost="4.666666666667",
    )
    rows = await _consumption_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert [(row["layer_seq"], int(row["consumption_seq"]), _dec(row["qty"]), _dec(row["value"])) for row in rows] == [
        (1, 1, Decimal("10"), Decimal("40")),
        (2, 1, Decimal("5"), Decimal("30")),
    ]
    assert all(str(row["cost_ledger_entry_id"]) == str(first_entry["id"]) for row in rows)
    assert all(str(row["consuming_transaction_line_id"]) == str(first_lines[0]["line_id"]) for row in rows)
    layer2_id = layers[1]["id"]

    second = await _adjust(port, ml_world, item_id=item_id, qty="-2")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(cost["qty_on_hand"]) == Decimal("3")
    assert _dec(cost["value_base"]) == Decimal("18")
    second_lines = await _txn_lines(db_session, ml_world, second["transaction_id"])
    second_entries = await _entry_rows(db_session, ml_world, transaction_id=second["transaction_id"])
    assert len(second_entries) == 1
    second_entry = second_entries[0]
    assert second_entry["movement_type"] == "OUT"
    assert _dec(second_entry["qty_delta"]) == Decimal("-2")
    assert _dec(second_entry["value_delta"]) == Decimal("-12")
    assert _dec(second_entry["unit_cost"]) == Decimal("6")
    assert str(second_entry["layer_id"]) == str(layer2_id)
    assert second_entry["estimated"] is False

    rows = await _consumption_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert [(row["layer_seq"], int(row["consumption_seq"]), _dec(row["qty"]), _dec(row["value"])) for row in rows] == [
        (1, 1, Decimal("10"), Decimal("40")),
        (2, 1, Decimal("5"), Decimal("30")),
        (2, 2, Decimal("2"), Decimal("12")),
    ]
    second_row = next(row for row in rows if row["layer_seq"] == 2 and int(row["consumption_seq"]) == 2)
    assert str(second_row["cost_ledger_entry_id"]) == str(second_entry["id"])
    assert str(second_row["consuming_transaction_line_id"]) == str(second_lines[0]["line_id"])

    third = await _adjust(port, ml_world, item_id=item_id, qty="-3")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(cost["qty_on_hand"]) == Decimal("0")
    assert _dec(cost["value_base"]) == Decimal("0")
    layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=cost["id"],
        expected={Decimal("4"): (Decimal("0"), Decimal("0"), "EXHAUSTED"), Decimal("6"): (Decimal("0"), Decimal("0"), "EXHAUSTED")},
    )
    third_lines = await _txn_lines(db_session, ml_world, third["transaction_id"])
    third_entries = await _entry_rows(db_session, ml_world, transaction_id=third["transaction_id"])
    assert len(third_entries) == 1
    third_entry = third_entries[0]
    assert third_entry["movement_type"] == "OUT"
    assert _dec(third_entry["qty_delta"]) == Decimal("-3")
    assert _dec(third_entry["value_delta"]) == Decimal("-18")
    assert _dec(third_entry["unit_cost"]) == Decimal("6")
    assert str(third_entry["layer_id"]) == str(layer2_id)
    rows = await _consumption_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert [(row["layer_seq"], int(row["consumption_seq"]), _dec(row["qty"]), _dec(row["value"])) for row in rows] == [
        (1, 1, Decimal("10"), Decimal("40")),
        (2, 1, Decimal("5"), Decimal("30")),
        (2, 2, Decimal("2"), Decimal("12")),
        (2, 3, Decimal("3"), Decimal("18")),
    ]
    third_row = next(row for row in rows if int(row["consumption_seq"]) == 3)
    assert str(third_row["cost_ledger_entry_id"]) == str(third_entry["id"])
    assert str(third_row["consuming_transaction_line_id"]) == str(third_lines[0]["line_id"])
    assert sum((_dec(row["qty"]) for row in rows), Decimal("0")) == Decimal("20")
    assert sum((_dec(row["value"]) for row in rows), Decimal("0")) == Decimal("100")
    assert [layer["id"] for layer in layers] == [rows[0]["cost_layer_id"], layer2_id]


# --------------------------------------------------------------------------- revalue/landed -----
async def test_revalue_and_landed_cost_persist_layer_values_for_fifo(
    db_session: Any, ml_world: dict[str, Any]
) -> None:
    item_id = await _item(db_session, ml_world, "FIFO")
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("20"),
        Decimal("100"),
        Decimal("5"),
    )

    # T-24 revaluation +20 allocates proportionally to remaining layer value: +8 / +12.
    reval = await port.post_revaluation(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ml-reval-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "0",
                "value_base": "20",
            }
        ],
    )
    assert reval["status"] == "POSTED"
    assert _dec(reval["total_value_base"]) == Decimal("20")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("20"),
        Decimal("120"),
        Decimal("6"),
    )
    layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=cost["id"],
        expected={
            Decimal("4.8"): (Decimal("10"), Decimal("48"), "OPEN"),
            Decimal("7.2"): (Decimal("10"), Decimal("72"), "OPEN"),
        },
    )
    _layer_projection(cost, layers)
    reval_entries = await _entry_rows(db_session, ml_world, transaction_id=reval["transaction_id"])
    assert len(reval_entries) == 1
    assert reval_entries[0]["movement_type"] == "REVALUE"
    assert _dec(reval_entries[0]["qty_delta"]) == Decimal("0")
    assert _dec(reval_entries[0]["value_delta"]) == Decimal("20")
    assert reval_entries[0]["layer_id"] is None
    reval_lines = await _txn_lines(db_session, ml_world, reval["transaction_id"])
    assert len(reval_lines) == 1 and reval_lines[0]["cost_estimated"] is False
    assert (await _txn_header(db_session, ml_world, reval["transaction_id"]))["cost_estimated"] is False

    # T-26 landed cost +10 allocates by current value 48/72 -> +4 / +6.
    landed = await port.post_landed_cost(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ml-landed-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "0",
                "value_base": "10",
            }
        ],
    )
    assert landed["status"] == "POSTED"
    assert _dec(landed["total_value_base"]) == Decimal("10")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("20"),
        Decimal("130"),
        Decimal("6.5"),
    )
    layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=cost["id"],
        expected={
            Decimal("5.2"): (Decimal("10"), Decimal("52"), "OPEN"),
            Decimal("7.8"): (Decimal("10"), Decimal("78"), "OPEN"),
        },
    )
    _layer_projection(cost, layers)
    landed_entries = await _entry_rows(db_session, ml_world, transaction_id=landed["transaction_id"])
    assert len(landed_entries) == 1
    assert landed_entries[0]["movement_type"] == "LANDED"
    assert _dec(landed_entries[0]["qty_delta"]) == Decimal("0")
    assert _dec(landed_entries[0]["value_delta"]) == Decimal("10")
    landed_lines = await _txn_lines(db_session, ml_world, landed["transaction_id"])
    assert len(landed_lines) == 1 and landed_lines[0]["cost_estimated"] is False
    assert (await _txn_header(db_session, ml_world, landed["transaction_id"]))["cost_estimated"] is False

    # A negative landed cost reversal reduces layer values proportionally back to 48 / 72.
    landed_back = await port.post_landed_cost(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05ml-landed-rev-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "0",
                "value_base": "-10",
            }
        ],
    )
    assert landed_back["status"] == "POSTED"
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (_dec(cost["qty_on_hand"]), _dec(cost["value_base"]), _dec(cost["avg_cost"])) == (
        Decimal("20"),
        Decimal("120"),
        Decimal("6"),
    )
    layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=cost["id"],
        expected={
            Decimal("4.8"): (Decimal("10"), Decimal("48"), "OPEN"),
            Decimal("7.2"): (Decimal("10"), Decimal("72"), "OPEN"),
        },
    )
    _layer_projection(cost, layers)


# --------------------------------------------------------------------------- estimated ----------
async def test_multi_layer_estimated_remainder_posts_aggregate_entry_with_layer_consumption_trail(
    db_session: Any, ml_world: dict[str, Any]
) -> None:
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (:id, :t, 'inventory', 'negative_inventory_policy', '\"WARN\"'::jsonb, 'string', false)"
        ),
        {"id": uuid.uuid4(), "t": ml_world["tenant_id"]},
    )
    item_id = await _item(db_session, ml_world, "FIFO")
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="5", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="5", unit_cost="10")  # last purchase price = 10
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("10")

    # Layers 5@4 (20) + 5@10 (50) cover 10 of 12; the 2-unit remainder is estimated at 10 -> 20.
    result = await _adjust(port, ml_world, item_id=item_id, qty="-12")
    assert result["status"] == "POSTED"
    assert "NEGATIVE_INVENTORY_WARN_POLICY" in result["warnings"]
    assert _dec(result["total_value_base"]) == Decimal("-90")
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    assert len(lines) == 1
    assert _dec(lines[0]["qty_base"]) == Decimal("-12")
    assert _dec(lines[0]["value_base"]) == Decimal("-90")
    header = await _txn_header(db_session, ml_world, result["transaction_id"])
    assert header["cost_estimated"] is True
    assert lines[0]["cost_estimated"] is True
    ledger_rows = await _stock_ledger_rows(db_session, ml_world, result["transaction_id"])
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["cost_estimated"] is True
    dto_row = StockLedgerRow.model_validate(ledger_rows[0])
    assert dto_row.cost_estimated is True
    assert dto_row.model_dump(mode="json")["cost_estimated"] is True

    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("-2")
    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(cost["qty_on_hand"]) == Decimal("-2")
    assert _dec(cost["value_base"]) == Decimal("-20")
    assert cost["status"] == "UNDERWATER"
    layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=cost["id"],
        expected={
            Decimal("4"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
            Decimal("10"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
        },
    )

    entries = await _entry_rows(db_session, ml_world, transaction_id=result["transaction_id"])
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert _dec(entry["qty_delta"]) == Decimal("-12")
    assert _dec(entry["value_delta"]) == Decimal("-90")
    assert _dec(entry["unit_cost"]) == Decimal("7.5")  # 90 / 12 weighted average incl. estimate
    assert entry["layer_id"] is None
    assert entry["estimated"] is True
    assert entry["rounding_residual"] is False
    assert str(entry["inventory_transaction_line_id"]) == str(lines[0]["line_id"])

    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 2
    assert [(int(row["consumption_seq"]), _dec(row["layer_unit_cost"]), _dec(row["qty"]), _dec(row["value"])) for row in consumptions] == [
        (1, Decimal("4"), Decimal("5"), Decimal("20")),
        (1, Decimal("10"), Decimal("5"), Decimal("50")),
    ]
    assert all(str(row["cost_ledger_entry_id"]) == str(entry["id"]) for row in consumptions)
    # Consumption trail records only the layer portion (10/70); the 2-unit estimate is in the entry.
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("10")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == Decimal("70")
    assert [layer["id"] for layer in layers] == [row["cost_layer_id"] for row in consumptions]


# --------------------------------------------------------------------------- review 20 residuals --
async def test_partial_single_layer_on_exact_carry_destination_uses_value_ratio_split(
    db_session: Any, ml_world: dict[str, Any]
) -> None:
    """Review 20 note 1: partial take of an exact-carry layer splits by the FS-05 §5.4 value ratio.

    FIFO receipts 10@4 + 10@6, transfer 15 -> destination layer 15 @ unit 4.666666666667 with exact
    value 70. Adjusting -3 on the destination consumes q12(70 × 3 / 15) = 14 exactly (the pre-fix
    formula q12(3 × 4.666666666667) gave 14.000000000001), leaving layer 12 / 56 exactly.
    """
    item_id = await _item(db_session, ml_world, "FIFO")
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")
    destination = await _insert_location(
        db_session, ml_world["tenant_id"], code=f"FS05PR-DEST-{uuid.uuid4().hex[:5]}"
    )
    transfer = await port.post_transfer(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05pr-trf-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-15",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(destination),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "15",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    assert transfer["status"] == "POSTED"
    assert _dec(transfer["total_value_base"]) == Decimal("0")
    dest_cost_before = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    dest_layers_before = await _layer_rows(db_session, ml_world, dest_cost_before["id"])
    assert len(dest_layers_before) == 1
    dest_layer_before = dest_layers_before[0]
    assert (
        _dec(dest_layer_before["qty_remaining"]),
        _dec(dest_layer_before["value_remaining"]),
        _dec(dest_layer_before["unit_cost"]),
    ) == (Decimal("15"), Decimal("70"), Decimal("4.666666666667"))
    # Demonstrate non-vacuously that the pre-fix formula would have drifted by 1e-12.
    assert q12(Decimal("3") * _dec(dest_layer_before["unit_cost"])) == Decimal("14.000000000001")

    adjusted = await _adjust(port, ml_world, item_id=item_id, qty="-3", location_id=destination)
    assert adjusted["status"] == "POSTED"
    assert adjusted["transaction_type"] == "T-07"
    assert _dec(adjusted["total_value_base"]) == Decimal("-14")  # not -14.000000000001
    lines = await _txn_lines(db_session, ml_world, adjusted["transaction_id"])
    assert len(lines) == 1
    assert _dec(lines[0]["qty_base"]) == Decimal("-3")
    assert _dec(lines[0]["value_base"]) == Decimal("-14")

    dest_cost = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert (
        _dec(dest_cost["qty_on_hand"]),
        _dec(dest_cost["value_base"]),
        _dec(dest_cost["avg_cost"]),
    ) == (Decimal("12"), Decimal("56"), Decimal("4.666666666667"))
    dest_layers = await _layer_rows(db_session, ml_world, dest_cost["id"])
    assert len(dest_layers) == 1
    dest_layer = dest_layers[0]
    assert (
        _dec(dest_layer["qty_original"]),
        _dec(dest_layer["qty_remaining"]),
        _dec(dest_layer["value_remaining"]),
        _dec(dest_layer["unit_cost"]),
        dest_layer["status"],
        dest_layer["estimated"],
    ) == (Decimal("15"), Decimal("12"), Decimal("56"), Decimal("4.666666666667"), "OPEN", False)
    _layer_projection(dest_cost, dest_layers)

    entries = await _entry_rows(db_session, ml_world, transaction_id=adjusted["transaction_id"])
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert _dec(entry["qty_delta"]) == Decimal("-3")
    assert _dec(entry["value_delta"]) == Decimal("-14")
    assert _dec(entry["unit_cost"]) == Decimal("4.666666666667")
    assert str(entry["layer_id"]) == str(dest_layer["id"])
    assert entry["estimated"] is False
    assert entry["rounding_residual"] is False
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 1
    assert _dec(consumptions[0]["qty"]) == Decimal("3")
    assert _dec(consumptions[0]["value"]) == Decimal("14")  # not 14.000000000001
    assert str(consumptions[0]["cost_ledger_entry_id"]) == str(entry["id"])
    # INV-11: consumed 14 + remaining 56 == original layer value 70 exactly.
    assert _dec(entry["value_delta"]) * -1 + _dec(dest_layer["value_remaining"]) == Decimal("70")
    # The source side of the transfer is unchanged (5 / 30 / 6; layers exhausted/open).
    source_cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost["qty_on_hand"]),
        _dec(source_cost["value_base"]),
        _dec(source_cost["avg_cost"]),
    ) == (Decimal("5"), Decimal("30"), Decimal("6"))
    source_layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=source_cost["id"],
        expected={
            Decimal("4"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
            Decimal("6"): (Decimal("5"), Decimal("30"), "OPEN"),
        },
    )
    _layer_projection(source_cost, source_layers)
    assert await _on_hand(db_session, ml_world, item_id=item_id, location_id=destination) == Decimal("12")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("5")


async def test_revalued_single_layer_partial_outbound_uses_value_ratio_split(
    db_session: Any, ml_world: dict[str, Any]
) -> None:
    """Review 20 note 1 weighted layer: receipt 3@2.5, revalue +2.5 -> 3 / 10 @ unit 3.333333333333.

    Adjusting -2 consumes q12(10 × 2 / 3) = 6.666666666667 exactly, leaving 1 / 3.333333333333
    (the pre-fix q12(2 × 3.333333333333) gave 6.666666666666 and remainder 3.333333333334).
    """
    item_id = await _item(db_session, ml_world, "FIFO")
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="3", unit_cost="2.5")
    reval = await port.post_revaluation(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05pr-reval-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "0",
                "value_base": "2.5",
            }
        ],
    )
    assert reval["status"] == "POSTED"
    assert _dec(reval["total_value_base"]) == Decimal("2.5")
    before = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(before["qty_on_hand"]),
        _dec(before["value_base"]),
        _dec(before["avg_cost"]),
    ) == (Decimal("3"), Decimal("10"), Decimal("3.333333333333"))
    layers_before = await _layer_rows(db_session, ml_world, before["id"])
    assert len(layers_before) == 1
    weighted = layers_before[0]
    assert (
        _dec(weighted["qty_remaining"]),
        _dec(weighted["value_remaining"]),
        _dec(weighted["unit_cost"]),
    ) == (Decimal("3"), Decimal("10"), Decimal("3.333333333333"))
    # Demonstrate non-vacuously that the pre-fix formula would have drifted by 1e-12.
    assert q12(Decimal("2") * _dec(weighted["unit_cost"])) == Decimal("6.666666666666")

    adjusted = await _adjust(port, ml_world, item_id=item_id, qty="-2")
    assert adjusted["status"] == "POSTED"
    assert _dec(adjusted["total_value_base"]) == Decimal("-6.666666666667")
    lines = await _txn_lines(db_session, ml_world, adjusted["transaction_id"])
    assert len(lines) == 1
    assert _dec(lines[0]["qty_base"]) == Decimal("-2")
    assert _dec(lines[0]["value_base"]) == Decimal("-6.666666666667")

    after = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(after["qty_on_hand"]),
        _dec(after["value_base"]),
        _dec(after["avg_cost"]),
    ) == (Decimal("1"), Decimal("3.333333333333"), Decimal("3.333333333333"))
    layers = await _layer_rows(db_session, ml_world, after["id"])
    assert len(layers) == 1
    layer = layers[0]
    assert (
        _dec(layer["qty_remaining"]),
        _dec(layer["value_remaining"]),
        _dec(layer["unit_cost"]),
        layer["status"],
    ) == (Decimal("1"), Decimal("3.333333333333"), Decimal("3.333333333333"), "OPEN")
    _layer_projection(after, layers)

    entries = await _entry_rows(db_session, ml_world, transaction_id=adjusted["transaction_id"])
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert _dec(entry["qty_delta"]) == Decimal("-2")
    assert _dec(entry["value_delta"]) == Decimal("-6.666666666667")
    assert _dec(entry["unit_cost"]) == Decimal("3.333333333334")
    assert str(entry["layer_id"]) == str(layer["id"])
    assert entry["estimated"] is False
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=lines[0]["line_id"])
    assert len(consumptions) == 1
    assert _dec(consumptions[0]["qty"]) == Decimal("2")
    assert _dec(consumptions[0]["value"]) == Decimal("6.666666666667")
    assert str(consumptions[0]["cost_ledger_entry_id"]) == str(entry["id"])
    # INV-11: consumed 6.666666666667 + remaining 3.333333333333 == revalued layer value 10 exactly;
    # INV-10: all entries (receipt 7.5 + revalue 2.5 - outbound 6.666666666667) replay to item_cost.
    assert _dec(entry["value_delta"]) * -1 + _dec(layer["value_remaining"]) == Decimal("10")
    all_entries = await _entry_rows(db_session, ml_world, item_cost_id=after["id"])
    assert sum((_dec(row["qty_delta"]) for row in all_entries), Decimal("0")) == Decimal("1")
    assert sum((_dec(row["value_delta"]) for row in all_entries), Decimal("0")) == Decimal("3.333333333333")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("1")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_warn_negative_transfer_propagates_estimated_flag_to_destination_entry_and_layer(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """Review 20 note 3: WARN negative/underwater source outbound -> dest IN entry + layer estimated.

    Receipts 5@4 + 5@10 (last purchase price 10); a T-09 transfer of 12 consumes both layers (70) and
    estimates the 2-unit remainder at 10 (20) -> source OUT -12/-90 unit 7.5 ``estimated=true``. The
    destination IN leg carries the exact value 90 AND the estimated flag: dest IN entry and layer are
    ``estimated=true``; the T-09 header stays 0 exactly.
    """
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (:id, :t, 'inventory', 'negative_inventory_policy', '\"WARN\"'::jsonb, 'string', false)"
        ),
        {"id": uuid.uuid4(), "t": ml_world["tenant_id"]},
    )
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    first_receipt = await _receipt(port, ml_world, item_id=item_id, qty="5", unit_cost="4")
    second_receipt = await _receipt(
        port, ml_world, item_id=item_id, qty="5", unit_cost="10"
    )  # last purchase price = 10
    # Normal exact receipts never persist the estimated flag on header/line/reporting row.
    for receipt in (first_receipt, second_receipt):
        assert (await _txn_header(db_session, ml_world, receipt["transaction_id"]))["cost_estimated"] is False
        receipt_lines = await _txn_lines(db_session, ml_world, receipt["transaction_id"])
        assert receipt_lines and all(row["cost_estimated"] is False for row in receipt_lines)
    destination = await _insert_location(
        db_session, ml_world["tenant_id"], code=f"FS05WARN-DEST-{uuid.uuid4().hex[:5]}"
    )

    result = await port.post_transfer(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05warn-trf-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-12",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(destination),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "12",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    assert result["status"] == "POSTED"
    assert result["transaction_type"] == "T-09"
    assert "NEGATIVE_INVENTORY_WARN_POLICY" in result["warnings"]
    assert _dec(result["total_qty_base"]) == Decimal("0")
    assert _dec(result["total_value_base"]) == Decimal("0")  # exact carry: -90 / +90
    header = await _txn_header(db_session, ml_world, result["transaction_id"])
    assert header["cost_estimated"] is True
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    assert len(lines) == 2
    assert all(row["cost_estimated"] is True for row in lines)
    source_line = next(row for row in lines if row["location_id"] == ml_world["location_id"])
    dest_line = next(row for row in lines if row["location_id"] == destination)
    assert _dec(source_line["qty_base"]) == Decimal("-12")
    assert _dec(source_line["value_base"]) == Decimal("-90")
    assert _dec(dest_line["qty_base"]) == Decimal("12")
    assert _dec(dest_line["value_base"]) == Decimal("90")
    assert _dec(source_line["value_base"]) + _dec(dest_line["value_base"]) == Decimal("0")

    source_cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost["qty_on_hand"]),
        _dec(source_cost["value_base"]),
        source_cost["status"],
    ) == (Decimal("-2"), Decimal("-20"), "UNDERWATER")
    source_layers = await _assert_layers(
        db_session,
        ml_world,
        item_cost_id=source_cost["id"],
        expected={
            Decimal("4"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
            Decimal("10"): (Decimal("0"), Decimal("0"), "EXHAUSTED"),
        },
    )
    assert all(layer["estimated"] is False for layer in source_layers)

    dest_cost = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert (
        _dec(dest_cost["qty_on_hand"]),
        _dec(dest_cost["value_base"]),
        _dec(dest_cost["avg_cost"]),
    ) == (Decimal("12"), Decimal("90"), Decimal("7.5"))
    dest_layers = await _layer_rows(db_session, ml_world, dest_cost["id"])
    assert len(dest_layers) == 1
    dest_layer = dest_layers[0]
    assert (
        _dec(dest_layer["qty_original"]),
        _dec(dest_layer["qty_remaining"]),
        _dec(dest_layer["value_remaining"]),
        _dec(dest_layer["unit_cost"]),
        dest_layer["status"],
    ) == (Decimal("12"), Decimal("12"), Decimal("90"), Decimal("7.5"), "OPEN")
    assert dest_layer["estimated"] is True
    _layer_projection(dest_cost, dest_layers)

    entries = await _entry_rows(db_session, ml_world, transaction_id=result["transaction_id"])
    assert len(entries) == 2
    out_entry = next(row for row in entries if row["movement_type"] == "OUT")
    in_entry = next(row for row in entries if row["movement_type"] == "IN")
    assert str(out_entry["inventory_transaction_line_id"]) == str(source_line["line_id"])
    assert (
        _dec(out_entry["qty_delta"]),
        _dec(out_entry["value_delta"]),
        _dec(out_entry["unit_cost"]),
        out_entry["estimated"],
    ) == (Decimal("-12"), Decimal("-90"), Decimal("7.5"), True)
    assert out_entry["layer_id"] is None
    assert str(in_entry["inventory_transaction_line_id"]) == str(dest_line["line_id"])
    assert (
        _dec(in_entry["qty_delta"]),
        _dec(in_entry["value_delta"]),
        _dec(in_entry["unit_cost"]),
        in_entry["estimated"],
    ) == (Decimal("12"), Decimal("90"), Decimal("7.5"), True)
    assert str(in_entry["layer_id"]) == str(dest_layer["id"])

    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=source_line["line_id"])
    assert len(consumptions) == 2
    assert all(str(row["cost_ledger_entry_id"]) == str(out_entry["id"]) for row in consumptions)
    # Consumption trail records only the layer portion (10 / 70); the 2-unit estimate is in the entry.
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("10")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == Decimal("70")
    assert await _consumption_rows(db_session, ml_world, consuming_line_id=dest_line["line_id"]) == []
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("-2")
    assert await _on_hand(db_session, ml_world, item_id=item_id, location_id=destination) == Decimal("12")
    ledger_rows = await _stock_ledger_rows(db_session, ml_world, result["transaction_id"])
    assert len(ledger_rows) == 2
    assert all(row["cost_estimated"] is True for row in ledger_rows)
    dto_rows = [StockLedgerRow.model_validate(row) for row in ledger_rows]
    assert all(row.cost_estimated is True for row in dto_rows)
    assert all(row.model_dump(mode="json")["cost_estimated"] is True for row in dto_rows)


async def test_estimated_outbound_persists_cost_estimated_and_reversal_leg_stays_false(
    db_session: Any, ml_world: dict[str, Any]
) -> None:
    """FS-04 §5.10 / FS-05 §5.4: estimated posting persists header/line/V-01 flag; inbound reversal false.

    WARN receipts 5@4 + 5@10 then adjustment -12: the outbound uses the 2-unit estimated remainder at
    last purchase price 10, so the ``inventory_transaction`` header and its line, plus the reporting
    ``v_stock_ledger`` row / typed ``StockLedgerRow`` DTO, carry ``cost_estimated=true``. Reversing
    that estimate-only adjustment creates a single **inbound** REVERSAL leg, which keeps its prior
    non-estimated behavior (scope: paired TRANSFER inbound only), so the reversal header/line/V-01
    row stay false while the original append-only posting remains true. The separate T-09 reversal
    case (whose OUT leg consumes an inherited estimated destination layer) is pinned by
    ``test_reversal_of_estimated_transfer_keeps_layer_estimated_semantics``.
    """
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (:id, :t, 'inventory', 'negative_inventory_policy', '\"WARN\"'::jsonb, 'string', false)"
        ),
        {"id": uuid.uuid4(), "t": ml_world["tenant_id"]},
    )
    item_id = await _item(db_session, ml_world, "FIFO")
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="5", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="5", unit_cost="10")

    result = await _adjust(port, ml_world, item_id=item_id, qty="-12")
    assert result["status"] == "POSTED"
    assert "NEGATIVE_INVENTORY_WARN_POLICY" in result["warnings"]
    header = await _txn_header(db_session, ml_world, result["transaction_id"])
    assert header["cost_estimated"] is True
    lines = await _txn_lines(db_session, ml_world, result["transaction_id"])
    assert len(lines) == 1
    assert lines[0]["cost_estimated"] is True
    ledger_rows = await _stock_ledger_rows(db_session, ml_world, result["transaction_id"])
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["line_id"] == lines[0]["line_id"]
    assert ledger_rows[0]["cost_estimated"] is True
    dto_row = StockLedgerRow.model_validate(ledger_rows[0])
    assert dto_row.cost_estimated is True
    assert dto_row.model_dump(mode="json")["cost_estimated"] is True

    reversal = await port.reverse(
        str(result["transaction_id"]),
        reason="reverse estimated adjustment",
        idempotency_key=f"fs05est-rev-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    rev_header = await _txn_header(db_session, ml_world, reversal["transaction_id"])
    assert rev_header["cost_estimated"] is False
    rev_lines = await _txn_lines(db_session, ml_world, reversal["transaction_id"])
    assert len(rev_lines) == 1
    assert rev_lines[0]["cost_estimated"] is False
    rev_ledger_rows = await _stock_ledger_rows(db_session, ml_world, reversal["transaction_id"])
    assert len(rev_ledger_rows) == 1
    assert rev_ledger_rows[0]["cost_estimated"] is False
    assert StockLedgerRow.model_validate(rev_ledger_rows[0]).cost_estimated is False
    # The original estimated posting's persisted flag is unchanged (append-only ledger).
    assert (await _txn_header(db_session, ml_world, result["transaction_id"]))["cost_estimated"] is True


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_reversal_of_estimated_transfer_keeps_layer_estimated_semantics(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """Review 21 M1 pinning test: reversing an estimated T-09 keeps layer-estimated semantics.

    WARN receipts 5@4 + 5@10 -> T-09 transfer 12: source OUT -12/-90 ``estimated=true`` (both layers
    consumed + 2-unit estimated remainder at last purchase price 10), source item_cost -2/-20
    UNDERWATER, destination layer 12/90 ``estimated=true``. Reversing the T-09:
    * reversal header ``cost_estimated=true`` (OR of its lines) and ``total_value_base == 0`` exactly;
    * source inbound REVERSAL leg (raw_type REVERSAL, qty +12) carries the exact reversed value 90
      and is NOT estimated (``exact_inbound_estimated`` is paired-TRANSFER-inbound only);
    * destination OUT reversal leg consumes the estimated destination layer, so the engine's
      pre-existing layer-estimated rule marks its line/entry ``estimated=true`` (no code change);
    * V-01 reads the transaction header flag, so both reversal rows show ``cost_estimated=true``
      even though only the destination outbound line is estimated;
    * destination is zeroed (item_cost 0/0, layer EXHAUSTED 0/0, ``estimated`` flag preserved),
      source item_cost is restored to 10/70/avg 7, and the original transfer transaction rows and
      original source layers stay unchanged (append-only).
    """
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (:id, :t, 'inventory', 'negative_inventory_policy', '\"WARN\"'::jsonb, 'string', false)"
        ),
        {"id": uuid.uuid4(), "t": ml_world["tenant_id"]},
    )
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    await _receipt(port, ml_world, item_id=item_id, qty="5", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="5", unit_cost="10")  # last purchase price = 10
    destination = await _insert_location(
        db_session, ml_world["tenant_id"], code=f"FS05REVEST-DEST-{uuid.uuid4().hex[:5]}"
    )
    transfer = await port.post_transfer(
        transaction_date=DAY,
        source_doc_type=None,
        source_doc_id=None,
        idempotency_key=f"fs05revest-trf-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(ml_world["location_id"]),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "-12",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(destination),
                "inventory_status_id": str(ml_world["status_id"]),
                "qty": "12",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    assert transfer["status"] == "POSTED"
    assert "NEGATIVE_INVENTORY_WARN_POLICY" in transfer["warnings"]
    assert _dec(transfer["total_value_base"]) == Decimal("0")
    transfer_header_before = await _txn_header(db_session, ml_world, transfer["transaction_id"])
    assert transfer_header_before["cost_estimated"] is True
    transfer_lines_before = await _txn_lines(db_session, ml_world, transfer["transaction_id"])
    assert len(transfer_lines_before) == 2
    assert all(row["cost_estimated"] is True for row in transfer_lines_before)
    transfer_entries_before = await _entry_rows(
        db_session, ml_world, transaction_id=transfer["transaction_id"]
    )
    assert len(transfer_entries_before) == 2
    assert all(row["estimated"] is True for row in transfer_entries_before)

    dest_cost_before = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert (_dec(dest_cost_before["qty_on_hand"]), _dec(dest_cost_before["value_base"])) == (
        Decimal("12"),
        Decimal("90"),
    )
    dest_layers_before = await _layer_rows(db_session, ml_world, dest_cost_before["id"])
    assert len(dest_layers_before) == 1
    dest_layer_before = dest_layers_before[0]
    assert (
        dest_layer_before["status"],
        _dec(dest_layer_before["qty_remaining"]),
        _dec(dest_layer_before["value_remaining"]),
        _dec(dest_layer_before["unit_cost"]),
        dest_layer_before["estimated"],
    ) == ("OPEN", Decimal("12"), Decimal("90"), Decimal("7.5"), True)
    source_cost_before = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost_before["qty_on_hand"]),
        _dec(source_cost_before["value_base"]),
        source_cost_before["status"],
    ) == (Decimal("-2"), Decimal("-20"), "UNDERWATER")

    reversal = await port.reverse(
        str(transfer["transaction_id"]),
        reason="reverse estimated transfer",
        idempotency_key=f"fs05revest-rev-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    assert reversal["transaction_type"] == "T-09"
    assert str(reversal["reversal_of_transaction_id"]) == str(transfer["transaction_id"])
    assert _dec(reversal["total_qty_base"]) == Decimal("0")
    assert _dec(reversal["total_value_base"]) == Decimal("0")  # exact, no 5e-12 drift

    rev_header = await _txn_header(db_session, ml_world, reversal["transaction_id"])
    assert rev_header["cost_estimated"] is True
    rev_lines = await _txn_lines(db_session, ml_world, reversal["transaction_id"])
    assert len(rev_lines) == 2
    source_rev_line = next(row for row in rev_lines if row["location_id"] == ml_world["location_id"])
    dest_rev_line = next(row for row in rev_lines if row["location_id"] == destination)
    assert source_rev_line["movement_type"] == "REVERSAL"
    assert dest_rev_line["movement_type"] == "REVERSAL"
    assert (_dec(source_rev_line["qty_base"]), _dec(source_rev_line["value_base"])) == (
        Decimal("12"),
        Decimal("90"),
    )
    assert source_rev_line["cost_estimated"] is False
    assert (_dec(dest_rev_line["qty_base"]), _dec(dest_rev_line["value_base"])) == (
        Decimal("-12"),
        Decimal("-90"),
    )
    assert dest_rev_line["cost_estimated"] is True

    rev_entries = await _entry_rows(db_session, ml_world, transaction_id=reversal["transaction_id"])
    assert len(rev_entries) == 2
    source_in_entry = next(
        row
        for row in rev_entries
        if str(row["inventory_transaction_line_id"]) == str(source_rev_line["line_id"])
    )
    dest_out_entry = next(
        row
        for row in rev_entries
        if str(row["inventory_transaction_line_id"]) == str(dest_rev_line["line_id"])
    )
    assert (
        source_in_entry["movement_type"],
        _dec(source_in_entry["qty_delta"]),
        _dec(source_in_entry["value_delta"]),
        _dec(source_in_entry["unit_cost"]),
        source_in_entry["estimated"],
    ) == ("IN", Decimal("12"), Decimal("90"), Decimal("7.5"), False)
    assert (
        dest_out_entry["movement_type"],
        _dec(dest_out_entry["qty_delta"]),
        _dec(dest_out_entry["value_delta"]),
        _dec(dest_out_entry["unit_cost"]),
        dest_out_entry["estimated"],
    ) == ("OUT", Decimal("-12"), Decimal("-90"), Decimal("7.5"), True)

    # V-01 projects the transaction header flag, so both reversal rows are true even though only the
    # destination outbound line/entry is estimated.
    rev_ledger_rows = await _stock_ledger_rows(db_session, ml_world, reversal["transaction_id"])
    assert len(rev_ledger_rows) == 2
    assert all(row["cost_estimated"] is True for row in rev_ledger_rows)
    assert all(StockLedgerRow.model_validate(row).cost_estimated is True for row in rev_ledger_rows)

    # Destination zeroed; its estimated flag is preserved on the exhausted layer.
    dest_cost_after = await _cost_row(db_session, ml_world, item_id=item_id, location_id=destination)
    assert (_dec(dest_cost_after["qty_on_hand"]), _dec(dest_cost_after["value_base"])) == (
        Decimal("0"),
        Decimal("0"),
    )
    dest_layers_after = await _layer_rows(db_session, ml_world, dest_cost_after["id"])
    assert len(dest_layers_after) == 1
    assert (
        dest_layers_after[0]["status"],
        _dec(dest_layers_after[0]["qty_remaining"]),
        _dec(dest_layers_after[0]["value_remaining"]),
        dest_layers_after[0]["estimated"],
    ) == ("EXHAUSTED", Decimal("0"), Decimal("0"), True)
    _layer_projection(dest_cost_after, dest_layers_after)

    # Source item_cost restored to 10 / 70 / avg 7; the original layered consumption stays exhausted
    # and a new non-estimated compensating layer is created at the exact reversed cost.
    source_cost_after = await _cost_row(db_session, ml_world, item_id=item_id)
    assert (
        _dec(source_cost_after["qty_on_hand"]),
        _dec(source_cost_after["value_base"]),
        _dec(source_cost_after["avg_cost"]),
    ) == (Decimal("10"), Decimal("70"), Decimal("7"))
    source_layers_after = await _layer_rows(db_session, ml_world, source_cost_after["id"])
    assert len(source_layers_after) == 3
    assert [
        (
            int(layer["layer_seq"]),
            layer["status"],
            _dec(layer["qty_remaining"]),
            _dec(layer["value_remaining"]),
            _dec(layer["unit_cost"]),
            layer["estimated"],
        )
        for layer in source_layers_after[:2]
    ] == [
        (1, "EXHAUSTED", Decimal("0"), Decimal("0"), Decimal("4"), False),
        (2, "EXHAUSTED", Decimal("0"), Decimal("0"), Decimal("10"), False),
    ]
    compensating = source_layers_after[2]
    assert (
        int(compensating["layer_seq"]),
        compensating["status"],
        _dec(compensating["qty_original"]),
        _dec(compensating["qty_remaining"]),
        _dec(compensating["value_remaining"]),
        _dec(compensating["unit_cost"]),
        compensating["estimated"],
    ) == (3, "OPEN", Decimal("12"), Decimal("12"), Decimal("90"), Decimal("7.5"), False)

    # Original transfer transaction rows are append-only / unchanged; its source consumption trail
    # stays linked to the original OUT entry.
    assert await _txn_header(db_session, ml_world, transfer["transaction_id"]) == transfer_header_before
    assert await _txn_lines(db_session, ml_world, transfer["transaction_id"]) == transfer_lines_before
    assert (
        await _entry_rows(db_session, ml_world, transaction_id=transfer["transaction_id"])
        == transfer_entries_before
    )
    source_transfer_line = next(
        row for row in transfer_lines_before if row["location_id"] == ml_world["location_id"]
    )
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=source_transfer_line["line_id"])
    assert len(consumptions) == 2
    original_out_entry = next(row for row in transfer_entries_before if row["movement_type"] == "OUT")
    assert all(str(row["cost_ledger_entry_id"]) == str(original_out_entry["id"]) for row in consumptions)
    assert sum((_dec(row["qty"]) for row in consumptions), Decimal("0")) == Decimal("10")
    assert sum((_dec(row["value"]) for row in consumptions), Decimal("0")) == Decimal("70")
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("10")
    assert await _on_hand(db_session, ml_world, item_id=item_id, location_id=destination) == Decimal("0")


# --------------------------------------------------------------------------- F12 layer-conservation --
F12_RECEIPT_REVERSAL_CASES = {
    # 10@4 (A) + 10@6 (B), issue 5, then reverse receipt A.
    "FIFO": {"issue_value": Decimal("-20"), "reversal_value": Decimal("-50")},
    "LIFO": {"issue_value": Decimal("-30"), "reversal_value": Decimal("-40")},
}


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_reversing_partially_consumed_receipt_conserves_layers_and_lands_on_5_30(
    db_session: Any, ml_world: dict[str, Any], method: str
) -> None:
    """F12 Option B (layer conservation): 10@4 + 10@6, issue 5, reverse receipt A => 5 / 30.

    FIFO: the issue consumes 5 from receipt A's layer (5@4 = 20). Reversing receipt A (10 units)
    prefers the original layer A (5 remaining @4 = 20) and then consumes 5 from B (5@6 = 30), so the
    reversal OUT value is **-50** (not the original -40) and the layers end A EXHAUSTED / B OPEN
    5 @ 6. LIFO: the issue consumes 5 from B (5@6 = 30); reversing receipt A consumes the intact
    original layer A (10@4 = -40); layers again end A EXHAUSTED / B OPEN 5 @ 6. Both methods land
    on item_cost qty 5 / value 30 (layer-conservation policy; R-05 exact-value reversal applies to
    AVERAGE/STANDARD and intact receipts).  This pins the F12 numbers and proves the F2 GL-intent
    rule-mapping / PPV-balance changes did not alter cost entries, layers or item_cost.
    """
    expected = F12_RECEIPT_REVERSAL_CASES[method]
    item_id = await _item(db_session, ml_world, method)
    port = PostingPort(db_session, ml_world["tenant_id"])
    receipt_a = await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="4")
    await _receipt(port, ml_world, item_id=item_id, qty="10", unit_cost="6")

    issue = await _adjust(port, ml_world, item_id=item_id, qty="-5")
    assert issue["status"] == "POSTED"
    assert issue["transaction_type"] == "T-07"
    assert _dec(issue["total_value_base"]) == expected["issue_value"]
    middle = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(middle["qty_on_hand"]) == Decimal("15")
    assert _dec(middle["value_base"]) == Decimal("100") - abs(expected["issue_value"])

    reversal = await port.reverse(
        str(receipt_a["transaction_id"]),
        reason="F12 partial-consumption receipt reversal (layer conservation)",
        idempotency_key=f"fs05ml-f12-{uuid.uuid4().hex}",
    )
    assert reversal["status"] == "POSTED"
    assert reversal["transaction_type"] == "T-02"
    assert _dec(reversal["total_value_base"]) == expected["reversal_value"]
    assert await _on_hand(db_session, ml_world, item_id=item_id) == Decimal("5")

    cost = await _cost_row(db_session, ml_world, item_id=item_id)
    assert _dec(cost["qty_on_hand"]) == Decimal("5")
    assert _dec(cost["value_base"]) == Decimal("30")
    assert _dec(cost["avg_cost"]) == Decimal("6")
    layers = await _layer_rows(db_session, ml_world, cost["id"])
    assert [
        (
            int(layer["layer_seq"]),
            layer["status"],
            _dec(layer["qty_remaining"]),
            _dec(layer["value_remaining"]),
            _dec(layer["unit_cost"]),
        )
        for layer in layers
    ] == [
        (1, "EXHAUSTED", Decimal("0"), Decimal("0"), Decimal("4")),
        (2, "OPEN", Decimal("5"), Decimal("30"), Decimal("6")),
    ]
    _layer_projection(cost, layers)

    # The reversal OUT entry records the layer-conservation value actually removed (-50 / -40).
    reversal_entries = await _entry_rows(db_session, ml_world, transaction_id=reversal["transaction_id"])
    assert len(reversal_entries) == 1
    reversal_entry = reversal_entries[0]
    assert reversal_entry["movement_type"] == "OUT"
    assert _dec(reversal_entry["qty_delta"]) == Decimal("-10")
    assert _dec(reversal_entry["value_delta"]) == expected["reversal_value"]
    assert _dec(reversal_entry["unit_cost"]) == q12(abs(expected["reversal_value"]) / Decimal("10"))
    assert reversal_entry["estimated"] is False
    assert reversal_entry["rounding_residual"] is False
    if method == "FIFO":
        # Two layers consumed (A remainder + B) -> aggregate OUT entry with NULL layer_id (INV-17).
        assert reversal_entry["layer_id"] is None
    else:
        # LIFO reversal consumes the single intact receipt-A layer -> entry carries that layer id.
        assert str(reversal_entry["layer_id"]) == str(layers[0]["id"])

    # INV-10: entries replay exactly to item_cost 5 / 30; consumption trail stays append-only.
    all_entries = await _entry_rows(db_session, ml_world, item_cost_id=cost["id"])
    assert sum((_dec(row["qty_delta"]) for row in all_entries), Decimal("0")) == Decimal("5")
    assert sum((_dec(row["value_delta"]) for row in all_entries), Decimal("0")) == Decimal("30")
    issue_lines = await _txn_lines(db_session, ml_world, issue["transaction_id"])
    consumptions = await _consumption_rows(db_session, ml_world, consuming_line_id=issue_lines[0]["line_id"])
    assert len(consumptions) == 1
    assert _dec(consumptions[0]["qty"]) == Decimal("5")
    assert _dec(consumptions[0]["value"]) == abs(expected["issue_value"])
    assert _dec(consumptions[0]["layer_unit_cost"]) == (
        Decimal("4") if method == "FIFO" else Decimal("6")
    )
