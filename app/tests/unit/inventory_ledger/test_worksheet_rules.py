"""Pure unit tests for P4-5a worksheet rules (worksheet_type, line cap, static line prohibitions)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.inventory_ledger.errors import InvalidWorksheetType, WorksheetLineLimitExceeded
from app.modules.inventory_ledger.worksheet_rules import (
    DEFAULT_SNAPSHOT_TOLERANCE,
    WORKSHEET_LINE_LIMIT,
    assert_worksheet_line_limit,
    line_payload_violation,
    normalise_worksheet_type,
    parse_require_approval,
    parse_snapshot_tolerance,
)


def test_normalise_worksheet_type_accepts_only_absolute() -> None:
    assert normalise_worksheet_type("ABSOLUTE") == "ABSOLUTE"
    assert normalise_worksheet_type(" absolute ") == "ABSOLUTE"
    assert normalise_worksheet_type(None, default="ABSOLUTE") == "ABSOLUTE"
    assert normalise_worksheet_type("", default="ABSOLUTE") == "ABSOLUTE"
    for bad in ("INCREMENTAL", "RELATIVE", "PARTIAL", 1, [], None, "", "  "):
        with pytest.raises(InvalidWorksheetType) as excinfo:
            normalise_worksheet_type(bad)
        assert excinfo.value.code == "INVALID_WORKSHEET_TYPE"
        assert excinfo.value.http_status == 422
        assert excinfo.value.details["allowed"] == ["ABSOLUTE"]
        assert excinfo.value.details["field"] == "worksheet_type"


def test_line_payload_violation_flags_lot_serial_and_non_owned() -> None:
    assert line_payload_violation() is None
    assert line_payload_violation(lot_id=None, serial_id=None, ownership=None) is None
    assert line_payload_violation(ownership="OWNED") is None
    assert line_payload_violation(ownership="owned") is None
    assert line_payload_violation(lot_id="lot-1")["reason"] == "LOT_SERIAL_LINE"
    assert line_payload_violation(lot_id="lot-1")["field"] == "lot_id"
    assert line_payload_violation(serial_id="ser-1")["reason"] == "LOT_SERIAL_LINE"
    assert line_payload_violation(serial_id="ser-1")["field"] == "serial_id"
    assert line_payload_violation(ownership="CONSIGNED")["reason"] == "CONSIGNED_OWNERSHIP"
    assert line_payload_violation(ownership="IN_TRANSIT")["reason"] == "NON_OWNED_OWNERSHIP"
    assert line_payload_violation(ownership="")["reason"] == "NON_OWNED_OWNERSHIP"
    # A numbered line is reported as such even when ownership is also invalid.
    assert line_payload_violation(lot_id="lot-1", ownership="CONSIGNED")["reason"] == "LOT_SERIAL_LINE"


def test_line_limit_boundary() -> None:
    assert WORKSHEET_LINE_LIMIT == 1000
    assert_worksheet_line_limit(0)
    assert_worksheet_line_limit(1000)
    with pytest.raises(WorksheetLineLimitExceeded) as excinfo:
        assert_worksheet_line_limit(1001)
    assert excinfo.value.code == "WORKSHEET_LINE_LIMIT_EXCEEDED"
    assert excinfo.value.http_status == 422
    assert excinfo.value.details == {"lines": 1001, "max_lines": 1000}


def test_parse_snapshot_tolerance_defaults_and_rejects_invalid_values() -> None:
    """Unseeded/invalid/negative tolerance settings must never weaken the FS-04 default guard."""
    assert DEFAULT_SNAPSHOT_TOLERANCE == Decimal("0.000000000001")
    assert parse_snapshot_tolerance(None) == DEFAULT_SNAPSHOT_TOLERANCE
    assert parse_snapshot_tolerance("0.5") == Decimal("0.5")
    assert parse_snapshot_tolerance('"2.25"') == Decimal("2.25")
    assert parse_snapshot_tolerance(5) == Decimal("5")
    assert parse_snapshot_tolerance(0) == Decimal("0")
    for bad in ("-5", -0.1, "abc", "", "NaN", "Infinity"):
        assert parse_snapshot_tolerance(bad) == DEFAULT_SNAPSHOT_TOLERANCE


def test_parse_require_approval_defaults_true_and_handles_booleans() -> None:
    """FS-04 approval policy is on by default and only an explicit false disables it."""
    assert parse_require_approval(None) is True
    assert parse_require_approval("") is True
    assert parse_require_approval("unrecognised") is True
    assert parse_require_approval(True) is True
    assert parse_require_approval(False) is False
    assert parse_require_approval(1) is True
    assert parse_require_approval(0) is False
    for truthy in ("true", "TRUE", " true ", '"true"', "1", "yes", "ON"):
        assert parse_require_approval(truthy) is True, truthy
    for falsy in ("false", "FALSE", " false ", '"false"', "0", "no", "off"):
        assert parse_require_approval(falsy) is False, falsy
