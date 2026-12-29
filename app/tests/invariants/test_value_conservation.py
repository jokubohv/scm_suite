"""FS-05 invariant INV-02/INV-10/INV-11/INV-12/INV-15: deterministic value conservation.

Pure tests over the costing engine (no database): every value movement is balanced by cost entries,
layer consumption/remaining reconstructs exactly, landed-cost allocations sum to the line amount and
rounding residuals are explicit (never float).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.contracts.costing import CostingPort
from app.modules.costing.engine import (
    CostEntrySnapshot,
    CostingEngine,
    CostingSettings,
    CostObject,
    ItemCostState,
    LayerState,
    ReceiptLineBasis,
    ValueMovement,
    allocate_landed_cost,
    allocate_largest_remainder,
    consume_layers,
    create_layer,
    replay_cost_ledger,
    verify_layer_conservation,
    verify_value_conservation,
)


def _equity_entries(result) -> Decimal:
    return sum((entry.value_delta for entry in result.cost_entries), Decimal("0"))


def _ctx(method: str = "AVERAGE") -> CostObject:
    return CostObject(item_id="item-1", costing_method=method, location_id="loc-1")


def test_average_round_trip_conserves_value() -> None:
    engine = CostingEngine()
    settings = CostingSettings()
    receipt = engine.value_movement(
        ValueMovement(item_id="item-1", qty_delta=Decimal("10"), movement_type="IN", transaction_date=date(2026, 1, 2), unit_cost=Decimal("5")),
        _ctx(), ItemCostState(), [], settings,
    )
    assert receipt.value_delta == Decimal("50.000000000000")
    assert _equity_entries(receipt) == receipt.value_delta
    issue = engine.value_movement(
        ValueMovement(item_id="item-1", qty_delta=Decimal("-4"), movement_type="OUT", transaction_date=date(2026, 1, 3)),
        _ctx(), receipt.new_state, [], settings,
    )
    assert issue.value_delta == Decimal("-20.000000000000")
    assert issue.new_state.qty_on_hand == Decimal("6.000000000000")
    assert issue.new_state.value_base == Decimal("30.000000000000")
    verify_value_conservation(issue.cost_entries, issue.value_delta)
    # replay reconstructs the position
    entries = [
        CostEntrySnapshot("item-1", date(2026, 1, 2), "IN", Decimal("10"), Decimal("5"), Decimal("50")),
        CostEntrySnapshot("item-1", date(2026, 1, 3), "OUT", Decimal("-4"), Decimal("5"), Decimal("-20")),
    ]
    qty, value = replay_cost_ledger(entries)
    assert (qty, value) == (Decimal("6.000000000000"), Decimal("30.000000000000"))


def test_fifo_layer_conservation_and_no_negative_layers() -> None:
    layers: list[LayerState] = []
    first, layers = create_layer(layers, qty=10, unit_cost=5, layer_date=date(2026, 1, 2))
    second, layers = create_layer(layers, qty=5, unit_cost=7, layer_date=date(2026, 1, 4))
    remaining, actions, consumed, estimated, _ = consume_layers(
        layers, 12, method="FIFO", allow_negative=True, last_purchase_price=Decimal("7"),
        estimated_allowed=True, layer_date=date(2026, 1, 5),
    )
    assert estimated is False
    assert consumed == Decimal("64.000000000000")  # 10*5 + 2*7
    assert sum((layer.qty_remaining for layer in remaining), Decimal("0")) == Decimal("3.000000000000")
    assert sum((layer.value_remaining for layer in remaining), Decimal("0")) == Decimal("21.000000000000")
    assert first.layer_id in {action.layer_id for action in actions}
    verify_layer_conservation(remaining)
    for layer in remaining:
        assert layer.qty_remaining >= 0 and layer.value_remaining >= 0


def test_multi_layer_outbound_conserves_value_with_one_aggregate_entry() -> None:
    """INV-02/INV-10/INV-11/INV-17: multi-layer FIFO/LIFO outbound posts one balanced entry."""
    engine = CostingEngine()
    settings = CostingSettings()
    expectations = {
        "FIFO": (Decimal("-64"), Decimal("5.333333333333"), Decimal("21"), "7"),
        "LIFO": (Decimal("-70"), Decimal("5.833333333333"), Decimal("15"), "5"),
    }
    for method, (expected_value, expected_unit, remaining_value, remaining_unit) in expectations.items():
        ctx = CostObject(item_id="item-1", costing_method=method, location_id="loc-1")
        first = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("10"), movement_type="IN", transaction_date=date(2026, 1, 2), unit_cost=Decimal("5")),
            ctx, ItemCostState(), [], settings,
        )
        second = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("5"), movement_type="IN", transaction_date=date(2026, 1, 4), unit_cost=Decimal("7")),
            ctx, first.new_state, list(first.new_layers), settings,
        )
        assert second.new_state is not None and second.new_state.value_base == Decimal("85")
        issue = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("-12"), movement_type="OUT", transaction_date=date(2026, 1, 5)),
            ctx, second.new_state, list(second.new_layers), settings,
        )
        assert len(issue.cost_entries) == 1
        assert _equity_entries(issue) == issue.value_delta == expected_value
        assert issue.unit_cost == expected_unit
        verify_value_conservation(issue.cost_entries, issue.value_delta)
        verify_layer_conservation(issue.new_layers)
        # INV-11: consumed layer value + remaining value == prior layer value (no residual).
        consumed_by_layers = sum((action.value for action in issue.layer_actions), Decimal("0"))
        remaining = sum((layer.value_remaining for layer in issue.new_layers), Decimal("0"))
        assert consumed_by_layers == -expected_value  # aggregate entry == sum of layer actions
        assert remaining == remaining_value
        assert consumed_by_layers + remaining == second.new_state.value_base
        assert issue.new_state is not None
        assert issue.new_state.value_base == remaining
        assert issue.new_state.qty_on_hand == Decimal("3")
        assert sum((layer.qty_remaining for layer in issue.new_layers), Decimal("0")) == Decimal("3")
        open_layers = [layer for layer in issue.new_layers if layer.status == "OPEN"]
        assert len(open_layers) == 1
        assert open_layers[0].qty_remaining == Decimal("3")
        assert open_layers[0].value_remaining == remaining_value
        assert open_layers[0].unit_cost == Decimal(remaining_unit)
        assert len([layer for layer in issue.new_layers if layer.status == "EXHAUSTED"]) == 1


def test_landed_cost_allocation_is_exact_invariant_12() -> None:
    lines = [
        ReceiptLineBasis("r1", "item-1", qty=Decimal("1"), weight=Decimal("1"), amount=Decimal("10")),
        ReceiptLineBasis("r2", "item-2", qty=Decimal("1"), weight=Decimal("2"), amount=Decimal("10")),
        ReceiptLineBasis("r3", "item-3", qty=Decimal("1"), weight=Decimal("3"), amount=Decimal("10")),
    ]
    for basis in ("QUANTITY", "WEIGHT", "AMOUNT", "PER_LINE"):
        allocation = allocate_landed_cost(Decimal("100"), basis, lines)
        assert sum(allocation.values()) == Decimal("100.000000000000")
    # explicit rounding residual: 10 / 3 -> 3.333... with residual assigned exactly
    parts = allocate_largest_remainder(Decimal("10"), [Decimal("1"), Decimal("1"), Decimal("1")])
    assert sum(parts) == Decimal("10.000000000000")
    assert all(isinstance(part, Decimal) for part in parts)


def test_cost_port_is_in_process_and_balanced() -> None:
    port = CostingPort()
    result = port.value_inbound(
        ValueMovement(item_id="item-1", qty_delta=Decimal("3"), movement_type="IN", transaction_date=date(2026, 2, 1), unit_cost=Decimal("2.5")),
        _ctx(), None, [], CostingSettings(),
    )
    port.assert_complete(result, ledger_line_count=1)
    assert result.new_state is not None
    assert result.new_state.value_base == Decimal("7.500000000000")


def test_exact_inbound_value_carry_conserves_value_without_rounding_drift() -> None:
    """Review 19 M1: outbound consumed value carried exactly into the inbound layer/item value."""
    engine = CostingEngine()
    settings = CostingSettings()
    for method, out_value in (("FIFO", Decimal("-70")), ("LIFO", Decimal("-80"))):
        ctx = CostObject(item_id="item-1", costing_method=method, location_id="loc-1")
        first = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("10"), movement_type="IN", transaction_date=date(2026, 1, 2), unit_cost=Decimal("4")),
            ctx, ItemCostState(), [], settings,
        )
        second = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("10"), movement_type="IN", transaction_date=date(2026, 1, 3), unit_cost=Decimal("6")),
            ctx, first.new_state, list(first.new_layers), settings,
        )
        issue = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("-15"), movement_type="OUT", transaction_date=date(2026, 1, 4)),
            ctx, second.new_state, list(second.new_layers), settings,
        )
        assert issue.value_delta == out_value
        inbound = engine.value_movement(
            ValueMovement(
                item_id="item-1", qty_delta=Decimal("15"), movement_type="TRANSFER",
                transaction_date=date(2026, 1, 5), unit_cost=issue.unit_cost,
                exact_inbound_value=abs(issue.value_delta),
            ),
            ctx, issue.new_state, list(issue.new_layers), settings,
        )
        assert inbound.value_delta == -out_value
        assert inbound.new_state.value_base == Decimal("100")
        assert inbound.new_state.qty_on_hand == Decimal("20")
        assert inbound.new_layers[-1].value_remaining == -out_value
        assert sum((layer.value_remaining for layer in inbound.new_layers), Decimal("0")) == Decimal("100")
        assert sum((action.value for action in issue.layer_actions), Decimal("0")) == -out_value
        verify_value_conservation(issue.cost_entries, issue.value_delta)
        verify_value_conservation(inbound.cost_entries, inbound.value_delta)
        verify_layer_conservation(inbound.new_layers)


def test_worksheet_averaging_conserves_value_and_loses_history() -> None:
    """INV-02/10/11/17: FIFO/LIFO worksheet averaging consumes all old layers and creates one new."""
    engine = CostingEngine()
    settings = CostingSettings()
    for method in ("FIFO", "LIFO"):
        ctx = CostObject(item_id="item-1", costing_method=method, location_id="loc-1")
        first = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("10"), movement_type="IN", transaction_date=date(2026, 1, 2), unit_cost=Decimal("4")),
            ctx, ItemCostState(), [], settings,
        )
        second = engine.value_movement(
            ValueMovement(item_id="item-1", qty_delta=Decimal("10"), movement_type="IN", transaction_date=date(2026, 1, 4), unit_cost=Decimal("6")),
            ctx, first.new_state, list(first.new_layers), settings,
        )
        prior_value = second.new_state.value_base
        assert prior_value == Decimal("100")
        result = engine.value_movement(
            ValueMovement(
                item_id="item-1", qty_delta=Decimal("-15"), movement_type="ADJUST",
                transaction_date=date(2026, 1, 5), worksheet_average_layers=True,
            ),
            ctx, second.new_state, list(second.new_layers), settings,
        )
        assert _equity_entries(result) == result.value_delta == Decimal("-75")
        verify_value_conservation(result.cost_entries, result.value_delta)
        verify_layer_conservation(result.new_layers)
        consumed = sum(
            (action.value for action in result.layer_actions if action.action == "CONSUME"), Decimal("0")
        )
        created = sum(
            (action.value for action in result.layer_actions if action.action == "CREATE"), Decimal("0")
        )
        assert consumed == prior_value  # history lost: ALL old layer value is in the trail
        assert created == result.new_state.value_base == Decimal("25")
        assert consumed - created == -result.value_delta
        assert sum((layer.value_remaining for layer in result.new_layers), Decimal("0")) == Decimal("25")
        assert sum((layer.qty_remaining for layer in result.new_layers), Decimal("0")) == Decimal("5")
        assert sum(1 for layer in result.new_layers if layer.status == "EXHAUSTED") == 2
        assert sum(1 for layer in result.new_layers if layer.status == "OPEN") == 1

        # Target above current (25 from the original 20/100): old layers fully consumed, one
        # aggregate IN rollover entry; layer sum equals item_cost.
        rollover = engine.value_movement(
            ValueMovement(
                item_id="item-1", qty_delta=Decimal("5"), movement_type="ADJUST",
                transaction_date=date(2026, 1, 6), worksheet_average_layers=True,
            ),
            ctx, second.new_state, list(second.new_layers), settings,
        )
        assert rollover.value_delta == Decimal("25")
        assert len(rollover.cost_entries) == 1
        assert rollover.cost_entries[0].movement_type == "IN"
        verify_value_conservation(rollover.cost_entries, rollover.value_delta)
        verify_layer_conservation(rollover.new_layers)
        assert sum(
            (action.value for action in rollover.layer_actions if action.action == "CONSUME"), Decimal("0")
        ) == Decimal("100")
        assert sum(
            (action.value for action in rollover.layer_actions if action.action == "CREATE"), Decimal("0")
        ) == Decimal("125")
        assert rollover.new_state.value_base == Decimal("125")
        assert sum((layer.value_remaining for layer in rollover.new_layers), Decimal("0")) == Decimal("125")
        assert all(layer.status == "EXHAUSTED" for layer in rollover.new_layers[:-1])
