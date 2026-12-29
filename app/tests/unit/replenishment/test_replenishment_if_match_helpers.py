"""FS-10 If-Match parser and route-declaration unit tests (no database required)."""

from __future__ import annotations

import inspect

import pytest
from fastapi import FastAPI, HTTPException

from app.api.errors import install_error_handlers
from app.api.routers.replenishment.router import _expected_version, _parse_if_match, router


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("1", 1),
        ('"3"', 3),
        ('W/"7"', 7),
        ("w/8", 8),
    ],
)
def test_parse_if_match_accepts_positive_int_and_etags(header: str | None, expected: int | None) -> None:
    assert _parse_if_match(header) == expected


@pytest.mark.parametrize("header", ["", "abc", "0", "-1", "*", '"3', '3"', '" 3 "', "1.5"])
def test_parse_if_match_rejects_malformed_values(header: str) -> None:
    with pytest.raises(HTTPException) as excinfo:
        _parse_if_match(header)
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "PRECONDITION_INVALID"


def test_expected_version_resolves_header_and_body() -> None:
    assert _expected_version(None, None) is None
    assert _expected_version('"2"', None) == 2
    assert _expected_version(None, 2) == 2
    assert _expected_version('"2"', 2) == 2
    with pytest.raises(HTTPException) as excinfo:
        _expected_version('"2"', 3)
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "PRECONDITION_INVALID"
    with pytest.raises(HTTPException):
        _expected_version(None, 0)


def test_every_fs10_patch_spelling_declares_optional_if_match() -> None:
    expected_paths = {
        "/api/v1/allocation-strategies/{id}",
        "/api/v1/allocation-strategies/{strategy_id}",
        "/api/v1/demand-plans/{id}",
        "/api/v1/demand-plans/{id}/lines/{line_id}",
        "/api/v1/demand-plans/{plan_id}",
        "/api/v1/demand-plans/{plan_id}/lines/{line_id}",
        "/api/v1/drp/networks/{id}",
        "/api/v1/drp/networks/{network_id}",
        "/api/v1/planning-rules/{id}",
        "/api/v1/planning-rules/{rule_id}",
        "/api/v1/planning/preferences",
        "/api/v1/time-fences/{fence_id}",
        "/api/v1/time-fences/{id}",
    }
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router)
    document = app.openapi()
    declared: set[str] = set()
    for path, operations in document["paths"].items():
        if "patch" not in operations:
            continue
        declared.add(path)
        headers = {
            parameter["name"]: parameter
            for parameter in operations["patch"].get("parameters", [])
            if parameter.get("in") == "header"
        }
        assert "If-Match" in headers, f"PATCH {path} is missing If-Match"
        assert headers["If-Match"].get("required") is False, f"PATCH {path} If-Match must be optional"
    assert declared == expected_paths

    patch_routes = [route for route in router.routes if "PATCH" in (getattr(route, "methods", None) or set())]
    assert len(patch_routes) == len(expected_paths)
    for route in patch_routes:
        assert "if_match" in inspect.signature(route.endpoint).parameters, route.path
