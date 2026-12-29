"""FS-05 unit tests: rounding, layer algorithms, standard/landed/COGS/group pure helpers."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.modules.costing.engine import (
    CostingEngine,
    CostingSettings,
    CostObject,
    ItemCostState,
    LayerState,
    ReceiptLineBasis,
    RollupInput,
    ValueMovement,
    ValueResult,
    allocate_largest_remainder,
    assert_group_worksheet_allowed,
    bill_quantity_variance,
    cogs_adjustment_lines,
    compute_estimated_landed_cost,
    compute_rollup,
    consume_layers,
    create_layer,
    current_cost,
    exchange_rate_variance,
    group_fallback_method,
    purchase_price_variance,
    q12,
    recompute_group_average,
    return_unit_cost,
    revalue_layers,
    underwater_true_up,
    validate_standard_windows,
    variance_postings,
    verify_layer_conservation,
    verify_value_conservation,
)
from app.modules.costing.errors import CostingConflict, CostingPolicyViolation, CostingValidationError


def test_quantize_never_floats() -> None:
    assert q12(Decimal("1.2345678901234")) == Decimal("1.234567890123")
    assert isinstance(q12(Decimal("1.5")), Decimal)


def test_largest_remainder_allocates_exactly() -> None:
    assert allocate_largest_remainder(Decimal("0.10"), [Decimal("1"), Decimal("1"), Decimal("1")]) == [
        Decimal("0.033333333334"),
        Decimal("0.033333333333"),
        Decimal("0.033333333333"),
    ]
    assert sum(allocate_largest_remainder(Decimal("7.77"), [Decimal("1"), Decimal("2")])) == Decimal("7.770000000000")


def test_layer_partial_and_full_consumption_values() -> None:
    layers: list[LayerState] = []
    _, layers = create_layer(layers, qty=10, unit_cost=Decimal("3.333333333333"), layer_date=date(2026, 1, 1))
    new_layers, actions, value, estimated, _ = consume_layers(
        layers, 10, method="FIFO", allow_negative=False, last_purchase_price=None,
        estimated_allowed=False, layer_date=date(2026, 1, 2),
    )
    assert estimated is False
    assert value == Decimal("33.333333333330")
    assert new_layers[0].status == "EXHAUSTED"
    assert new_layers[0].qty_remaining == 0
    assert new_layers[0].value_remaining == 0


def test_layer_revaluation_proportional_and_exact() -> None:
    layers: list[LayerState] = []
    _, layers = create_layer(layers, qty=10, unit_cost=Decimal("1"), layer_date=date(2026, 1, 1))
    updated, actions, applied = revalue_layers(layers, Decimal("0.000000000003"))
    assert applied == Decimal("0.000000000003")
    assert updated[0].value_remaining == Decimal("10.000000000003")
    assert actions[0].action == "REVALUE"


def test_variance_families_are_deterministic() -> None:
    assert purchase_price_variance(billed_unit_cost=Decimal("6.2"), po_unit_cost=Decimal("6"), qty=Decimal("10")) == Decimal("2.000000000000")
    assert bill_quantity_variance(billed_qty=Decimal("10"), received_qty=Decimal("9"), unit_cost=Decimal("2")) == Decimal("2.000000000000")
    assert exchange_rate_variance(amount_txn=Decimal("100"), billed_rate=Decimal("1.1"), receipt_rate=Decimal("1.0")) == Decimal("10.000000000000")
    assert variance_postings("PURCHASE_PRICE", Decimal("2"), item_id="i", account_ref="V")["direction"] == "DEBIT"


def test_underwater_true_up_and_return_policy() -> None:
    assert underwater_true_up(qty=Decimal("5"), true_unit_cost=Decimal("7"), estimated_unit_cost=Decimal("5")) == Decimal("10.000000000000")
    assert return_unit_cost(policy="ORIGINAL_WHEN_TRACEABLE", original_unit_cost=Decimal("4"), current_method_cost=Decimal("6"), traceable=True) == (Decimal("4.000000000000"), False)
    assert return_unit_cost(policy="CURRENT", original_unit_cost=Decimal("4"), current_method_cost=Decimal("6"), traceable=True) == (Decimal("6.000000000000"), False)


def test_rollup_aggregates_per_category_deterministically() -> None:
    inputs = [
        RollupInput("i1", "MATERIAL", 1, Decimal("5")),
        RollupInput("i1", "LABOR", 0, Decimal("2")),
        RollupInput("i1", "MATERIAL", 0, Decimal("3")),
    ]
    outputs = compute_rollup(inputs)
    assert len(outputs) == 2
    material = next(row for row in outputs if row.cost_category_code == "MATERIAL")
    assert material.new_cost == Decimal("8.000000000000")
    assert compute_rollup(inputs) == outputs


def test_landed_cost_estimated_allocation() -> None:
    lines = [ReceiptLineBasis("r1", "i1", qty=Decimal("1"), weight=Decimal("1"), amount=Decimal("20"))]
    estimates = compute_estimated_landed_cost(
        receipt_total=Decimal("100"),
        template_lines=[{"cost_category_id": "c1", "allocation_basis": "AMOUNT", "default_percent": "10"}],
        receipt_lines=lines,
    )
    assert estimates[0]["allocated_amount"] == "10.000000000000"
    assert estimates[0]["estimated"] is True


def test_group_average_and_worksheet_guard() -> None:
    qty, value, avg = recompute_group_average([])
    assert (qty, value, avg) == (Decimal("0.000000000000"),) * 3
    assert group_fallback_method(costing_method="GROUP_AVERAGE", location_in_group=False) == "AVERAGE"
    with pytest.raises(CostingPolicyViolation):
        assert_group_worksheet_allowed(costing_method="GROUP_AVERAGE")


def test_cogs_adjustment_lines_skip_zero_and_require_rows() -> None:
    lines = cogs_adjustment_lines(
        [
            {"item_id": "i", "item_cost_id": "c", "value_delta": "2"},
            {"item_id": "i", "item_cost_id": "c", "value_delta": "0"},
        ]
    )
    assert len(lines) == 1 and lines[0]["value_delta"] == "2.000000000000"
    with pytest.raises(CostingValidationError):
        cogs_adjustment_lines([])


def test_standard_window_overlap_validation() -> None:
    validate_standard_windows(
        [{"item_id": "i", "cost_category_id": "c", "effective_from": date(2026, 1, 1), "effective_to": None}]
    )
    with pytest.raises(CostingConflict):
        validate_standard_windows(
            [
                {"item_id": "i", "cost_category_id": "c", "effective_from": date(2026, 1, 1), "effective_to": date(2026, 3, 1)},
                {"item_id": "i", "cost_category_id": "c", "effective_from": date(2026, 2, 1), "effective_to": None},
            ]
        )


def test_current_cost_helper() -> None:
    assert current_cost(ItemCostState(avg_cost=Decimal("4.2")), "AVERAGE") == Decimal("4.200000000000")


# --------------------------------------------------------------------------- multi-layer outbound
def _layered_history(method: str) -> tuple[CostingEngine, CostObject, ValueResult]:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method=method, location_id="loc-1")
    settings = CostingSettings()
    first = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("10"), movement_type="IN",
            transaction_date=date(2026, 1, 2), unit_cost=Decimal("4"),
        ),
        ctx, ItemCostState(), [], settings,
    )
    second = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("10"), movement_type="IN",
            transaction_date=date(2026, 1, 3), unit_cost=Decimal("6"),
        ),
        ctx, first.new_state, list(first.new_layers), settings,
    )
    return engine, ctx, second


def test_layered_multi_layer_outbound_emits_one_aggregate_entry() -> None:
    """INV-17: one OUT entry per ledger line/movement (qty/value totals, weighted-average unit cost)."""
    expectations = {
        "FIFO": (Decimal("-70"), Decimal("4.666666666667"), Decimal("30"), Decimal("6")),
        "LIFO": (Decimal("-80"), Decimal("5.333333333333"), Decimal("20"), Decimal("4")),
    }
    for method, (expected_value, expected_unit, item_value, item_avg) in expectations.items():
        engine, ctx, second = _layered_history(method)
        issue = engine.value_movement(
            ValueMovement(
                item_id="item-1", qty_delta=Decimal("-15"), movement_type="OUT",
                transaction_date=date(2026, 1, 4),
            ),
            ctx, second.new_state, list(second.new_layers), CostingSettings(),
        )
        assert len(issue.cost_entries) == 1
        entry = issue.cost_entries[0]
        assert entry.movement_type == "OUT"
        assert entry.qty_delta == Decimal("-15")
        assert entry.value_delta == expected_value
        assert entry.unit_cost == expected_unit
        assert entry.layer_id is None  # multiple CONSUME actions
        assert entry.estimated is False
        assert entry.rounding_residual is False
        assert issue.unit_cost == expected_unit
        assert issue.value_delta == expected_value
        assert issue.estimated is False
        assert issue.value_delta == sum((draft.value_delta for draft in issue.cost_entries), Decimal("0"))
        verify_value_conservation(issue.cost_entries, issue.value_delta)
        assert issue.new_state is not None
        assert issue.new_state.qty_on_hand == Decimal("5")
        assert issue.new_state.value_base == item_value
        assert issue.new_state.avg_cost == item_avg
        assert len(issue.layer_actions) == 2
        assert all(action.action == "CONSUME" for action in issue.layer_actions)
        assert sum((action.qty for action in issue.layer_actions), Decimal("0")) == Decimal("15")
        assert sum((action.value for action in issue.layer_actions), Decimal("0")) == -expected_value
        layers = {layer.unit_cost: layer for layer in issue.new_layers}
        if method == "FIFO":
            assert layers[Decimal("4")].qty_remaining == Decimal("0")
            assert layers[Decimal("4")].value_remaining == Decimal("0")
            assert layers[Decimal("4")].status == "EXHAUSTED"
            assert layers[Decimal("6")].qty_remaining == Decimal("5")
            assert layers[Decimal("6")].value_remaining == Decimal("30")
            assert layers[Decimal("6")].status == "OPEN"
        else:
            assert layers[Decimal("4")].qty_remaining == Decimal("5")
            assert layers[Decimal("4")].value_remaining == Decimal("20")
            assert layers[Decimal("4")].status == "OPEN"
            assert layers[Decimal("6")].qty_remaining == Decimal("0")
            assert layers[Decimal("6")].value_remaining == Decimal("0")
            assert layers[Decimal("6")].status == "EXHAUSTED"
        verify_layer_conservation(issue.new_layers)


def test_layered_single_layer_outbound_keeps_layer_id() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    receipt = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("10"), movement_type="IN",
            transaction_date=date(2026, 1, 2), unit_cost=Decimal("4"),
        ),
        ctx, ItemCostState(), [], settings,
    )
    layer_id = receipt.new_layers[0].layer_id
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-5"), movement_type="OUT",
            transaction_date=date(2026, 1, 3),
        ),
        ctx, receipt.new_state, list(receipt.new_layers), settings,
    )
    assert len(issue.cost_entries) == 1
    entry = issue.cost_entries[0]
    assert (entry.qty_delta, entry.value_delta, entry.unit_cost) == (
        Decimal("-5"), Decimal("-20"), Decimal("4"),
    )
    assert entry.layer_id == layer_id
    assert entry.estimated is False
    assert issue.new_layers[0].qty_remaining == Decimal("5")
    assert issue.new_layers[0].value_remaining == Decimal("20")
    assert issue.new_layers[0].status == "OPEN"


def test_layered_partial_rounding_aggregate_value_matches_layer_actions() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    layer, layers = create_layer([], qty=10, unit_cost=Decimal("3.333333333333"), layer_date=date(2026, 1, 2))
    state = ItemCostState(qty_on_hand=Decimal("10"), value_base=layer.value_remaining, avg_cost=layer.unit_cost)
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-3"), movement_type="OUT",
            transaction_date=date(2026, 1, 3),
        ),
        ctx, state, layers, settings,
    )
    assert len(issue.cost_entries) == 1
    entry = issue.cost_entries[0]
    assert entry.value_delta == Decimal("-9.999999999999")
    assert entry.unit_cost == Decimal("3.333333333333")
    assert entry.layer_id == layer.layer_id
    assert issue.value_delta == entry.value_delta
    assert issue.new_layers[0].qty_remaining == Decimal("7")
    assert issue.new_layers[0].value_remaining == Decimal("23.333333333331")
    assert -entry.value_delta + issue.new_layers[0].value_remaining == layer.value_remaining
    verify_value_conservation(issue.cost_entries, issue.value_delta)


def test_layered_estimated_remainder_uses_weighted_average_and_flags_estimated() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    layer, layers = create_layer([], qty=5, unit_cost=Decimal("4"), layer_date=date(2026, 1, 2))
    state = ItemCostState(
        qty_on_hand=Decimal("5"), value_base=Decimal("20"), avg_cost=Decimal("4"),
        last_purchase_price=Decimal("6"),
    )
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-10"), movement_type="OUT",
            transaction_date=date(2026, 1, 3),
        ),
        ctx, state, layers, settings,
    )
    # Layer 5@4 = 20 + estimated remainder 5@6 = 30 -> 50 over 10 units = 5.00 weighted average.
    assert len(issue.cost_entries) == 1
    entry = issue.cost_entries[0]
    assert entry.qty_delta == Decimal("-10")
    assert entry.value_delta == Decimal("-50")
    assert entry.unit_cost == Decimal("5")
    assert entry.layer_id is None
    assert entry.estimated is True
    assert entry.rounding_residual is False
    assert issue.estimated is True
    assert issue.value_delta == Decimal("-50")
    verify_value_conservation(issue.cost_entries, issue.value_delta)
    assert issue.new_state is not None
    assert issue.new_state.qty_on_hand == Decimal("-5")
    assert issue.new_state.value_base == Decimal("-30")
    assert issue.new_state.status == "UNDERWATER"
    assert len(issue.layer_actions) == 1
    assert issue.layer_actions[0].action == "CONSUME"
    assert issue.layer_actions[0].qty == Decimal("5")
    assert issue.layer_actions[0].value == Decimal("20")
    assert issue.new_layers[0].status == "EXHAUSTED"


def test_layered_outbound_consuming_estimated_layer_is_estimated_and_layer_id_null() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    receipt = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("10"), movement_type="IN",
            transaction_date=date(2026, 1, 2),
        ),
        ctx, ItemCostState(last_purchase_price=Decimal("5")), [], settings,
    )
    assert receipt.estimated is True
    assert receipt.new_layers[0].estimated is True
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-3"), movement_type="OUT",
            transaction_date=date(2026, 1, 3),
        ),
        ctx, receipt.new_state, list(receipt.new_layers), settings,
    )
    assert len(issue.cost_entries) == 1
    entry = issue.cost_entries[0]
    assert (entry.qty_delta, entry.value_delta, entry.unit_cost) == (
        Decimal("-3"), Decimal("-15"), Decimal("5"),
    )
    # A single CONSUME action still gets layer_id NULL because the consumed layer is estimated.
    assert entry.layer_id is None
    assert entry.estimated is True
    assert issue.estimated is True
    assert issue.layer_actions[0].estimated is True
    assert issue.new_layers[0].qty_remaining == Decimal("7")
    assert issue.new_layers[0].value_remaining == Decimal("35")
    assert issue.new_layers[0].status == "OPEN"


def test_layered_estimated_zero_cost_outbound_still_emits_one_entry() -> None:
    """No layers, no last purchase price, negative allowed: one estimated OUT entry (qty, 0 value)."""
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-5"), movement_type="OUT",
            transaction_date=date(2026, 1, 2),
        ),
        ctx, ItemCostState(), [], CostingSettings(),
    )
    assert len(issue.cost_entries) == 1
    entry = issue.cost_entries[0]
    assert entry.movement_type == "OUT"
    assert entry.qty_delta == Decimal("-5")
    assert entry.value_delta == Decimal("0")
    assert entry.unit_cost == Decimal("0")
    assert entry.layer_id is None
    assert entry.estimated is True
    assert issue.estimated is True
    assert issue.value_delta == Decimal("0")
    assert issue.value_delta == sum((draft.value_delta for draft in issue.cost_entries), Decimal("0"))
    assert issue.new_state is not None
    assert issue.new_state.qty_on_hand == Decimal("-5")
    assert issue.new_state.status == "UNDERWATER"


def test_revalue_and_landed_adjust_layer_values_not_quantities() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    first, layers = create_layer([], qty=10, unit_cost=Decimal("4"), layer_date=date(2026, 1, 2))
    second, layers = create_layer(layers, qty=10, unit_cost=Decimal("6"), layer_date=date(2026, 1, 3))
    state = ItemCostState(qty_on_hand=Decimal("20"), value_base=Decimal("100"), avg_cost=Decimal("5"))

    rev = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("0"), movement_type="REVALUE",
            transaction_date=date(2026, 1, 4), value_delta=Decimal("20"),
        ),
        ctx, state, layers, settings,
    )
    assert [action.action for action in rev.layer_actions] == ["REVALUE", "REVALUE"]
    assert [(layer.qty_remaining, layer.value_remaining, layer.unit_cost) for layer in rev.new_layers] == [
        (Decimal("10"), Decimal("48"), Decimal("4.8")),
        (Decimal("10"), Decimal("72"), Decimal("7.2")),
    ]
    assert rev.value_delta == Decimal("20")
    assert rev.cost_entries[0].movement_type == "REVALUE"
    assert rev.new_state is not None
    assert (rev.new_state.qty_on_hand, rev.new_state.value_base, rev.new_state.avg_cost) == (
        Decimal("20"), Decimal("120"), Decimal("6"),
    )
    assert sum((layer.value_remaining for layer in rev.new_layers), Decimal("0")) == rev.new_state.value_base

    landed = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("0"), movement_type="LANDED",
            transaction_date=date(2026, 1, 5), value_delta=Decimal("10"),
        ),
        ctx, rev.new_state, list(rev.new_layers), settings,
    )
    assert [action.action for action in landed.layer_actions] == ["REVALUE", "REVALUE"]
    assert [(layer.qty_remaining, layer.value_remaining, layer.unit_cost) for layer in landed.new_layers] == [
        (Decimal("10"), Decimal("52"), Decimal("5.2")),
        (Decimal("10"), Decimal("78"), Decimal("7.8")),
    ]
    assert landed.cost_entries[0].movement_type == "LANDED"
    assert landed.new_state is not None
    assert (landed.new_state.value_base, landed.new_state.avg_cost) == (Decimal("130"), Decimal("6.5"))
    assert sum((layer.value_remaining for layer in landed.new_layers), Decimal("0")) == Decimal("130")
    # Compensating negative landed cost brings layer values back down proportionally.
    landed_back = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("0"), movement_type="LANDED",
            transaction_date=date(2026, 1, 6), value_delta=Decimal("-10"),
        ),
        ctx, landed.new_state, list(landed.new_layers), settings,
    )
    assert [(layer.qty_remaining, layer.value_remaining, layer.unit_cost) for layer in landed_back.new_layers] == [
        (Decimal("10"), Decimal("48"), Decimal("4.8")),
        (Decimal("10"), Decimal("72"), Decimal("7.2")),
    ]
    assert landed_back.new_state is not None
    assert (landed_back.new_state.value_base, landed_back.new_state.avg_cost) == (Decimal("120"), Decimal("6"))
    assert first.layer_id == landed_back.new_layers[0].layer_id
    assert second.layer_id == landed_back.new_layers[1].layer_id


# --------------------------------------------------------------------------- exact value carry --
def test_create_layer_exact_value_override_avoids_12dp_drift() -> None:
    drifted, _ = create_layer(
        [], qty=15, unit_cost=Decimal("4.666666666667"), layer_date=date(2026, 1, 2)
    )
    assert drifted.value_remaining == Decimal("70.000000000005")
    exact, _ = create_layer(
        [],
        qty=15,
        unit_cost=Decimal("4.666666666667"),
        layer_date=date(2026, 1, 2),
        exact_value=Decimal("70"),
    )
    assert exact.value_remaining == Decimal("70")
    assert exact.unit_cost == Decimal("4.666666666667")
    with pytest.raises(CostingValidationError):
        create_layer(
            [],
            qty=5,
            unit_cost=Decimal("1"),
            layer_date=date(2026, 1, 2),
            exact_value=Decimal("-1"),
        )


def test_layered_exact_inbound_value_carry_avoids_rounding_drift() -> None:
    """Review 19 M1: carry the exact outbound consumed value into the paired inbound leg."""
    engine, ctx, second = _layered_history("FIFO")
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-15"), movement_type="OUT",
            transaction_date=date(2026, 1, 4),
        ),
        ctx, second.new_state, list(second.new_layers), CostingSettings(),
    )
    assert issue.value_delta == Decimal("-70")
    inbound = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("15"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 5), unit_cost=Decimal("4.666666666667"),
            exact_inbound_value=Decimal("70"),
        ),
        ctx, issue.new_state, list(issue.new_layers), CostingSettings(),
    )
    assert inbound.value_delta == Decimal("70")
    assert inbound.unit_cost == Decimal("4.666666666667")
    assert inbound.estimated is False
    entry = inbound.cost_entries[0]
    assert (entry.movement_type, entry.qty_delta, entry.value_delta, entry.unit_cost) == (
        "IN", Decimal("15"), Decimal("70"), Decimal("4.666666666667"),
    )
    assert entry.estimated is False
    assert inbound.new_state is not None
    assert (inbound.new_state.qty_on_hand, inbound.new_state.value_base, inbound.new_state.avg_cost) == (
        Decimal("20"), Decimal("100"), Decimal("5"),
    )
    new_layer = inbound.new_layers[-1]
    assert new_layer.qty_original == Decimal("15")
    assert new_layer.qty_remaining == Decimal("15")
    assert new_layer.unit_cost == Decimal("4.666666666667")
    assert new_layer.value_remaining == Decimal("70")  # not 70.000000000005
    assert sum((layer.value_remaining for layer in inbound.new_layers), Decimal("0")) == Decimal("100")
    assert sum((layer.qty_remaining for layer in inbound.new_layers), Decimal("0")) == Decimal("20")
    verify_layer_conservation(inbound.new_layers)
    verify_value_conservation(inbound.cost_entries, inbound.value_delta)


def test_average_exact_inbound_value_carry_avoids_rounding_drift() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="AVERAGE", location_id="loc-1")
    state = ItemCostState(qty_on_hand=Decimal("5"), value_base=Decimal("30"), avg_cost=Decimal("6"))
    inbound = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("15"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 5), unit_cost=Decimal("4.666666666667"),
            exact_inbound_value=Decimal("70"),
        ),
        ctx, state, [], CostingSettings(),
    )
    assert inbound.value_delta == Decimal("70")  # not 70.000000000005
    assert inbound.unit_cost == Decimal("4.666666666667")
    assert inbound.estimated is False
    assert inbound.cost_entries[0].value_delta == Decimal("70")
    assert inbound.cost_entries[0].estimated is False
    assert inbound.new_state is not None
    assert (inbound.new_state.qty_on_hand, inbound.new_state.value_base, inbound.new_state.avg_cost) == (
        Decimal("20"), Decimal("100"), Decimal("5"),
    )
    assert inbound.new_state.last_purchase_price == Decimal("4.666666666667")


def test_standard_inbound_ignores_exact_inbound_value_and_keeps_ppv() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="STANDARD", location_id="loc-1")
    state = ItemCostState(qty_on_hand=Decimal("5"), value_base=Decimal("30"), avg_cost=Decimal("6"))
    inbound = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("4"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 5), standard_unit_cost=Decimal("6"),
            actual_unit_cost=Decimal("7"), exact_inbound_value=Decimal("99"),
        ),
        ctx, state, [], CostingSettings(),
    )
    assert inbound.value_delta == Decimal("24")  # qty x standard, not the exact value hint
    assert inbound.unit_cost == Decimal("6")
    assert inbound.cost_entries[0].value_delta == Decimal("24")
    assert inbound.estimated is False
    assert inbound.cost_entries[0].estimated is False
    assert inbound.variance_amount == Decimal("4")  # (actual 7 - standard 6) x 4
    assert inbound.new_state is not None
    assert inbound.new_state.value_base == Decimal("54")


def test_exact_inbound_value_requires_positive_quantity_and_non_negative_value() -> None:
    with pytest.raises(CostingValidationError):
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-1"), movement_type="OUT",
            transaction_date=date(2026, 1, 2), exact_inbound_value=Decimal("5"),
        )
    with pytest.raises(CostingValidationError):
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("1"), movement_type="IN",
            transaction_date=date(2026, 1, 2), exact_inbound_value=Decimal("-5"),
        )


# --------------------------------------------------------------------------- worksheet averaging --
@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
def test_layered_worksheet_average_target_below_current_replaces_layers(method: str) -> None:
    """NetSuite parity: worksheet target 5 on 10@4 + 10@6 averages at 5 and loses layer history."""
    engine, ctx, second = _layered_history(method)
    result = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-15"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 4), worksheet_average_layers=True,
        ),
        ctx, second.new_state, list(second.new_layers), CostingSettings(),
    )
    assert result.unit_cost == Decimal("5")
    assert result.value_delta == Decimal("-75")
    assert result.qty_delta == Decimal("-15")
    assert result.estimated is False
    assert len(result.cost_entries) == 1
    entry = result.cost_entries[0]
    assert entry.movement_type == "OUT"
    assert entry.qty_delta == Decimal("-15")
    assert entry.value_delta == Decimal("-75")
    assert entry.unit_cost == Decimal("5")
    assert entry.layer_id is None
    assert entry.estimated is False
    assert entry.rounding_residual is False
    assert [action.action for action in result.layer_actions] == ["CONSUME", "CONSUME", "CREATE"]
    assert [(a.qty, a.value, a.unit_cost) for a in result.layer_actions[:2]] == [
        (Decimal("10"), Decimal("40"), Decimal("4")),
        (Decimal("10"), Decimal("60"), Decimal("6")),
    ]
    create = result.layer_actions[2]
    assert (create.qty, create.value, create.unit_cost) == (Decimal("5"), Decimal("25"), Decimal("5"))
    assert result.new_state is not None
    assert (
        result.new_state.qty_on_hand,
        result.new_state.value_base,
        result.new_state.avg_cost,
    ) == (Decimal("5"), Decimal("25"), Decimal("5"))
    assert len(result.new_layers) == 3
    exhausted = [layer for layer in result.new_layers if layer.status == "EXHAUSTED"]
    open_layers = [layer for layer in result.new_layers if layer.status == "OPEN"]
    assert len(exhausted) == 2
    assert all(layer.qty_remaining == 0 and layer.value_remaining == 0 for layer in exhausted)
    assert len(open_layers) == 1
    new_layer = open_layers[0]
    assert new_layer.layer_seq == 3
    assert new_layer.layer_id == create.layer_id
    assert (
        new_layer.qty_original,
        new_layer.qty_remaining,
        new_layer.unit_cost,
        new_layer.value_remaining,
    ) == (Decimal("5"), Decimal("5"), Decimal("5"), Decimal("25"))
    assert sum((layer.value_remaining for layer in result.new_layers), Decimal("0")) == Decimal("25")
    verify_layer_conservation(result.new_layers)
    verify_value_conservation(result.cost_entries, result.value_delta)


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
def test_layered_worksheet_average_target_zero_exhausts_layers_without_new_layer(method: str) -> None:
    engine, ctx, second = _layered_history(method)
    result = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-20"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 4), worksheet_average_layers=True,
        ),
        ctx, second.new_state, list(second.new_layers), CostingSettings(),
    )
    assert result.value_delta == Decimal("-100")
    entry = result.cost_entries[0]
    assert (entry.movement_type, entry.qty_delta, entry.value_delta, entry.unit_cost) == (
        "OUT", Decimal("-20"), Decimal("-100"), Decimal("5"),
    )
    assert entry.layer_id is None
    assert [action.action for action in result.layer_actions] == ["CONSUME", "CONSUME"]
    assert len(result.new_layers) == 2
    assert all(layer.status == "EXHAUSTED" for layer in result.new_layers)
    assert all(layer.qty_remaining == 0 and layer.value_remaining == 0 for layer in result.new_layers)
    assert result.new_state is not None
    assert (result.new_state.qty_on_hand, result.new_state.value_base) == (Decimal("0"), Decimal("0"))


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
def test_layered_worksheet_average_target_above_current_posts_positive_rollover(method: str) -> None:
    engine, ctx, second = _layered_history(method)
    result = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("5"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 4), worksheet_average_layers=True,
        ),
        ctx, second.new_state, list(second.new_layers), CostingSettings(),
    )
    assert result.unit_cost == Decimal("5")
    assert result.value_delta == Decimal("25")
    entry = result.cost_entries[0]
    assert entry.movement_type == "IN"
    assert entry.qty_delta == Decimal("5")
    assert entry.value_delta == Decimal("25")
    assert entry.unit_cost == Decimal("5")
    assert entry.layer_id is None
    assert entry.estimated is False
    assert [action.action for action in result.layer_actions] == ["CONSUME", "CONSUME", "CREATE"]
    create = result.layer_actions[2]
    assert (create.qty, create.value, create.unit_cost) == (Decimal("25"), Decimal("125"), Decimal("5"))
    assert result.new_state is not None
    assert (
        result.new_state.qty_on_hand,
        result.new_state.value_base,
        result.new_state.avg_cost,
    ) == (Decimal("25"), Decimal("125"), Decimal("5"))
    open_layers = [layer for layer in result.new_layers if layer.status == "OPEN"]
    assert len(open_layers) == 1
    assert open_layers[0].layer_seq == 3
    assert (
        open_layers[0].qty_original,
        open_layers[0].unit_cost,
        open_layers[0].value_remaining,
    ) == (Decimal("25"), Decimal("5"), Decimal("125"))
    verify_layer_conservation(result.new_layers)
    verify_value_conservation(result.cost_entries, result.value_delta)


@pytest.mark.parametrize(
    ("qty_delta", "line_value", "entry_type", "entry_unit", "item_qty", "item_value", "layer_unit", "layer_value"),
    [
        (Decimal("2"), Decimal("6.666666666665"), "IN", Decimal("3.333333333333"), Decimal("5"), Decimal("16.666666666665"), Decimal("3.333333333333"), Decimal("16.666666666665")),
        (Decimal("-1"), Decimal("-3.333333333334"), "OUT", Decimal("3.333333333334"), Decimal("2"), Decimal("6.666666666666"), Decimal("3.333333333333"), Decimal("6.666666666666")),
    ],
)
def test_layered_worksheet_average_non_exact_average_keeps_layer_and_item_exact(
    qty_delta: Decimal,
    line_value: Decimal,
    entry_type: str,
    entry_unit: Decimal,
    item_qty: Decimal,
    item_value: Decimal,
    layer_unit: Decimal,
    layer_value: Decimal,
) -> None:
    """3 units / 10 value (avg 3.333333333333): target 5 or 2 keeps layer value == item value."""
    first, layers = create_layer([], qty=2, unit_cost=Decimal("3"), layer_date=date(2026, 1, 2))
    second, layers = create_layer(layers, qty=1, unit_cost=Decimal("4"), layer_date=date(2026, 1, 3))
    assert first.value_remaining == Decimal("6") and second.value_remaining == Decimal("4")
    state = ItemCostState(
        qty_on_hand=Decimal("3"), value_base=Decimal("10"), avg_cost=Decimal("3.333333333333")
    )
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    result = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=qty_delta, movement_type="ADJUST",
            transaction_date=date(2026, 1, 4), worksheet_average_layers=True,
        ),
        ctx, state, layers, CostingSettings(),
    )
    assert result.value_delta == line_value
    entry = result.cost_entries[0]
    assert entry.movement_type == entry_type
    assert entry.unit_cost == entry_unit
    assert entry.value_delta == line_value
    assert entry.layer_id is None
    assert result.new_state is not None
    assert (result.new_state.qty_on_hand, result.new_state.value_base, result.new_state.avg_cost) == (
        item_qty, item_value, Decimal("3.333333333333"),
    )
    open_layers = [layer for layer in result.new_layers if layer.status == "OPEN"]
    assert len(open_layers) == 1
    new_layer = open_layers[0]
    assert (new_layer.qty_remaining, new_layer.unit_cost, new_layer.value_remaining) == (
        item_qty, layer_unit, layer_value,
    )
    assert sum((layer.value_remaining for layer in result.new_layers), Decimal("0")) == item_value
    assert sum((action.value for action in result.layer_actions if action.action == "CONSUME"), Decimal("0")) == Decimal("10")
    verify_layer_conservation(result.new_layers)


def test_layered_worksheet_average_fallback_bases_when_no_positive_on_hand() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    # qty_on_hand == 0 with a recorded avg_cost: use avg_cost, not estimated.
    from_avg = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("5"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 2), worksheet_average_layers=True,
        ),
        ctx, ItemCostState(qty_on_hand=Decimal("0"), value_base=Decimal("0"), avg_cost=Decimal("4")),
        [], CostingSettings(),
    )
    assert (from_avg.value_delta, from_avg.unit_cost, from_avg.estimated) == (
        Decimal("20"), Decimal("4"), False,
    )
    assert from_avg.new_state is not None
    assert (from_avg.new_state.qty_on_hand, from_avg.new_state.value_base, from_avg.new_state.avg_cost) == (
        Decimal("5"), Decimal("20"), Decimal("4"),
    )
    # Empty item with no cost basis: avg 0, estimated, one zero-value layer (INV-10 still holds).
    empty = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("5"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 2), worksheet_average_layers=True,
        ),
        ctx, ItemCostState(), [], CostingSettings(),
    )
    assert empty.estimated is True
    assert empty.value_delta == Decimal("0")
    entry = empty.cost_entries[0]
    assert (entry.movement_type, entry.qty_delta, entry.value_delta, entry.unit_cost, entry.estimated) == (
        "IN", Decimal("5"), Decimal("0"), Decimal("0"), True,
    )
    assert [action.action for action in empty.layer_actions] == ["CREATE"]
    assert len(empty.new_layers) == 1
    assert empty.new_layers[0].estimated is True
    assert (empty.new_layers[0].qty_remaining, empty.new_layers[0].value_remaining) == (
        Decimal("5"), Decimal("0"),
    )
    assert empty.new_state is not None
    assert (empty.new_state.qty_on_hand, empty.new_state.value_base, empty.new_state.avg_cost) == (
        Decimal("5"), Decimal("0"), Decimal("0"),
    )
    # Last purchase price is a fallback basis only when avg_cost is not positive (estimated=True).
    from_lpp = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("2"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 2), worksheet_average_layers=True,
        ),
        ctx, ItemCostState(last_purchase_price=Decimal("6")), [], CostingSettings(),
    )
    assert (from_lpp.value_delta, from_lpp.unit_cost, from_lpp.estimated) == (
        Decimal("12"), Decimal("6"), True,
    )
    assert from_lpp.new_state is not None and from_lpp.new_state.value_base == Decimal("12")
    # A caller-supplied unit cost is a cost basis (not estimated) when nothing else exists.
    from_unit = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("2"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 2), unit_cost=Decimal("3"),
            worksheet_average_layers=True,
        ),
        ctx, ItemCostState(), [], CostingSettings(),
    )
    assert (from_unit.value_delta, from_unit.unit_cost, from_unit.estimated) == (
        Decimal("6"), Decimal("3"), False,
    )


def test_layered_non_worksheet_adjustment_keeps_normal_layer_costing() -> None:
    """The averaging flag is gated: T-07 adjustment without it still consumes layers/history."""
    engine, ctx, second = _layered_history("FIFO")
    result = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-15"), movement_type="ADJUST",
            transaction_date=date(2026, 1, 4),
        ),
        ctx, second.new_state, list(second.new_layers), CostingSettings(),
    )
    assert result.value_delta == Decimal("-70")
    assert result.unit_cost == Decimal("4.666666666667")
    assert [action.action for action in result.layer_actions] == ["CONSUME", "CONSUME"]
    assert result.new_state is not None
    assert (result.new_state.qty_on_hand, result.new_state.value_base, result.new_state.avg_cost) == (
        Decimal("5"), Decimal("30"), Decimal("6"),
    )
    assert len(result.new_layers) == 2
    assert result.new_layers[0].status == "EXHAUSTED"
    assert result.new_layers[1].status == "OPEN"
    assert (result.new_layers[1].unit_cost, result.new_layers[1].value_remaining) == (
        Decimal("6"), Decimal("30"),
    )


# --------------------------------------------------------------------------- review 20 residuals --
def test_consume_layers_partial_take_uses_value_ratio_on_exact_carry_layer() -> None:
    """FS-05 §5.4 / review 20 note 1: partial take = q12(value_remaining × take / qty_remaining)."""
    layer, layers = create_layer(
        [],
        qty=15,
        unit_cost=Decimal("4.666666666667"),
        layer_date=date(2026, 1, 2),
        exact_value=Decimal("70"),
    )
    # The pre-fix formula q12(take × unit_cost) drifts by 1e-12 from the layer's exact value.
    assert q12(Decimal("3") * layer.unit_cost) == Decimal("14.000000000001")
    remaining, actions, value, estimated, estimated_unit_cost = consume_layers(
        layers,
        3,
        method="FIFO",
        allow_negative=False,
        last_purchase_price=None,
        estimated_allowed=False,
        layer_date=date(2026, 1, 3),
    )
    assert estimated is False and estimated_unit_cost == Decimal("0")
    assert value == Decimal("14")  # exact ratio q12(70 × 3 / 15), not 14.000000000001
    assert len(actions) == 1
    assert (actions[0].qty, actions[0].value, actions[0].unit_cost) == (
        Decimal("3"),
        Decimal("14"),
        Decimal("4.666666666667"),
    )
    assert actions[0].estimated is False
    assert (remaining[0].qty_remaining, remaining[0].value_remaining, remaining[0].status) == (
        Decimal("12"),
        Decimal("56"),
        "OPEN",
    )
    assert remaining[0].unit_cost == Decimal("4.666666666667")  # layer unit cost is unchanged
    assert value + remaining[0].value_remaining == layer.value_remaining == Decimal("70")
    verify_layer_conservation(remaining)
    # Consuming the rest takes the exact remaining value: total consumption == original 70.
    exhausted, full_actions, full_value, full_estimated, _ = consume_layers(
        remaining,
        12,
        method="FIFO",
        allow_negative=False,
        last_purchase_price=None,
        estimated_allowed=False,
        layer_date=date(2026, 1, 4),
    )
    assert full_estimated is False
    assert full_value == Decimal("56")
    assert full_actions[0].value == Decimal("56")
    assert exhausted[0].status == "EXHAUSTED"
    assert (exhausted[0].qty_remaining, exhausted[0].value_remaining) == (Decimal("0"), Decimal("0"))
    assert value + full_value == Decimal("70")


def test_weighted_layer_partial_take_uses_ratio_and_conserves_value_after_revalue() -> None:
    """Weighted (revalued) single layer: take 2 of 3 @ value 10 splits 6.666666666667 + 3.333333333333."""
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    receipt = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("3"), movement_type="IN",
            transaction_date=date(2026, 1, 2), unit_cost=Decimal("2.5"),
        ),
        ctx, ItemCostState(), [], settings,
    )
    revalued = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("0"), movement_type="REVALUE",
            transaction_date=date(2026, 1, 3), value_delta=Decimal("2.5"),
        ),
        ctx, receipt.new_state, list(receipt.new_layers), settings,
    )
    weighted = revalued.new_layers[0]
    assert (weighted.qty_remaining, weighted.value_remaining, weighted.unit_cost) == (
        Decimal("3"), Decimal("10"), Decimal("3.333333333333"),
    )
    # Pre-fix q12(take × unit_cost) would have consumed 6.666666666666 and stranded 3.333333333334.
    assert q12(Decimal("2") * weighted.unit_cost) == Decimal("6.666666666666")
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-2"), movement_type="OUT",
            transaction_date=date(2026, 1, 4),
        ),
        ctx, revalued.new_state, list(revalued.new_layers), settings,
    )
    entry = issue.cost_entries[0]
    assert entry.movement_type == "OUT"
    assert (entry.qty_delta, entry.value_delta) == (Decimal("-2"), Decimal("-6.666666666667"))
    assert entry.unit_cost == Decimal("3.333333333334")
    assert entry.layer_id == weighted.layer_id
    assert entry.estimated is False
    assert len(issue.layer_actions) == 1
    assert issue.layer_actions[0].value == Decimal("6.666666666667")
    assert issue.new_layers[0].qty_remaining == Decimal("1")
    assert issue.new_layers[0].value_remaining == Decimal("3.333333333333")
    assert issue.new_layers[0].unit_cost == Decimal("3.333333333333")
    assert issue.new_layers[0].status == "OPEN"
    assert -entry.value_delta + issue.new_layers[0].value_remaining == Decimal("10")
    assert issue.new_state is not None
    assert (issue.new_state.qty_on_hand, issue.new_state.value_base, issue.new_state.avg_cost) == (
        Decimal("1"), Decimal("3.333333333333"), Decimal("3.333333333333"),
    )
    verify_value_conservation(issue.cost_entries, issue.value_delta)
    verify_layer_conservation(issue.new_layers)
    # Consuming the remaining unit takes the exact remaining value: total consumption == 10.
    final = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-1"), movement_type="OUT",
            transaction_date=date(2026, 1, 5),
        ),
        ctx, issue.new_state, list(issue.new_layers), settings,
    )
    assert final.cost_entries[0].value_delta == Decimal("-3.333333333333")
    assert final.new_layers[0].status == "EXHAUSTED"
    assert final.new_state is not None
    assert (final.new_state.qty_on_hand, final.new_state.value_base) == (Decimal("0"), Decimal("0"))
    assert -entry.value_delta - final.cost_entries[0].value_delta == Decimal("10")
    verify_value_conservation(final.cost_entries, final.value_delta)


def test_full_layer_take_and_exact_cost_partial_behaviour_unchanged() -> None:
    """Whole-layer take removes exact value_remaining; exact unit-cost partial splits are unchanged."""
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    layer, layers = create_layer(
        [],
        qty=15,
        unit_cost=Decimal("4.666666666667"),
        layer_date=date(2026, 1, 2),
        exact_value=Decimal("70"),
    )
    assert q12(Decimal("15") * layer.unit_cost) == Decimal("70.000000000005")
    state = ItemCostState(
        qty_on_hand=Decimal("15"), value_base=Decimal("70"), avg_cost=Decimal("4.666666666667")
    )
    full = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-15"), movement_type="OUT",
            transaction_date=date(2026, 1, 3),
        ),
        ctx, state, layers, settings,
    )
    entry = full.cost_entries[0]
    assert (entry.qty_delta, entry.value_delta, entry.unit_cost) == (
        Decimal("-15"), Decimal("-70"), Decimal("4.666666666667"),
    )
    assert entry.layer_id == layer.layer_id
    assert full.new_layers[0].status == "EXHAUSTED"
    assert (full.new_layers[0].qty_remaining, full.new_layers[0].value_remaining) == (
        Decimal("0"), Decimal("0"),
    )
    assert full.new_state is not None
    assert (full.new_state.qty_on_hand, full.new_state.value_base) == (Decimal("0"), Decimal("0"))
    verify_value_conservation(full.cost_entries, full.value_delta)
    # Exact-cost layer: ratio formula == take × unit_cost; partial and full take are unchanged.
    exact, exact_layers = create_layer([], qty=10, unit_cost=Decimal("5"), layer_date=date(2026, 1, 2))
    exact_state = ItemCostState(qty_on_hand=Decimal("10"), value_base=Decimal("50"), avg_cost=Decimal("5"))
    partial = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-4"), movement_type="OUT",
            transaction_date=date(2026, 1, 4),
        ),
        ctx, exact_state, exact_layers, settings,
    )
    assert (partial.cost_entries[0].value_delta, partial.cost_entries[0].unit_cost) == (
        Decimal("-20"), Decimal("5"),
    )
    assert partial.cost_entries[0].layer_id == exact.layer_id
    assert (partial.new_layers[0].qty_remaining, partial.new_layers[0].value_remaining) == (
        Decimal("6"), Decimal("30"),
    )
    verify_value_conservation(partial.cost_entries, partial.value_delta)
    verify_layer_conservation(partial.new_layers)


def test_exact_inbound_estimated_propagates_to_layered_destination_layer_and_entry() -> None:
    """Review 20 note 3: paired transfer inbound inherits the source outbound's estimated flag."""
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="FIFO", location_id="loc-1")
    settings = CostingSettings()
    inbound = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("15"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 5), unit_cost=Decimal("4.666666666667"),
            exact_inbound_value=Decimal("70"), exact_inbound_estimated=True,
        ),
        ctx, ItemCostState(), [], settings,
    )
    assert inbound.estimated is True
    entry = inbound.cost_entries[0]
    assert (entry.movement_type, entry.qty_delta, entry.value_delta, entry.unit_cost) == (
        "IN", Decimal("15"), Decimal("70"), Decimal("4.666666666667"),
    )
    assert entry.estimated is True
    layer = inbound.new_layers[0]
    assert entry.layer_id == layer.layer_id
    assert (layer.qty_remaining, layer.value_remaining, layer.unit_cost) == (
        Decimal("15"), Decimal("70"), Decimal("4.666666666667"),
    )
    assert layer.estimated is True
    assert [action.action for action in inbound.layer_actions] == ["CREATE"]
    assert inbound.layer_actions[0].estimated is True
    verify_value_conservation(inbound.cost_entries, inbound.value_delta)
    verify_layer_conservation(inbound.new_layers)
    # Consuming the estimated destination layer keeps the outbound cost estimated, and the
    # review 20 note 1 ratio split applies (15/70 take 3 -> 14 exact, layer 12/56).
    issue = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("-3"), movement_type="OUT",
            transaction_date=date(2026, 1, 6),
        ),
        ctx, inbound.new_state, list(inbound.new_layers), settings,
    )
    assert issue.estimated is True
    assert issue.cost_entries[0].estimated is True
    assert issue.cost_entries[0].layer_id is None  # estimated single-layer consume -> no layer_id
    assert issue.cost_entries[0].value_delta == Decimal("-14")
    assert (issue.new_layers[0].qty_remaining, issue.new_layers[0].value_remaining) == (
        Decimal("12"), Decimal("56"),
    )


