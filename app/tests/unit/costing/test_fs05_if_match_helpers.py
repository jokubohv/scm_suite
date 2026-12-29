"""Unit checks for the FS-05 If-Match precondition parser and error classes (no DB)."""

from __future__ import annotations

import pytest

from app.api.routers.costing.router import _check_body_version, _parse_if_match
from app.modules.costing.errors import CostingPreconditionInvalid, CostingStaleVersion, CostingValidationError
from app.modules.costing.service import _require_version


def test_parse_absent_returns_none() -> None:
    assert _parse_if_match(None) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3", 3),
        ('"3"', 3),
        (' "4" ', 4),
        ('W/"5"', 5),
        ("W/6", 6),
    ],
)
def test_parse_accepts_positive_integer_and_etag_forms(raw: str, expected: int) -> None:
    assert _parse_if_match(raw) == expected


@pytest.mark.parametrize("raw", ["", "  ", "abc", "0", "-1", "*", 'W/"0"', '"2', '2"', "1, 2", "3.0"])
def test_parse_malformed_is_422_precondition_invalid(raw: str) -> None:
    with pytest.raises(CostingValidationError) as exc:
        _parse_if_match(raw)
    assert exc.value.code == "PRECONDITION_INVALID"
    assert exc.value.status_code == 422


def test_body_version_mismatch_is_422_and_match_or_absent_is_ok() -> None:
    _check_body_version(None, 1)  # no header -> body version ignored
    _check_body_version(2, None)
    _check_body_version(2, 2)
    _check_body_version(2, "2")
    with pytest.raises(CostingValidationError) as mismatch:
        _check_body_version(2, 1)
    assert mismatch.value.code == "PRECONDITION_INVALID"
    assert mismatch.value.status_code == 422
    with pytest.raises(CostingValidationError) as bad:
        _check_body_version(2, "not-int")
    assert bad.value.code == "PRECONDITION_INVALID"
    with pytest.raises(CostingValidationError):
        _check_body_version(1, True)


def test_stale_version_error_is_412_stale_version() -> None:
    error = CostingStaleVersion("stale", details={"expected_version": 1, "current_version": 2})
    assert error.code == "STALE_VERSION"
    assert error.status_code == 412
    problem = error.to_problem()
    assert problem["status"] == 412 and problem["code"] == "STALE_VERSION"
    assert CostingPreconditionInvalid("bad").code == "PRECONDITION_INVALID"


def test_require_version_accepts_absent_or_equal_and_rejects_stale() -> None:
    row = {"version": 3}
    _require_version(row, None, "resource")
    _require_version(row, 3, "resource")
    with pytest.raises(CostingStaleVersion) as exc:
        _require_version(row, 2, "resource")
    assert exc.value.details == {"expected_version": 2, "current_version": 3}
