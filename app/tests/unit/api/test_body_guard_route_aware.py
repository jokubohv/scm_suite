# ruff: noqa: B008 - synthetic FastAPI Body(...)/default-instance routes mirror production conventions.
"""BUG-047: ``reject_empty_create_body`` is route/schema-aware and OpenAPI-aligned.

Empirical FastAPI 0.138 / Pydantic 2 behaviour used by the guard:
* matched route in ``request.scope["route"]`` exposes ``APIRoute.body_field``;
* body-less route -> ``body_field is None``;
* optional/default-instance body -> ``body_field.default`` is defined (``None`` / model instance);
* required body -> ``body_field.default is PydanticUndefined``.

When route metadata is unavailable the legacy path-tail allow-list remains the fallback.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.routing import APIRoute
from pydantic import BaseModel
from pydantic_core import PydanticUndefined
from starlette.requests import Request

from app.api.deps import (
    _ACTION_BODY_OPTIONAL_TAILS,
    _body_field_allows_empty_object,
    reject_empty_create_body,
)
from app.api.errors import install_error_handlers
from app.api.main import create_app


@pytest.fixture(scope="module")
def app() -> Any:
    return create_app()


def _request(
    path: str,
    *,
    method: str = "POST",
    body: bytes = b"{}",
    route: Any = None,
    content_type: bytes | None = b"application/json",
) -> Request:
    headers = [(b"authorization", b"Bearer test-token")]
    if content_type is not None:
        headers.append((b"content-type", content_type))

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": body, "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
    }
    if route is not None:
        scope["route"] = route
    return Request(scope, receive)


def _iter_api_routes(app: Any) -> Iterator[APIRoute]:
    for route in app.routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "effective_route_contexts"):
            for context in route.effective_route_contexts():
                original = getattr(context, "original_route", None)
                if isinstance(original, APIRoute):
                    yield original


def _route_map(app: Any) -> dict[tuple[str, str], APIRoute]:
    mapping: dict[tuple[str, str], APIRoute] = {}
    for route in _iter_api_routes(app):
        for method in route.methods or set():
            mapping[(method.upper(), route.path)] = route
    return mapping


def _operations(spec: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for path, item in spec.get("paths", {}).items():
        for method, operation in item.items():
            if method.upper() in {"POST", "PUT", "PATCH"}:
                yield method.upper(), path, operation


def _tail(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


class _RequiredFieldModel(BaseModel):
    qty: int


class _AllOptionalModel(BaseModel):
    reason: str | None = None
    is_enabled: bool | None = None


def _build_synthetic_app() -> FastAPI:
    """Synthetic app for body shapes not present in today's route table."""
    app = FastAPI(dependencies=[Depends(reject_empty_create_body)])
    install_error_handlers(app)

    @app.post("/api/v1/syn/optional-required-model/calculate")
    async def optional_required_model(body: _RequiredFieldModel | None = None) -> dict[str, Any]:
        return {"body": body.model_dump() if body else None}

    @app.post("/api/v1/syn/optional-all-optional/run")
    async def optional_all_optional(body: _AllOptionalModel | None = None) -> dict[str, Any]:
        return {"body": body.model_dump() if body else None}

    @app.post("/api/v1/syn/default-instance/terminate")
    async def default_instance(body: _AllOptionalModel = _AllOptionalModel()) -> dict[str, Any]:
        return {"body": body.model_dump()}

    @app.post("/api/v1/syn/bodyless/firm")
    async def bodyless() -> dict[str, Any]:
        return {"ok": True}

    @app.post("/api/v1/syn/required-zero-fields/action")
    async def required_zero_fields(body: _AllOptionalModel) -> dict[str, Any]:
        return {"body": body.model_dump()}

    @app.post("/api/v1/syn/required-freeform/create")
    async def required_freeform(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return {"body": body}

    @app.post("/api/v1/syn/optional-freeform/reopen")
    async def optional_freeform(body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return {"body": body}

    @app.put("/api/v1/syn/warehouses/{id}/system-rules/{code}")
    async def rule_code(
        id: str, code: str, body: _AllOptionalModel | None = Body(default=None)
    ) -> dict[str, Any]:
        return {"id": id, "code": code, "body": body.model_dump() if body else None}

    return app


# --------------------------------------------------------------------------- direct decisions
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/locations"),
        ("POST", "/api/v1/inventory-adjustments"),
        ("POST", "/api/v1/cost-categories"),
        ("POST", "/api/v1/inventory-counts"),
        ("POST", "/api/v1/quality/inspection-triggers/{trigger_id}/reset-counter"),
    ],
)
async def test_required_body_routes_reject_empty_object(app: Any, method: str, path: str) -> None:
    route = _route_map(app)[(method, path)]
    with pytest.raises(HTTPException) as excinfo:
        await reject_empty_create_body(_request(path, method=method, route=route))
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail == "request body must contain the required fields"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/admin/jobs/{name}/run"),  # JobRunIn | None = Body() default None
        ("POST", "/api/v1/demand-plans/{plan_id}/calculate"),  # PlanningActionIn | None = None
        ("POST", "/api/v1/supply-plans/{plan_id}/run"),
        ("POST", "/api/v1/supply-plans/{plan_id}/suggestions/{suggestion_id}/dismiss"),
        ("POST", "/api/v1/planning-action-messages/{message_id}/acknowledge"),
        ("POST", "/api/v1/planning-action-messages/{message_id}/resolve"),
        ("POST", "/api/v1/planning-action-messages/{message_id}/ignore"),
        ("POST", "/api/v1/costs/reconcile"),
        ("POST", "/api/v1/work-orders/{work_order_id}/reopen"),
        ("POST", "/api/v1/putaway-tasks/{id}/exception"),
        ("POST", "/api/v1/warehouses/{id}/cycle-count-requests"),
        ("POST", "/api/v1/receiving-orders/{id}/reverse-receipt"),
        ("POST", "/api/v1/wave-release-schedules/{id}/run-now"),
        ("POST", "/api/v1/ship-manifests/{id}/send"),
        ("POST", "/api/v1/upc-registry/assign-batch"),  # default model instance
        ("POST", "/api/v1/consignment-agreements/{agreement_id}/terminate"),  # default model instance
        ("POST", "/api/v1/warranty/claims/{claim_id}/validate"),
        ("POST", "/api/v1/upc-registry/{registry_id}/retire"),
        ("PUT", "/api/v1/warehouses/{id}/system-rules/{code}"),  # tail is the rule code
    ],
)
async def test_optional_body_routes_pass_empty_object(app: Any, method: str, path: str) -> None:
    route = _route_map(app)[(method, path)]
    await reject_empty_create_body(_request(path, method=method, route=route))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/work-orders/{work_order_id}/firm"),
        ("POST", "/api/v1/ecos/{eco_id}/implement"),
        ("POST", "/api/v1/rfqs/{rfq_id}/open"),
        ("POST", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/retire"),
        ("POST", "/api/v1/imports/{id}/retry"),
        ("POST", "/api/v1/imports/{id}/validate"),
        ("POST", "/api/v1/inventory-statuses/{id}/set-default"),
        ("POST", "/api/v1/consignment/guards/validate"),
        ("POST", "/api/v1/consignment/disable"),
    ],
)
async def test_body_less_routes_pass_empty_object(app: Any, method: str, path: str) -> None:
    route = _route_map(app)[(method, path)]
    await reject_empty_create_body(_request(path, method=method, route=route))


