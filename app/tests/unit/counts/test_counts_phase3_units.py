"""Phase 3 counts engine units: snapshot UoM/qty_class, T-23 consigned routing, invariants (D-05/D-15)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.modules.counts.engine import (
    POSITION_QTY_CLASS,
    CountPosition,
    assert_postable_consigned_lines,
    assert_postable_lines,
    assert_snapshot_consistency,
    build_snapshot_rows,
    build_t20_movements,
    build_t23_command,
    build_t23_movements,
)
from app.modules.counts.errors import CountsValidationError, ProhibitedCountType


def _position(**overrides) -> CountPosition:
    defaults = dict(
        item_id=str(uuid4()), location_id=str(uuid4()), inventory_status_id=str(uuid4()),
        uom_id=str(uuid4()), qty_on_hand=Decimal("10"), value_base=Decimal("40"),
    )
    defaults.update(overrides)
    return CountPosition(**defaults)


def _line(snapshot: str = "10", counted: str | None = "7", **extra):
    row = {
        "id": str(uuid4()),
        "item_id": str(uuid4()),
        "location_id": str(uuid4()),
        "inventory_status_id": str(uuid4()),
        "uom_id": str(uuid4()),
        "ownership": "OWNED",
        "snapshot_qty": Decimal(snapshot),
        "snapshot_value_base": Decimal("40"),
        "counted_qty": None if counted is None else Decimal(counted),
    }
    row.update(extra)
    return row


def _count() -> dict:
    return {
        "id": uuid4(), "count_number": "CNT-P3", "count_date": date(2026, 10, 23),
        "status": "APPROVED", "count_type": "MANUAL",
    }


def test_snapshot_rows_carry_base_uom_and_on_hand_qty_class() -> None:
    position = _position()
    row = build_snapshot_rows(
        inventory_count_id=str(uuid4()), positions=[position], snapshot_at=datetime.now(UTC)
    )[0]
    values = row.as_values(str(uuid4()))
    assert values["uom_id"] == position.uom_id
    assert values["qty_class"] == POSITION_QTY_CLASS == "ON_HAND"


def test_count_position_rejects_missing_uom_and_non_on_hand_qty_class() -> None:
    with pytest.raises(CountsValidationError):
        _position(uom_id="")
    with pytest.raises(CountsValidationError):
        _position(qty_class="IN_TRANSIT")


def test_t23_command_builds_consigned_adjust_movements() -> None:
    count = _count()
    line = _line(snapshot="2", counted="1", ownership="CONSIGNED", snapshot_value_base=Decimal("8"))
    command = build_t23_command(count=count, lines=[line])
    assert command["posting_type"] == "T-23"
    assert command["source_doc_type"] == "INVENTORY_COUNT"
    assert command["source_doc_id"] == str(count["id"])
    assert command["idempotency_key"] == f"count:{count['id']}:consigned"
    movement = command["movements"][0]
    assert movement["ownership"] == "CONSIGNED"
    assert movement["movement_type"] == "CONSIGNED_ADJUST"
    assert movement["qty_class"] == "ON_HAND"
    assert movement["qty"] == Decimal("-1.000000000000")
    assert movement["unit_cost"] == Decimal("4")
    assert movement["value_base"] == Decimal("-4")


def test_t23_skips_zero_variance_and_uncounted_lines() -> None:
    count = _count()
    zero = _line(snapshot="5", counted="5", ownership="CONSIGNED")
    uncounted = _line(snapshot="5", counted=None, ownership="CONSIGNED")
    assert build_t23_movements(count=count, lines=[zero, uncounted]) == []


def test_t23_rejects_owned_lines() -> None:
    with pytest.raises(CountsValidationError) as exc:
        build_t23_movements(count=_count(), lines=[_line(ownership="OWNED")])
    assert exc.value.code == "COUNT_OWNERSHIP_MISMATCH"


def test_t20_still_rejects_consigned_lines_and_tags_on_hand() -> None:
    consigned = _line(ownership="CONSIGNED")
    with pytest.raises(ProhibitedCountType):
        build_t20_movements(count=_count(), lines=[consigned])
    with pytest.raises(ProhibitedCountType):
        assert_postable_lines([consigned])
    owned = _line(ownership="OWNED")
    movement = build_t20_movements(count=_count(), lines=[owned])[0]
    assert movement["ownership"] == "OWNED"
    assert movement["qty_class"] == "ON_HAND"
    assert movement["movement_type"] == "COUNT_VARIANCE"


def test_consigned_postability_requires_consigned_ownership() -> None:
    with pytest.raises(CountsValidationError):
        assert_postable_consigned_lines([_line(ownership="OWNED")])
    assert_postable_consigned_lines([_line(ownership="CONSIGNED")])  # no exception


def test_snapshot_consistency_checks_qty_uom_and_qty_class() -> None:
    line = _line(snapshot="10", counted="7")
    snapshot = {
        "id": str(uuid4()),
        "item_id": line["item_id"],
        "location_id": line["location_id"],
        "bin_id": None,
        "lot_id": None,
        "serial_id": None,
        "inventory_status_id": line["inventory_status_id"],
        "ownership": "OWNED",
        "uom_id": line["uom_id"],
        "qty_class": "ON_HAND",
        "snapshot_qty": Decimal("10"),
        "snapshot_at": "2026-10-23T12:00:00+00:00",
    }
    assert_snapshot_consistency([line], [snapshot])

    mismatch_qty = [snapshot, {**snapshot, "snapshot_qty": Decimal("9")}]
    with pytest.raises(CountsValidationError):
        assert_snapshot_consistency([line], mismatch_qty)

    mismatch_uom = {**snapshot, "uom_id": str(uuid4())}
    with pytest.raises(CountsValidationError):
        assert_snapshot_consistency([line], [mismatch_uom])

    transit_class = {**snapshot, "qty_class": "IN_TRANSIT"}
    with pytest.raises(CountsValidationError):
        assert_snapshot_consistency([line], [transit_class])

    with pytest.raises(CountsValidationError):
        assert_snapshot_consistency([line], [])
