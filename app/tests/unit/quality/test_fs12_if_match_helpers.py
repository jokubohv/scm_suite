"""Unit checks for the FS-12 If-Match precondition parser and error classes (no DB)."""

from __future__ import annotations

import pytest

from app.api.routers.quality.router import _parse_if_match, _precondition
from app.modules.quality.errors import PreconditionInvalid, StaleVersion, ValidationError
from app.modules.quality.service import _require_version


def test_parse_absent_returns_none() -> None:
    assert _parse_if_match(None) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("3", 3), ('"3"', 3), (' "4" ', 4), ('W/"5"', 5), ("W/6", 6)],
)
def test_parse_accepts_positive_integer_and_etag_forms(raw: str, expected: int) -> None:
    assert _parse_if_match(raw) == expected


@pytest.mark.parametrize("raw", ["", "  ", "abc", "0", "-1", "*", 'W/"0"', '"2', '2"', "1, 2", "3.0"])
def test_parse_malformed_is_422_precondition_invalid(raw: str) -> None:
    with pytest.raises(ValidationError) as exc:
        _parse_if_match(raw)
    assert isinstance(exc.value, PreconditionInvalid)
    assert exc.value.code == "PRECONDITION_INVALID"
    assert exc.value.http_status == 422


def test_precondition_checks_body_version_only_when_header_present() -> None:
    assert _precondition(None, {"version": 1}) is None
    assert _precondition('"2"', {"version": 2}) == 2
    assert _precondition('"2"', {"name": "no version"}) == 2
    with pytest.raises(PreconditionInvalid) as mismatch:
        _precondition('"2"', {"version": 1})
    assert mismatch.value.code == "PRECONDITION_INVALID"
    assert mismatch.value.details == {"if_match": 2, "body_version": 1}
    with pytest.raises(PreconditionInvalid):
        _precondition("1", {"version": True})
    with pytest.raises(PreconditionInvalid):
        _precondition("1", {"version": "not-int"})


def test_stale_version_error_is_412_stale_version() -> None:
    error = StaleVersion("stale", details={"expected_version": 1, "current_version": 2})
    assert error.code == "STALE_VERSION"
    assert error.http_status == 412
    assert isinstance(error, ValidationError) is False


def test_require_version_accepts_absent_or_equal_and_rejects_stale() -> None:
    row = {"version": 3}
    _require_version(row, None, "resource")
    _require_version(row, 3, "resource")
    with pytest.raises(StaleVersion) as exc:
        _require_version(row, 2, "resource")
    assert exc.value.details == {"expected_version": 2, "current_version": 3}