@pytest.mark.parametrize("method", ["AVERAGE", "GROUP_AVERAGE"])
def test_exact_inbound_estimated_propagates_to_average_and_group_destination(method: str) -> None:
    engine = CostingEngine()
    kwargs: dict[str, object] = {
        "item_id": "item-1",
        "costing_method": method,
        "location_id": None if method == "GROUP_AVERAGE" else "loc-1",
    }
    if method == "GROUP_AVERAGE":
        kwargs["location_costing_group_id"] = "grp-1"
    ctx = CostObject(**kwargs)  # type: ignore[arg-type]
    state = ItemCostState(qty_on_hand=Decimal("5"), value_base=Decimal("30"), avg_cost=Decimal("6"))
    inbound = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("15"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 5), unit_cost=Decimal("4.666666666667"),
            exact_inbound_value=Decimal("70"), exact_inbound_estimated=True,
        ),
        ctx, state, [], CostingSettings(),
    )
    assert inbound.estimated is True
    assert (inbound.value_delta, inbound.unit_cost) == (Decimal("70"), Decimal("4.666666666667"))
    entry = inbound.cost_entries[0]
    assert (entry.movement_type, entry.qty_delta, entry.value_delta, entry.unit_cost) == (
        "IN", Decimal("15"), Decimal("70"), Decimal("4.666666666667"),
    )
    assert entry.estimated is True
    assert inbound.new_state is not None
    assert (inbound.new_state.qty_on_hand, inbound.new_state.value_base, inbound.new_state.avg_cost) == (
        Decimal("20"), Decimal("100"), Decimal("5"),
    )
    verify_value_conservation(inbound.cost_entries, inbound.value_delta)


