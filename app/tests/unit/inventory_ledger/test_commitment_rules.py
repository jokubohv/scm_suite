"""FS-04 unit: commitment/availability pure rules and the Phase 3 derived-state formulas.

D-03 / G-10 / C-06: outstanding = committed - fulfilled - released; state is derived from quantities
(no reopen edge); backordered = outstanding - active allocated; D-02 incoterm normalisation accepts
legacy SOURCE/DESTINATION as well as EXW/DAP.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.inventory_ledger.documents import (
    backordered_qty,
    commitment_status,
    normalise_incoterm,
    outstanding_qty,
)
from app.modules.inventory_ledger.service import availability


def test_available_cannot_be_negative() -> None:
    assert availability(Decimal("5"), Decimal("5")) == Decimal("0")
    assert availability(Decimal("5"), Decimal("9")) == Decimal("0")


def test_committed_rollup_bounds() -> None:
    on_hand, committed = Decimal("10"), Decimal("3")
    assert committed <= on_hand
    assert availability(on_hand, committed) == Decimal("7")


def test_outstanding_qty_uses_fulfilled_and_released() -> None:
    assert outstanding_qty("6", "0", "0") == Decimal("6")
    assert outstanding_qty("6", "2", "0") == Decimal("4")
    assert outstanding_qty("6", "2", "3") == Decimal("1")
    # Never negative, even if a legacy row has inconsistent quantities.
    assert outstanding_qty("6", "6", "0") == Decimal("0")
    assert outstanding_qty("6", "7", "0") == Decimal("0")


def test_commitment_status_has_no_reopen_edge() -> None:
    # ACTIVE / PARTIALLY_FULFILLED while quantity remains.
    assert commitment_status("10", "0", "0") == "ACTIVE"
    assert commitment_status("10", "4", "0") == "PARTIALLY_FULFILLED"
    assert commitment_status("10", "0", "4") == "ACTIVE"
    assert commitment_status("10", "4", "3") == "PARTIALLY_FULFILLED"
    # Terminal: fully fulfilled, or remaining released (even after a partial fulfilment).
    assert commitment_status("10", "10", "0") == "FULFILLED"
    assert commitment_status("10", "4", "6") == "RELEASED"
    assert commitment_status("10", "0", "10") == "RELEASED"
    # Once terminal, releasing more can never reopen to ACTIVE/PARTIALLY_FULFILLED.
    assert commitment_status("10", "10", "0") != "ACTIVE"
    assert commitment_status("10", "0", "10") != "ACTIVE"


def test_backordered_is_outstanding_minus_active_allocations() -> None:
    assert backordered_qty("10", "0", "0", "10") == Decimal("0")
    assert backordered_qty("10", "0", "0", "7") == Decimal("3")
    assert backordered_qty("10", "4", "0", "6") == Decimal("0")
    assert backordered_qty("10", "4", "0", "2") == Decimal("4")
    assert backordered_qty("10", "10", "0", "0") == Decimal("0")
    assert backordered_qty("10", "0", "0", "12") == Decimal("0")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "DAP"),
        ("DAP", "DAP"),
        ("dap", "DAP"),
        ("EXW", "EXW"),
        ("SOURCE", "DAP"),  # legacy: source-owned in transit == DAP timing
        ("DESTINATION", "EXW"),  # legacy: destination-owned at shipping == EXW timing
    ],
)
def test_incoterm_normalisation(raw, expected) -> None:
    assert normalise_incoterm(raw) == expected


def test_incoterm_rejects_unknown_value() -> None:
    from app.modules.inventory_ledger.errors import ValidationFailed

    with pytest.raises(ValidationFailed):
        normalise_incoterm("FOB")