# --------------------------------------------------------------------------- fallback and shapes
@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/shipments/ship-1/ready", "POST"),
        ("/api/v1/wms/device-sessions/session-1/heartbeat", "PATCH"),
        ("/api/v1/wms/device-sessions/session-1/end", "POST"),
        ("/api/v1/special-order-links/link-1/fulfil", "POST"),
    ],
)
async def test_fallback_without_route_metadata_keeps_allowlisted_tails_passing(path: str, method: str) -> None:
    await reject_empty_create_body(_request(path, method=method))


@pytest.mark.parametrize(
    ("path", "method"),
    [
        # Missing optional/body-less tails still reject when route metadata is unavailable (safe fallback).
        ("/api/v1/admin/jobs/job-1/run", "POST"),
        ("/api/v1/demand-plans/plan-1/calculate", "POST"),
        ("/api/v1/work-orders/wo-1/firm", "POST"),
        ("/api/v1/imports/import-1/validate", "POST"),
        # Required-body creates/actions stay rejected.
        ("/api/v1/locations", "POST"),
        ("/api/v1/inventory-adjustments", "POST"),
        ("/api/v1/quality/inspection-triggers/trigger-1/reset-counter", "POST"),
    ],
)
async def test_fallback_without_route_metadata_still_rejects_unlisted_tails(path: str, method: str) -> None:
    with pytest.raises(HTTPException) as excinfo:
        await reject_empty_create_body(_request(path, method=method))
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail == "request body must contain the required fields"