def test_standard_inbound_propagates_estimated_flag_without_changing_standard_value_or_ppv() -> None:
    engine = CostingEngine()
    ctx = CostObject(item_id="item-1", costing_method="STANDARD", location_id="loc-1")
    state = ItemCostState(qty_on_hand=Decimal("5"), value_base=Decimal("30"), avg_cost=Decimal("6"))
    inbound = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("4"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 5), standard_unit_cost=Decimal("6"),
            actual_unit_cost=Decimal("7"), exact_inbound_value=Decimal("99"),
            exact_inbound_estimated=True,
        ),
        ctx, state, [], CostingSettings(),
    )
    assert (inbound.value_delta, inbound.unit_cost, inbound.variance_amount) == (
        Decimal("24"), Decimal("6"), Decimal("4"),
    )
    assert inbound.estimated is True
    in_entry = inbound.cost_entries[0]
    assert (in_entry.movement_type, in_entry.qty_delta, in_entry.value_delta) == (
        "IN", Decimal("4"), Decimal("24"),
    )
    assert in_entry.estimated is True
    assert inbound.new_state is not None and inbound.new_state.value_base == Decimal("54")
    # Without the propagated flag, standard inbound stays exact/non-estimated (existing behavior).
    plain = engine.value_movement(
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("4"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 5), standard_unit_cost=Decimal("6"),
            actual_unit_cost=Decimal("7"), exact_inbound_value=Decimal("99"),
        ),
        ctx, state, [], CostingSettings(),
    )
    assert plain.estimated is False
    assert plain.cost_entries[0].estimated is False
    assert plain.value_delta == Decimal("24")


def test_exact_inbound_estimated_requires_exact_inbound_value() -> None:
    with pytest.raises(CostingValidationError):
        ValueMovement(
            item_id="item-1", qty_delta=Decimal("1"), movement_type="TRANSFER",
            transaction_date=date(2026, 1, 2), exact_inbound_estimated=True,
        )
