"""If-Match / body-version precondition helpers for FS-08 procurement PATCH routes (no DB)."""

from __future__ import annotations

import pytest

from app.modules.procurement.errors import PreconditionInvalid, ProcurementError, StaleVersion, ValidationFailed
from app.modules.procurement.preconditions import (
    normalize_body_version,
    parse_if_match_header,
    resolve_expected_version,
)


def test_error_family_codes_and_statuses() -> None:
    assert issubclass(PreconditionInvalid, ValidationFailed)
    assert issubclass(PreconditionInvalid, ProcurementError)
    assert PreconditionInvalid.code == "PRECONDITION_INVALID"
    assert PreconditionInvalid.http_status == 422
    assert StaleVersion.code == "STALE_VERSION"
    assert StaleVersion.http_status == 412
    assert issubclass(StaleVersion, ProcurementError)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("3", 3),
        ('"3"', 3),
        ('W/"3"', 3),
        ('w/"3"', 3),
        (' "4" ', 4),
        (" 12 ", 12),
    ],
)
def test_parse_if_match_header_accepts_positive_integer_and_etag_forms(raw: str | None, expected: int | None) -> None:
    assert parse_if_match_header(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "not-a-version", "0", "-1", "*", "1.5", "1 2", 'W/"0"', '"abc"', '"3', '3"', "٣"],
)
def test_parse_if_match_header_rejects_malformed_values(raw: str) -> None:
    with pytest.raises(PreconditionInvalid) as exc:
        parse_if_match_header(raw)
    assert exc.value.code == "PRECONDITION_INVALID"
    assert exc.value.http_status == 422
    assert exc.value.details == {"field": "If-Match"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), (3, 3), ("3", 3), (" 3 ", 3), (1, 1)],
)
def test_normalize_body_version_accepts_positive_integer(raw: object, expected: int | None) -> None:
    assert normalize_body_version(raw) == expected


@pytest.mark.parametrize("raw", [0, -1, True, False, 1.5, "abc", "", "0", {"version": 1}, [1]])
def test_normalize_body_version_rejects_malformed_values(raw: object) -> None:
    with pytest.raises(PreconditionInvalid) as exc:
        normalize_body_version(raw)
    assert exc.value.code == "PRECONDITION_INVALID"
    assert exc.value.details == {"field": "version"}


def test_resolve_expected_version_semantics() -> None:
    assert resolve_expected_version(None, None) is None
    assert resolve_expected_version("3", None) == 3
    assert resolve_expected_version('"3"', None) == 3
    assert resolve_expected_version('W/"3"', None) == 3
    assert resolve_expected_version(None, 3) == 3
    assert resolve_expected_version(None, "3") == 3
    assert resolve_expected_version("3", 3) == 3


def test_resolve_expected_version_rejects_header_body_mismatch() -> None:
    with pytest.raises(PreconditionInvalid) as exc:
        resolve_expected_version('"4"', 3)
    assert exc.value.code == "PRECONDITION_INVALID"
    assert exc.value.details == {"field": "If-Match", "if_match": 4, "body_version": 3}


def test_resolve_expected_version_malformed_header_wins_over_valid_body() -> None:
    with pytest.raises(PreconditionInvalid) as exc:
        resolve_expected_version("nope", 3)
    assert exc.value.details == {"field": "If-Match"}
