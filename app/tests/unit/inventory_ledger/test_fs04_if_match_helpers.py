"""FS-04 ``If-Match`` parser / route-declaration unit tests (no database)."""

from __future__ import annotations

import inspect

import pytest
from fastapi import FastAPI

from app.api.errors import install_error_handlers
from app.api.routers.inventory_ledger.router import (
    _parse_body_version,
    _parse_if_match,
    router,
)
from app.modules.inventory_ledger.errors import PreconditionInvalid, StaleVersion


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("1", 1),
        ("42", 42),
        ('"3"', 3),
        ('W/"7"', 7),
        ('w/"8"', 8),
        (" 9 ", 9),
    ],
)
def test_parse_if_match_accepts_positive_int_quoted_and_weak_etags(
    header: str | None, expected: int | None
) -> None:
    assert _parse_if_match(header) == expected


@pytest.mark.parametrize(
    "header",
    ["", "   ", "abc", "0", "-1", "*", "W/*", '"3', '3"', '" 3 "', "1.5", "W/", '"0"', '"-1"'],
)
def test_parse_if_match_rejects_malformed_zero_and_negative(header: str) -> None:
    with pytest.raises(PreconditionInvalid) as excinfo:
        _parse_if_match(header)
    assert excinfo.value.http_status == 422
    assert excinfo.value.code == "PRECONDITION_INVALID"


def test_parse_body_version_accepts_positive_int_and_numeric_forms() -> None:
    assert _parse_body_version(1) == 1
    assert _parse_body_version("2") == 2
    assert _parse_body_version('"3"') == 3
    assert _parse_body_version('W/"4"') == 4
    for bad in (True, False, 0, -1, "0", "-1", "abc", "", None, 1.5, []):
        with pytest.raises(PreconditionInvalid) as excinfo:
            _parse_body_version(bad)
        assert excinfo.value.http_status == 422
        assert excinfo.value.code == "PRECONDITION_INVALID"


def test_precondition_error_classes() -> None:
    invalid = PreconditionInvalid("bad")
    assert invalid.code == "PRECONDITION_INVALID" and invalid.http_status == 422
    assert invalid.to_problem()["code"] == "PRECONDITION_INVALID"
    stale = StaleVersion("stale", details={"expected_version": 1, "current_version": 2})
    assert stale.code == "STALE_VERSION" and stale.http_status == 412
    assert stale.to_problem()["code"] == "STALE_VERSION"


def test_every_fs04_patch_route_and_refresh_declare_optional_if_match() -> None:
    expected_patch_paths = {
        "/api/v1/inventory-reason-codes/{id}",
        "/api/v1/inventory-adjustments/{id}",
        "/api/v1/inventory-worksheets",
        "/api/v1/inventory-worksheets/{id}",
        "/api/v1/inventory-transfers",
        "/api/v1/inventory-transfers/{id}",
        "/api/v1/transfer-orders",
        "/api/v1/transfer-orders/{id}",
    }
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router)
    document = app.openapi()

    declared_patch: set[str] = set()
    for path, operations in document["paths"].items():
        if "patch" not in operations:
            continue
        declared_patch.add(path)
        headers = {
            parameter["name"]: parameter
            for parameter in operations["patch"].get("parameters", [])
            if parameter.get("in") == "header"
        }
        assert "If-Match" in headers, f"PATCH {path} is missing If-Match"
        assert headers["If-Match"].get("required") is False, f"PATCH {path} If-Match must be optional"
    assert declared_patch == expected_patch_paths

    patch_routes = [route for route in router.routes if "PATCH" in (getattr(route, "methods", None) or set())]
    assert len(patch_routes) == len(expected_patch_paths)
    for route in patch_routes:
        assert "if_match" in inspect.signature(route.endpoint).parameters, route.path

    refresh = document["paths"]["/api/v1/inventory-worksheets/{id}/refresh"]["post"]
    refresh_headers = {
        parameter["name"]: parameter
        for parameter in refresh.get("parameters", [])
        if parameter.get("in") == "header"
    }
    assert "If-Match" in refresh_headers
    assert refresh_headers["If-Match"].get("required") is False
