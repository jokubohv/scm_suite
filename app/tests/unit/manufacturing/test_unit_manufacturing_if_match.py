"""FS-09 If-Match route metadata + pure precondition parsing helpers (no database required)."""

from __future__ import annotations

import inspect

import pytest

from app.api.routers.manufacturing import router
from app.api.routers.manufacturing.router import _expected_version, _parse_if_match, _versioned
from app.modules.manufacturing.errors import (
    ManufacturingError,
    PreconditionInvalid,
    StaleVersion,
    ValidationFailed,
)

#: Every FS-09 PATCH route (canonical + deprecated aliases) that enforces If-Match.
EXPECTED_PATCH_PATHS = {
    "/api/v1/assemblies/{assembly_id}",
    "/api/v1/assemblies/{id}",
    "/api/v1/boms/{id}",
    "/api/v1/bom-revisions/{revision_id}",
    "/api/v1/bom-revisions/{id}",
    "/api/v1/bom-components/{component_id}",
    "/api/v1/bom-components/{id}",
    "/api/v1/routings/{routing_id}",
    "/api/v1/routings/{id}",
    "/api/v1/routing-steps/{step_id}",
    "/api/v1/routing-steps/{id}",
    "/api/v1/routing-step-charges/{id}",
    "/api/v1/work-centers/{work_center_id}",
    "/api/v1/work-centers/{id}",
    "/api/v1/work-orders/{work_order_id}",
    "/api/v1/work-orders/{id}",
    "/api/v1/work-order-components/{id}",
    "/api/v1/work-order-operations/{id}",
    "/api/v1/manufacturing-preferences",
    "/api/v1/manufacturing/compat/attributes/{attribute_id}",
    "/api/v1/manufacturing/compat/attributes/{id}",
    "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}",
    "/api/v1/manufacturing/compat/rule-sets/{id}",
    "/api/v1/manufacturing/compat/rules/{rule_id}",
    "/api/v1/manufacturing/compat/rules/{id}",
    "/api/v1/manufacturing/compat/slots/{slot_id}",
    "/api/v1/manufacturing/compat/slots/{id}",
    "/api/v1/manufacturing/condition-codes/{condition_id}",
    "/api/v1/manufacturing/condition-codes/{id}",
}


def test_every_fs09_patch_route_declares_if_match_header() -> None:
    patch_routes = [route for route in router.routes if "PATCH" in (getattr(route, "methods", set()) or set())]
    assert len(patch_routes) == 29
    assert {route.path for route in patch_routes} == EXPECTED_PATCH_PATHS
    for route in patch_routes:
        parameter = inspect.signature(route.endpoint).parameters.get("if_match")
        assert parameter is not None, route.path
        metadata = getattr(parameter.annotation, "__metadata__", ())
        assert any(getattr(meta, "alias", None) == "If-Match" for meta in metadata), route.path


def test_parse_if_match_accepts_bare_quoted_and_weak_etags() -> None:
    assert _parse_if_match(None) is None
    assert _parse_if_match("1") == 1
    assert _parse_if_match("42") == 42
    assert _parse_if_match('"7"') == 7
    assert _parse_if_match('W/"9"') == 9
    assert _parse_if_match(' W/"11" ') == 11


@pytest.mark.parametrize("value", ["", " ", "0", "-1", '"0"', "1.5", "abc", "*", '"3', '3"', "W/", 'W/"x"'])
def test_parse_if_match_rejects_malformed_preconditions(value: str) -> None:
    with pytest.raises(PreconditionInvalid) as excinfo:
        _parse_if_match(value)
    assert excinfo.value.http_status == 422
    assert excinfo.value.code == "PRECONDITION_INVALID"
    assert isinstance(excinfo.value, ValidationFailed)


def test_expected_version_checks_body_version_mismatch() -> None:
    assert _expected_version(None, {"version": 99}) is None
    assert _expected_version('"3"', {"name": "x"}) == 3
    assert _expected_version('"3"', {"version": 3}) == 3
    with pytest.raises(PreconditionInvalid) as excinfo:
        _expected_version('"3"', {"version": 2})
    assert excinfo.value.http_status == 422
    assert excinfo.value.code == "PRECONDITION_INVALID"


def test_versioned_envelope_exposes_top_level_integer_version() -> None:
    payload = {"id": "x", "version": 4}
    assert _versioned("assembly", payload) == {"assembly": payload, "version": 4}


def test_stale_version_is_412_manufacturing_error() -> None:
    error = StaleVersion("stale", details={"expected_version": 1, "current_version": 2})
    assert isinstance(error, ManufacturingError)
    assert error.http_status == 412
    assert error.code == "STALE_VERSION"
    assert error.to_problem()["status"] == 412
    assert error.to_problem()["code"] == "STALE_VERSION"
