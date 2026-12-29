"""C-10 underwater exception for WARN-policy negative FIFO/LIFO positions (review 19 M2).

A legitimate negative layer-method position (WARN-policy outbound beyond available layers) leaves
``cost_layer`` rows exhausted at 0 qty / 0 value while ``item_cost.qty_on_hand/value_base`` carry
the estimated negative position (status UNDERWATER). C-10's ``layer_projection_vs_item_cost`` must:

* PASS that state on layer methods (FIFO/LIFO/SPECIFIC/LOT) with zero layer sums, while reporting
  the position in ``underwater_layer_method_item_costs`` / ``underwater_layer_mismatches``;
* FAIL when any layer qty or value is stranded (open or exhausted) at a negative position;
* keep the positive-position equality (item_cost == layer sums) enforced on FIFO/LIFO/...;
* keep the non-layer rule (AVERAGE/GROUP_AVERAGE/STANDARD have no OPEN layers).

The fixture is raw SQL on the disposable Phase 3 database, mirroring the real-writer state from
``app/tests/integration/costing/test_fs05_multilayer_outbound.py`` (receipts 5@4 + 5@10, adjustment
-12 -> item_cost -2/-20 UNDERWATER, layers EXHAUSTED 0/0, entries sum -20).
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import asyncpg
import pytest

from app.tests.integration.phase3._helpers import (
    _detail,
    _insert,
    _insert_many,
    _insert_txn,
    _line,
    run_tool,
    seed_costing_fixture,
)
from app.tests.utils.phase2_fixtures import seed_core

pytestmark = pytest.mark.integration

DAY = date(2026, 12, 1)


# --------------------------------------------------------------------------- helpers
def _run_single(dsn: str, tenant: uuid.UUID, check_id: str) -> tuple[int, dict[str, Any]]:
    proc = run_tool(dsn, "--json", "--tenant", str(tenant), "--checks", check_id)
    assert proc.returncode in (0, 1), (
        f"tool crashed rc={proc.returncode}: stderr={proc.stderr!r} stdout={proc.stdout[:500]!r}"
    )
    report = json.loads(proc.stdout)
    checks = report["checks"]
    assert len(checks) == 1 and checks[0]["id"] == check_id
    return proc.returncode, checks[0]


def _component(check: dict[str, Any], name: str) -> dict[str, Any]:
    for component in check["components"]:
        if component["name"] == name:
            return component
    raise AssertionError(f"component {name!r} not found in {[c['name'] for c in check['components']]}")


async def _insert_layer_flow(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    period_id: uuid.UUID,
    item_id: uuid.UUID,
    location_id: uuid.UUID,
    status_id: uuid.UUID,
    uom_id: uuid.UUID,
    method: str,
    ledger_sequence_base: int,
    entry_seq_base: int,
) -> dict[str, Any]:
    """Seed receipts 5@4 + 5@10 and adjustment -12 for one negative layer-method cost object."""
    t_rcpt_1, t_rcpt_2, t_adjust = (uuid.uuid4() for _ in range(3))
    for txn_id, sequence, ttype, qty, value, day in (
        (t_rcpt_1, ledger_sequence_base + 1, "T-01", 5, 20, date(2026, 12, 1)),
        (t_rcpt_2, ledger_sequence_base + 2, "T-01", 5, 50, date(2026, 12, 2)),
        (t_adjust, ledger_sequence_base + 3, "T-07", -12, -90, date(2026, 12, 3)),
    ):
        await _insert_txn(
            conn,
            tenant_id=tenant_id,
            txn_id=txn_id,
            fiscal_period_id=period_id,
            transaction_type=ttype,
            transaction_date=day,
            ledger_sequence=sequence,
            total_qty_base=qty,
            total_value_base=value,
            source_doc_type=None,
            source_doc_id=None,
            import_batch_id=None,
        )

    rcpt1_line = _line(
        tenant_id=tenant_id,
        txn_id=t_rcpt_1,
        line_number=1,
        item_id=item_id,
        location_id=location_id,
        status_id=status_id,
        uom_id=uom_id,
        qty_class="ON_HAND",
        qty=5,
        value=20,
        movement_type="RECEIPT",
        transaction_date=date(2026, 12, 1),
    )
    rcpt2_line = _line(
        tenant_id=tenant_id,
        txn_id=t_rcpt_2,
        line_number=1,
        item_id=item_id,
        location_id=location_id,
        status_id=status_id,
        uom_id=uom_id,
        qty_class="ON_HAND",
        qty=5,
        value=50,
        movement_type="RECEIPT",
        transaction_date=date(2026, 12, 2),
    )
    adjust_line = _line(
        tenant_id=tenant_id,
        txn_id=t_adjust,
        line_number=1,
        item_id=item_id,
        location_id=location_id,
        status_id=status_id,
        uom_id=uom_id,
        qty_class="ON_HAND",
        qty=-12,
        value=-90,
        movement_type="ADJUSTMENT",
        transaction_date=date(2026, 12, 3),
    )
    adjust_line["movement_direction"] = "OUT"
    lines = (rcpt1_line, rcpt2_line, adjust_line)
    await _insert_many(conn, "inventory_ledger.inventory_transaction_line", list(lines))
    await _insert_many(
        conn,
        "inventory_ledger.inventory_transaction_detail",
        [
            _detail(
                tenant_id=tenant_id,
                line_id=rcpt1_line["id"],
                txn_id=t_rcpt_1,
                status_id=status_id,
                qty=5,
                value=20,
                transaction_date=date(2026, 12, 1),
            ),
            _detail(
                tenant_id=tenant_id,
                line_id=rcpt2_line["id"],
                txn_id=t_rcpt_2,
                status_id=status_id,
                qty=5,
                value=50,
                transaction_date=date(2026, 12, 2),
            ),
            _detail(
                tenant_id=tenant_id,
                line_id=adjust_line["id"],
                txn_id=t_adjust,
                status_id=status_id,
                qty=-12,
                value=-90,
                transaction_date=date(2026, 12, 3),
            ),
        ],
    )

    item_cost_id = uuid.uuid4()
    await _insert(
        conn,
        "costing.item_cost",
        {
            "id": item_cost_id,
            "tenant_id": tenant_id,
            "item_id": item_id,
            "location_id": location_id,
            "location_costing_group_id": None,
            "lot_id": None,
            "serial_id": None,
            "costing_method": method,
            "qty_on_hand": -2,
            "value_base": -20,
            "avg_cost": 7,
            "status": "UNDERWATER",
        },
    )
    layers = [
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "item_cost_id": item_cost_id,
            "layer_seq": 1,
            "source_inventory_transaction_line_id": rcpt1_line["id"],
            "layer_date": DAY,
            "qty_original": 5,
            "qty_remaining": 0,
            "unit_cost": 4,
            "value_remaining": 0,
            "status": "EXHAUSTED",
        },
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "item_cost_id": item_cost_id,
            "layer_seq": 2,
            "source_inventory_transaction_line_id": rcpt2_line["id"],
            "layer_date": DAY,
            "qty_original": 5,
            "qty_remaining": 0,
            "unit_cost": 10,
            "value_remaining": 0,
            "status": "EXHAUSTED",
        },
    ]
    await _insert_many(conn, "costing.cost_layer", layers)

    entries = [
        # Two receipt entries and one aggregate estimated OUT entry (qty -12, value -90).
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "entry_seq": entry_seq_base + 1,
            "inventory_transaction_id": t_rcpt_1,
            "inventory_transaction_line_id": rcpt1_line["id"],
            "item_cost_id": item_cost_id,
            "movement_type": "IN",
            "qty_delta": 5,
            "unit_cost": 4,
            "value_delta": 20,
            "costing_method": method,
            "layer_id": None,
            "estimated": False,
            "rounding_residual": False,
            "effective_date": DAY,
            "fiscal_period_id": period_id,
        },
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "entry_seq": entry_seq_base + 2,
            "inventory_transaction_id": t_rcpt_2,
            "inventory_transaction_line_id": rcpt2_line["id"],
            "item_cost_id": item_cost_id,
            "movement_type": "IN",
            "qty_delta": 5,
            "unit_cost": 10,
            "value_delta": 50,
            "costing_method": method,
            "layer_id": None,
            "estimated": False,
            "rounding_residual": False,
            "effective_date": DAY,
            "fiscal_period_id": period_id,
        },
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "entry_seq": entry_seq_base + 3,
            "inventory_transaction_id": t_adjust,
            "inventory_transaction_line_id": adjust_line["id"],
            "item_cost_id": item_cost_id,
            "movement_type": "OUT",
            "qty_delta": -12,
            "unit_cost": 7.5,
            "value_delta": -90,
            "costing_method": method,
            "layer_id": None,
            "estimated": True,
            "rounding_residual": False,
            "effective_date": DAY,
            "fiscal_period_id": period_id,
        },
    ]
    await _insert_many(conn, "costing.cost_ledger_entry", entries)

    balance_id = uuid.uuid4()
    await _insert(
        conn,
        "inventory_ledger.inventory_balance",
        {
            "id": balance_id,
            "tenant_id": tenant_id,
            "item_id": item_id,
            "location_id": location_id,
            "inventory_status_id": status_id,
            "ownership": "OWNED",
            "qty_class": "ON_HAND",
            "lot_id": None,
            "serial_id": None,
            "qty_on_hand": -2,
            "qty_committed": 0,
            "qty_backordered": 0,
            "value_base": -20,
        },
    )
    return {
        "item_cost_id": item_cost_id,
        "layer_ids": [layer["id"] for layer in layers],
        "balance_id": balance_id,
        "transaction_ids": [t_rcpt_1, t_rcpt_2, t_adjust],
    }


async def seed_negative_layer_tenant(
    conn: Any, *, methods: tuple[str, ...] = ("FIFO", "LIFO"), prefix: str = "P3N"
) -> dict[str, Any]:
    """Seed a clean WARN-policy negative-position tenant for the given layer methods."""
    suffix = uuid.uuid4().hex[:8].upper()
    tenant_id = uuid.uuid4()
    await _insert(
        conn,
        "platform.tenant",
        {
            "id": tenant_id,
            "tenant_id": tenant_id,
            "code": f"{prefix}-{suffix}",
            "name": f"C-10 underwater fixture {suffix}",
            "base_currency_code": "USD",
            "status": "ACTIVE",
        },
    )
    await _insert(
        conn,
        "platform.tenant_setting",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "namespace": "inventory",
            "key": "negative_inventory_policy",
            "value": json.dumps("WARN"),
            "value_type": "string",
            "is_default": False,
        },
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
    item_costs: dict[str, uuid.UUID] = {}
    layer_ids: dict[str, list[uuid.UUID]] = {}
    item_ids: dict[str, uuid.UUID] = {}
    for index, method in enumerate(methods):
        core = await seed_core(conn, tenant_id)
        item_id = core["item_id"]
        item_ids[method] = item_id
        await _insert(
            conn,
            "item_master.item_inventory",
            {"tenant_id": tenant_id, "item_id": item_id, "costing_method": method},
        )
        flow = await _insert_layer_flow(
            conn,
            tenant_id=tenant_id,
            period_id=period_id,
            item_id=item_id,
            location_id=core["location_id"],
            status_id=core["status_id"],
            uom_id=core["uom_id"],
            method=method,
            ledger_sequence_base=index * 3,
            entry_seq_base=index * 3,
        )
        item_costs[method] = flow["item_cost_id"]
        layer_ids[method] = flow["layer_ids"]
    return {
        "tenant_id": tenant_id,
        "suffix": suffix,
        "methods": methods,
        "item_ids": item_ids,
        "item_cost_ids": item_costs,
        "layer_ids": layer_ids,
    }


async def _assert_negative_cost_state(conn: Any, tenant_id: uuid.UUID, item_cost_id: uuid.UUID) -> None:
    cost = await conn.fetchrow(
        "SELECT qty_on_hand, value_base, status FROM costing.item_cost WHERE tenant_id = $1 AND id = $2",
        tenant_id,
        item_cost_id,
    )
    assert cost is not None
    assert cost["qty_on_hand"] == Decimal("-2")
    assert cost["value_base"] == Decimal("-20")
    assert cost["status"] == "UNDERWATER"
    layers = await conn.fetchrow(
        "SELECT COALESCE(SUM(qty_remaining), 0) AS qty, COALESCE(SUM(value_remaining), 0) AS val, "
        "       COUNT(*) FILTER (WHERE status = 'OPEN') AS open_layers "
        "  FROM costing.cost_layer WHERE tenant_id = $1 AND item_cost_id = $2",
        tenant_id,
        item_cost_id,
    )
    assert layers is not None
    assert layers["qty"] == Decimal("0") and layers["val"] == Decimal("0")
    assert layers["open_layers"] == 0
    entries = await conn.fetchrow(
        "SELECT COALESCE(SUM(qty_delta), 0) AS qty, COALESCE(SUM(value_delta), 0) AS val "
        "  FROM costing.cost_ledger_entry WHERE tenant_id = $1 AND item_cost_id = $2",
        tenant_id,
        item_cost_id,
    )
    assert entries is not None
    assert entries["qty"] == Decimal("-2") and entries["val"] == Decimal("-20")


async def _set_layer_state(
    conn: Any, tenant_id: uuid.UUID, layer_id: uuid.UUID, *, qty: int, value: int, status: str
) -> None:
    await conn.execute(
        "UPDATE costing.cost_layer SET qty_remaining = $3, value_remaining = $4, status = $5 "
        " WHERE tenant_id = $1 AND id = $2",
        tenant_id,
        layer_id,
        qty,
        value,
        status,
    )


# --------------------------------------------------------------------------- clean negative tenant
async def test_c10_passes_clean_warn_negative_fifo_lifo_tenant(pg_conn: Any, phase3_db: str) -> None:
    """Clean WARN-policy negative FIFO/LIFO position (qty<0, layers 0/0) PASSES C-10."""
    ids = await seed_negative_layer_tenant(pg_conn)
    tenant = ids["tenant_id"]

    policy = await pg_conn.fetchval(
        "SELECT value #>> '{}' FROM platform.tenant_setting "
        " WHERE tenant_id = $1 AND namespace = 'inventory' AND key = 'negative_inventory_policy'",
        tenant,
    )
    assert policy == "WARN"
    for method in ("FIFO", "LIFO"):
        await _assert_negative_cost_state(pg_conn, tenant, ids["item_cost_ids"][method])

    code, check = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and check["status"] == "PASS", check["components"]
    assert check["violations"] == 0

    # The layer projection is exercised (2 layer-method cost objects, both underwater) and passes.
    layers = _component(check, "layer_projection_vs_item_cost")
    assert layers["violations"] == 0
    assert layers["metrics"]["item_costs_checked"] == 2
    assert layers["metrics"]["layer_sum_mismatches"] == 0
    assert layers["metrics"]["nonlayer_open_layers"] == 0
    assert layers["metrics"]["underwater_layer_method_item_costs"] == 2
    assert layers["metrics"]["underwater_layer_mismatches"] == 0
    assert layers["samples"] == []
    assert "qty_on_hand < 0" in layers["note"]
    assert "underwater" in layers["note"].lower()

    # item_cost still reconciles to cost entries (-2 / -20); only the layer projection exception changed.
    entries = _component(check, "item_cost_vs_cost_ledger_entries")
    assert entries["violations"] == 0
    assert entries["metrics"]["item_costs_checked"] == 2
    assert entries["metrics"]["qty_mismatches"] == 0
    assert entries["metrics"]["value_mismatches"] == 0

    # C-10's own note/spec explain the underwater rule for report readers.
    assert "underwater" in check["notes"].lower()
    assert "0 qty/0 value" in check["notes"]


# --------------------------------------------------------------------------- stranded layers fail
@pytest.mark.parametrize(
    ("qty_remaining", "value_remaining", "layer_status", "expected_open_layers"),
    [
        (1, 1, "OPEN", 1),  # lingering OPEN layer 1@1
        (1, 0, "OPEN", 1),  # qty-only strand
        (0, 1, "EXHAUSTED", 0),  # value-only strand on an exhausted layer
    ],
    ids=["lingering_open_1x1", "stranded_qty_only", "stranded_value_only"],
)
async def test_c10_fails_underwater_position_with_stranded_layer(
    pg_conn: Any,
    phase3_db: str,
    qty_remaining: int,
    value_remaining: int,
    layer_status: str,
    expected_open_layers: int,
) -> None:
    """Negative position + any non-zero layer qty/value FAILS C-10 (non-vacuous exception)."""
    ids = await seed_negative_layer_tenant(pg_conn)
    tenant = ids["tenant_id"]
    fifo_cost = ids["item_cost_ids"]["FIFO"]
    fifo_layer = ids["layer_ids"]["FIFO"][0]

    code, clean = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and clean["status"] == "PASS"

    await _set_layer_state(
        pg_conn,
        tenant,
        fifo_layer,
        qty=qty_remaining,
        value=value_remaining,
        status=layer_status,
    )
    code, bad = _run_single(phase3_db, tenant, "C-10")
    assert code == 1 and bad["status"] == "FAIL"
    assert bad["violations"] == 1

    layers = _component(bad, "layer_projection_vs_item_cost")
    assert layers["violations"] == 1
    assert layers["metrics"]["item_costs_checked"] == 2
    assert layers["metrics"]["layer_sum_mismatches"] == 1
    assert layers["metrics"]["nonlayer_open_layers"] == 0
    assert layers["metrics"]["underwater_layer_method_item_costs"] == 2
    assert layers["metrics"]["underwater_layer_mismatches"] == 1
    assert len(layers["samples"]) == 1
    sample = layers["samples"][0]
    assert sample["item_cost_id"] == str(fifo_cost)
    assert sample["costing_method"] == "FIFO"
    assert sample["qty_on_hand"] == "-2"
    assert sample["value_base"] == "-20"
    assert sample["layer_qty"] == str(qty_remaining)
    assert sample["layer_value"] == str(value_remaining)
    assert sample["open_layers"] == expected_open_layers

    # The clean LIFO object is not implicated: restoring the FIFO layer makes C-10 pass again.
    await _set_layer_state(pg_conn, tenant, fifo_layer, qty=0, value=0, status="EXHAUSTED")
    code, again = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and again["status"] == "PASS"
    restored = _component(again, "layer_projection_vs_item_cost")
    assert restored["metrics"]["underwater_layer_method_item_costs"] == 2
    assert restored["metrics"]["underwater_layer_mismatches"] == 0
    assert restored["metrics"]["layer_sum_mismatches"] == 0


@pytest.mark.parametrize("column", ["qty_remaining", "value_remaining"])
async def test_negative_layer_remaining_values_remain_invalid(
    pg_conn: Any, phase3_db: str, column: str
) -> None:
    """Negative layer qty/value is still rejected by the schema guard (INV-15), never a valid state."""
    ids = await seed_negative_layer_tenant(pg_conn, methods=("FIFO",), prefix="P3NL")
    tenant = ids["tenant_id"]
    layer_id = ids["layer_ids"]["FIFO"][0]
    with pytest.raises(asyncpg.PostgresError, match="cannot be negative"):
        await pg_conn.execute(
            f"UPDATE costing.cost_layer SET {column} = -1 WHERE tenant_id = $1 AND id = $2",
            tenant,
            layer_id,
        )
    # The rejected update left the clean negative position untouched.
    code, check = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and check["status"] == "PASS"


# --------------------------------------------------------------------------- positive + non-layer
async def test_c10_positive_fixture_underwater_metrics_zero_and_rules_still_enforced(
    pg_conn: Any, phase3_db: str
) -> None:
    """Existing positive fixture unchanged; positive mismatch and non-layer OPEN layer still fail."""
    ids = await seed_costing_fixture(pg_conn)
    tenant = ids["tenant_id"]

    code, clean = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and clean["status"] == "PASS", clean["components"]
    layers = _component(clean, "layer_projection_vs_item_cost")
    assert layers["metrics"]["item_costs_checked"] == 4
    assert layers["metrics"]["layer_sum_mismatches"] == 0
    assert layers["metrics"]["nonlayer_open_layers"] == 0
    assert layers["metrics"]["underwater_layer_method_item_costs"] == 0
    assert layers["metrics"]["underwater_layer_mismatches"] == 0

    # Positive-position rule still enforced: FIFO item_cost 5/50 vs corrupted layer 4/40 -> FAIL.
    layer_id = ids["layer_id"]
    await _set_layer_state(pg_conn, tenant, layer_id, qty=4, value=40, status="OPEN")
    code, bad = _run_single(phase3_db, tenant, "C-10")
    assert code == 1 and bad["status"] == "FAIL"
    assert bad["violations"] == 1
    layers = _component(bad, "layer_projection_vs_item_cost")
    assert layers["violations"] == 1
    assert layers["metrics"]["layer_sum_mismatches"] == 1
    assert layers["metrics"]["nonlayer_open_layers"] == 0
    assert layers["metrics"]["underwater_layer_method_item_costs"] == 0
    assert layers["metrics"]["underwater_layer_mismatches"] == 0
    assert len(layers["samples"]) == 1
    sample = layers["samples"][0]
    assert sample["item_cost_id"] == str(ids["item_cost_layer_id"])
    assert sample["costing_method"] == "FIFO"
    assert sample["qty_on_hand"] == "5" and sample["value_base"] == "50"
    assert sample["layer_qty"] == "4" and sample["layer_value"] == "40"
    assert sample["open_layers"] == 1

    await _set_layer_state(pg_conn, tenant, layer_id, qty=5, value=50, status="OPEN")
    code, again = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and again["status"] == "PASS"

    # Non-layer rule unchanged: an OPEN layer on the AVERAGE cost object -> FAIL.
    stray_layer_id = uuid.uuid4()
    await _insert(
        pg_conn,
        "costing.cost_layer",
        {
            "id": stray_layer_id,
            "tenant_id": tenant,
            "item_cost_id": ids["item_cost_fallback_id"],
            "layer_seq": 1,
            "layer_date": DAY,
            "qty_original": 1,
            "qty_remaining": 1,
            "unit_cost": 1,
            "value_remaining": 1,
            "status": "OPEN",
        },
    )
    code, nonlayer = _run_single(phase3_db, tenant, "C-10")
    assert code == 1 and nonlayer["status"] == "FAIL"
    assert nonlayer["violations"] == 1
    layers = _component(nonlayer, "layer_projection_vs_item_cost")
    assert layers["violations"] == 1
    assert layers["metrics"]["nonlayer_open_layers"] == 1
    assert layers["metrics"]["layer_sum_mismatches"] == 0
    assert layers["metrics"]["underwater_layer_method_item_costs"] == 0
    assert layers["metrics"]["underwater_layer_mismatches"] == 0
    assert len(layers["samples"]) == 1
    sample = layers["samples"][0]
    assert sample["item_cost_id"] == str(ids["item_cost_fallback_id"])
    assert sample["costing_method"] == "AVERAGE"
    assert sample["open_layers"] == 1

    await pg_conn.execute(
        "DELETE FROM costing.cost_layer WHERE tenant_id = $1 AND id = $2", tenant, stray_layer_id
    )
    code, final = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and final["status"] == "PASS"


# --------------------------------------------------------------------------- C-06 negative-position follow-up
async def test_c06_zero_commitments_on_negative_position_is_not_overcommitment(
    pg_conn: Any, phase3_db: str
) -> None:
    """C-06 follow-up (review 20 M2): over-commit requires qty_committed > 0.

    A clean WARN-policy negative FIFO/LIFO position (``qty_on_hand = -2``, ``qty_committed = 0``) is
    underwater, not over-committed: before the fix ``qty_committed (0) > qty_on_hand (-2)`` counted it
    as ``over_committed_without_backorder``. With a real positive commitment against the same negative
    position and no backorder, C-06 still fails (non-vacuous).
    """
    ids = await seed_negative_layer_tenant(pg_conn)
    tenant = ids["tenant_id"]

    code, check = _run_single(phase3_db, tenant, "C-06")
    policy = _component(check, "policy_over_commitment")
    assert policy["violations"] == 0
    assert policy["metrics"]["over_committed_positions"] == 0
    assert policy["metrics"]["over_committed_without_backorder"] == 0
    assert code == 0 and check["status"] == "PASS", check["components"]

    item_id = ids["item_ids"]["FIFO"]
    balance = await pg_conn.fetchrow(
        "SELECT id, location_id, inventory_status_id, ownership "
        "  FROM inventory_ledger.inventory_balance "
        " WHERE tenant_id = $1 AND item_id = $2 AND qty_class = 'ON_HAND' "
        "   AND lot_id IS NULL AND serial_id IS NULL",
        tenant,
        item_id,
    )
    assert balance is not None
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_balance SET qty_committed = 1 WHERE id = $1",
        balance["id"],
    )
    await _insert(
        pg_conn,
        "inventory_ledger.inventory_commitment",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "source_type": "OTHER",
            "source_line_ref": f"C06-{uuid.uuid4().hex[:8]}",
            "item_id": item_id,
            "location_id": balance["location_id"],
            "inventory_status_id": balance["inventory_status_id"],
            "ownership": balance["ownership"],
            "qty_committed": 1,
            "qty_fulfilled": 0,
            "qty_backordered": 0,
            "status": "ACTIVE",
        },
    )

    code, check = _run_single(phase3_db, tenant, "C-06")
    policy = _component(check, "policy_over_commitment")
    assert policy["violations"] == 1
    assert policy["metrics"]["over_committed_positions"] == 1
    assert policy["metrics"]["over_committed_without_backorder"] == 1
    assert policy["samples"], policy
    assert code == 1