async def test_route_metadata_without_body_field_attribute_falls_back_to_tail_allowlist() -> None:
    class _UnknownRoute:
        pass

    with pytest.raises(HTTPException) as excinfo:
        await reject_empty_create_body(_request("/api/v1/unknown/create", route=_UnknownRoute()))
    assert excinfo.value.status_code == 422
    await reject_empty_create_body(_request("/api/v1/shipments/x/ready", route=_UnknownRoute()))


async def test_non_empty_and_non_json_bodies_pass_even_for_required_routes(app: Any) -> None:
    route = _route_map(app)[("POST", "/api/v1/locations")]
    await reject_empty_create_body(
        _request("/api/v1/locations", route=route, body=json.dumps({"code": "WH1"}).encode())
    )
    await reject_empty_create_body(_request("/api/v1/locations", route=route, body=b""))
    await reject_empty_create_body(_request("/api/v1/locations", route=route, content_type=b"text/plain"))


def test_body_field_shape_decisions() -> None:
    class _Field:
        def __init__(self, *, default: Any = PydanticUndefined, field_default: Any = PydanticUndefined,
                     required: Any = None, with_default: bool = True,
                     with_field_info: bool = True) -> None:
            self.required = required
            if with_default:
                self.default = default
            if with_field_info:
                self.field_info = type("_Info", (), {"default": field_default})()

    assert _body_field_allows_empty_object(None) is True
    assert _body_field_allows_empty_object(_Field(default=PydanticUndefined)) is False
    assert _body_field_allows_empty_object(_Field(default=None)) is True
    assert _body_field_allows_empty_object(_Field(default=object())) is True  # default model instance
    assert _body_field_allows_empty_object(_Field(required=True)) is False
    assert _body_field_allows_empty_object(_Field(required=False)) is True
    # Fallback to field_info.default when the ModelField exposes no default attribute.
    assert _body_field_allows_empty_object(_Field(with_default=False, field_default=None)) is True
    assert _body_field_allows_empty_object(_Field(with_default=False, field_default=PydanticUndefined)) is False
    # Unknown shape -> fail-safe (keep rejecting {}).
    assert _body_field_allows_empty_object(_Field(with_default=False, with_field_info=False)) is False
    assert _body_field_allows_empty_object(object()) is False


# --------------------------------------------------------------------------- OpenAPI-driven sweep
async def test_openapi_driven_guard_decisions_match_request_body_optionality(app: Any) -> None:
    """Every mounted optional/absent requestBody operation passes the guard on ``{}``; every
    required-body operation outside the legacy action-tail allow-list still raises 422.

    Runs entirely against route metadata and synthetic requests — no handlers or side effects.
    """
    spec = app.openapi()
    routes = _route_map(app)
    optional_checked = 0
    required_rejected = 0
    required_allowlisted = 0

    for method, path, operation in _operations(spec):
        route = routes.get((method, path))
        assert route is not None, f"mounted route missing for {method} {path}"
        request_body = operation.get("requestBody")
        optional = request_body is None or request_body.get("required") is not True
        request = _request(path, method=method, route=route)
        if optional:
            await reject_empty_create_body(request)
            optional_checked += 1
        elif _tail(path) in _ACTION_BODY_OPTIONAL_TAILS:
            # Legacy allow-list exemption for action tails is retained (OpenAPI body required is then
            # validated by FastAPI; not changed by this fix).
            await reject_empty_create_body(request)
            required_allowlisted += 1
        else:
            with pytest.raises(HTTPException) as excinfo:
                await reject_empty_create_body(request)
            assert excinfo.value.status_code == 422
            assert excinfo.value.detail == "request body must contain the required fields"
            required_rejected += 1

    assert optional_checked > 200, optional_checked
    assert required_rejected > 300, required_rejected
    assert required_allowlisted > 0, required_allowlisted
    assert optional_checked + required_rejected + required_allowlisted == sum(1 for _ in _operations(spec))
    # The BUG-047 regression endpoints are exercised by this sweep.
    for method, path in [
        ("POST", "/api/v1/admin/jobs/{name}/run"),
        ("POST", "/api/v1/demand-plans/{plan_id}/calculate"),
        ("POST", "/api/v1/supply-plans/{plan_id}/run"),
        ("POST", "/api/v1/work-orders/{work_order_id}/firm"),
        ("POST", "/api/v1/imports/{id}/validate"),
        ("POST", "/api/v1/inventory-statuses/{id}/set-default"),
        ("PUT", "/api/v1/warehouses/{id}/system-rules/{code}"),
        ("POST", "/api/v1/quality/inspection-triggers/{trigger_id}/reset-counter"),
        ("POST", "/api/v1/locations"),
    ]:
        assert (method, path) in routes, (method, path)


async def test_synthetic_optional_required_default_instance_and_bodyless_shapes() -> None:
    """Full synthetic app: optional model with required field -> schema 422 (not guard 422), default
    instances/body-less/optional-freeform pass, required zero-field/free-form models still guard 422."""
    app = _build_synthetic_app()
    headers = {"Authorization": "Bearer test-token", "Idempotency-Key": "synthetic-key"}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        cases = [
            ("POST", "/api/v1/syn/optional-required-model/calculate", {}, 422, "VALIDATION_ERROR"),
            ("POST", "/api/v1/syn/optional-required-model/calculate", None, 200, None),
            ("POST", "/api/v1/syn/optional-all-optional/run", {}, 200, None),
            ("POST", "/api/v1/syn/default-instance/terminate", {}, 200, None),
            ("POST", "/api/v1/syn/bodyless/firm", {}, 200, None),
            ("POST", "/api/v1/syn/required-zero-fields/action", {}, 422, "HTTP_ERROR"),
            ("POST", "/api/v1/syn/required-freeform/create", {}, 422, "HTTP_ERROR"),
            ("POST", "/api/v1/syn/optional-freeform/reopen", {}, 200, None),
            ("PUT", "/api/v1/syn/warehouses/abc/system-rules/STAGING", {}, 200, None),
        ]
        for method, path, body, expected_status, expected_code in cases:
            kwargs: dict[str, Any] = {} if body is None else {"json": body}
            response = await client.request(method, path, headers=headers, **kwargs)
            assert response.status_code == expected_status, (method, path, body, response.text)
            if expected_code is not None:
                assert response.json().get("code") == expected_code, (method, path, body, response.text)
            if expected_code != "HTTP_ERROR":
                assert not (
                    response.status_code == 422 and response.json().get("code") == "HTTP_ERROR"
                ), (method, path, body, response.text)
