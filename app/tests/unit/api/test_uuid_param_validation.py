"""BUG-048: shared UUID path/query validation helper and router coverage invariants."""

from __future__ import annotations

import importlib
import re
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Annotated, Any
from uuid import UUID

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.routing import APIRoute
from pydantic_core import PydanticUndefined
from starlette.requests import Request

from app.api.deps import (
    Principal,
    _query_param_is_required,
    get_current_principal,
    get_db,
    parse_uuid_param,
    require_scope,
    validate_uuid_params,
)
from app.api.errors import install_error_handlers
from app.api.main import create_app
from app.api.routing import uuid_validated_route_class

AFFECTED_ROUTERS = (
    "item_master",
    "procurement",
    "costing",
    "pricing",
    "traceability",
    "wms",
    "extensions",
    "consigned",
    "replenishment",
)
NON_UUID_PATH_PARAMS = frozenset({"code", "external_customer_ref"})
_TEST_READ_DEP = Annotated[Principal, Depends(require_scope("items.read"))]


def _request(*, path_params: dict[str, str] | None = None, query: bytes = b"", route: Any = None) -> Request:
    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/api/v1/test",
        "raw_path": b"/api/v1/test",
        "query_string": query,
        "headers": [(b"authorization", b"Bearer test-token")],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
        "path_params": path_params or {},
    }
    if route is not None:
        scope["route"] = route
    return Request(scope, receive)


def _route_by_path(app: Any, method: str, path: str) -> APIRoute:
    for route in app.routes:
        if isinstance(route, APIRoute):
            candidates = [route]
        elif hasattr(route, "effective_route_contexts"):
            candidates = [
                context.original_route
                for context in route.effective_route_contexts()
                if isinstance(context.original_route, APIRoute)
            ]
        else:
            candidates = []
        for candidate in candidates:
            if candidate.path == path and method in (candidate.methods or set()):
                return candidate
    raise AssertionError(f"route not found: {method} {path}")


def _router(name: str) -> Any:
    module = importlib.import_module(f"app.api.routers.{name}.router")
    return module.router


def _route_handler(router: Any) -> Iterator[APIRoute]:
    for route in router.routes:
        if isinstance(route, APIRoute):
            yield route


# --------------------------------------------------------------------------- direct parser tests
@pytest.mark.parametrize(
    "raw",
    [
        "2bb213c9-a428-4829-908c-1428f071b4f4",
        "2BB213C9-A428-4829-908C-1428F071B4F4",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",  # hyphenless 32-hex form accepted by uuid.UUID
    ],
)
def test_parse_uuid_param_accepts_valid_uuid_forms(raw: str) -> None:
    parsed = parse_uuid_param(raw, field="item_id", location="path")
    assert isinstance(parsed, UUID)
    assert parsed == UUID(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "not-a-uuid",
        "123",
        "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz",
        "a" * 64,
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaaa",
        "",
        None,
        object(),
    ],
)
@pytest.mark.parametrize("location", ["path", "query"])
def test_parse_uuid_param_rejects_malformed_values_with_422_details(raw: Any, location: str) -> None:
    with pytest.raises(HTTPException) as excinfo:
        parse_uuid_param(raw, field="item_id", location=location)
    exc = excinfo.value
    assert exc.status_code == 422
    assert exc.detail["code"] == "VALIDATION_FAILED"
    assert "item_id" in exc.detail["message"]
    assert exc.detail["details"] == [{"field": "item_id", "location": location, "kind": "invalid_uuid"}]


# --------------------------------------------------------------------------- dependency tests
async def test_dependency_passes_valid_path_and_query_uuids() -> None:
    dep = validate_uuid_params(query_names=("category_id", "item_id"))
    await dep(
        _request(
            path_params={"item_id": "2bb213c9-a428-4829-908c-1428f071b4f4", "code": "not-a-uuid"},
            query=b"category_id=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&item_id=2bb213c9-a428-4829-908c-1428f071b4f4",
        )
    )


async def test_dependency_validates_id_path_params_only() -> None:
    dep = validate_uuid_params()
    await dep(_request(path_params={"code": "not-a-uuid", "external_customer_ref": "cust-1"}))
    with pytest.raises(HTTPException) as excinfo:
        await dep(_request(path_params={"strategy_id": "not-a-uuid"}))
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["details"] == [
        {"field": "strategy_id", "location": "path", "kind": "invalid_uuid"}
    ]
    with pytest.raises(HTTPException):
        await dep(_request(path_params={"id": "123"}))


async def test_dependency_validates_configured_query_params_and_skips_empty_and_unlisted() -> None:
    dep = validate_uuid_params(query_names=("category_id", "item_id"))
    # Unlisted query params (e.g. tax_id, cursor, external refs) and empty values are ignored.
    await dep(_request(query=b"tax_id=12-3456789&cursor=25&external_customer_ref=not-a-uuid&category_id="))
    await dep(_request(query=b"category_id="))
    with pytest.raises(HTTPException) as excinfo:
        await dep(_request(query=b"category_id=not-a-uuid"))
    assert excinfo.value.detail["message"] == "query parameter 'category_id' must be a UUID"
    assert excinfo.value.detail["details"] == [
        {"field": "category_id", "location": "query", "kind": "invalid_uuid"}
    ]


async def test_dependency_validates_all_repeated_query_values() -> None:
    dep = validate_uuid_params(query_names=("item_id",))
    valid = "2bb213c9-a428-4829-908c-1428f071b4f4"
    await dep(_request(query=f"item_id={valid}&item_id=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".encode()))
    with pytest.raises(HTTPException):
        await dep(_request(query=f"item_id={valid}&item_id=not-a-uuid".encode()))


def test_query_param_required_detection_from_route_metadata() -> None:
    route = SimpleNamespace(
        dependant=SimpleNamespace(
            query_params=[
                SimpleNamespace(
                    name="item_id", default=PydanticUndefined,
                    field_info=SimpleNamespace(default=PydanticUndefined),
                ),
                SimpleNamespace(
                    name="category_id", default=None,
                    field_info=SimpleNamespace(default=None),
                ),
            ]
        )
    )
    assert _query_param_is_required(route, "item_id") is True
    assert _query_param_is_required(route, "category_id") is False
    assert _query_param_is_required(route, "missing") is False
    assert _query_param_is_required(None, "item_id") is False


async def test_empty_required_query_uuid_raises_422_with_real_route_metadata() -> None:
    app = create_app()
    route = _route_by_path(app, "GET", "/api/v1/atp/projection")
    dep = validate_uuid_params(query_names=("item_id", "location_id"))
    with pytest.raises(HTTPException) as excinfo:
        await dep(_request(query=b"item_id=&location_id=", route=route))
    exc = excinfo.value
    assert exc.status_code == 422
    assert exc.detail["code"] == "VALIDATION_FAILED"
    assert exc.detail["details"] == [{"field": "item_id", "location": "query", "kind": "invalid_uuid"}]
    # A single empty required value is also rejected (warranty coverage / consignment eligibility).
    for path, name in [
        ("/api/v1/warranty/coverage", "item_id"),
        ("/api/v1/consignment/eligibility", "item_id"),
        ("/api/v1/consignment/eligibility", "location_id"),
        ("/api/v1/atp", "item_id"),
    ]:
        real_route = _route_by_path(app, "GET", path)
        with pytest.raises(HTTPException) as excinfo:
            await dep(_request(query=f"{name}=".encode(), route=real_route))
        assert excinfo.value.status_code == 422
        assert excinfo.value.detail["details"][0]["field"] == name


async def test_empty_optional_query_uuid_is_still_skipped_with_real_route_metadata() -> None:
    app = create_app()
    items_route = _route_by_path(app, "GET", "/api/v1/items")
    dep = validate_uuid_params(query_names=("category_id", "cursor"))
    # Optional list filters with empty values preserve the pre-existing ignored/200 semantics.
    await dep(_request(query=b"category_id=&cursor=", route=items_route))
    await dep(_request(query=b"category_id=&cursor=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", route=items_route))
    with pytest.raises(HTTPException):
        await dep(_request(query=b"category_id=&category_id=not-a-uuid", route=items_route))


# --------------------------------------------------------------------------- router coverage invariants
def test_uuid_path_param_invariant_for_all_affected_routers() -> None:
    """Every UUID-like path param in the 9 fixed routers is validated by the name rule; the only
    non-id path params are the documented string parameters ``code`` and ``external_customer_ref``.
    """
    for name in AFFECTED_ROUTERS:
        router = _router(name)
        seen: set[str] = set()
        for route in _route_handler(router):
            for param in re.findall(r"\{([^}]+)\}", route.path):
                seen.add(param)
                assert (
                    param == "id" or param.endswith("_id") or param in NON_UUID_PATH_PARAMS
                ), f"{name}: unexpected non-UUID path parameter {param!r} in {route.path}"
        if name != "pricing":
            assert seen, f"{name}: expected path parameters"
        # The dependency builder produces a callable for each router configuration.
        assert callable(validate_uuid_params(query_names=("item_id",)))


def test_affected_routers_validate_uuid_after_auth_via_endpoint_wrapper() -> None:
    """Every route on the 9 fixed routers (+ platform api-keys) is wrapped for post-auth UUID
    validation and no longer carries a router-level ``validate_uuid_params`` dependency."""
    modules = [*AFFECTED_ROUTERS, "app.api.routers.platform.api_keys"]
    for name in modules:
        if name in AFFECTED_ROUTERS:
            router = _router(name)
        else:
            router = importlib.import_module(name).router
        routes = list(_route_handler(router))
        assert routes, name
        for route in routes:
            assert getattr(route, "_uuid_validated", False) is True, (
                f"{name}: {route.path} missing UUID endpoint wrapper"
            )
            dependency_qualnames = {
                getattr(dep.call, "__qualname__", "") for dep in route.dependant.dependencies
            }
            assert not any("validate_uuid_params" in qual for qual in dependency_qualnames), (
                f"{name}: {route.path} still has a router-level UUID dependency"
            )


def test_configured_query_name_sets_only_include_actual_query_params_and_exclude_known_strings() -> None:
    expected = {
        "item_master": {"category_id", "cursor", "location_id", "parent_id", "uom_type_id"},
        "procurement": {"category_id", "cursor", "item_id", "purchase_order_id", "vendor_id"},
        "costing": {
            "cost_category_id", "cost_version_id", "fiscal_period_id", "group_id", "item_id",
            "line_id", "location_costing_group_id", "location_id", "lot_id", "serial_id",
            "work_order_id",
        },
        "wms": {
            "assigned_user_id", "bin_id", "inventory_status_id", "item_id", "item_process_family_id",
            "location_id", "warehouse_id", "wave_id",
        },
        "extensions": {"claim_id", "item_id", "serial_id"},
        "consigned": {"agreement_id", "item_id", "location_id", "vendor_bill_id", "vendor_id"},
        "replenishment": {"item_id", "location_id", "network_id", "plan_id"},
    }
    for name, names in expected.items():
        module = importlib.import_module(f"app.api.routers.{name}.router")
        assert set(module.UUID_QUERY_PARAMS) == names
        router = _router(name)
        query_params: set[str] = set()
        for route in _route_handler(router):
            for param in route.dependant.query_params:
                query_params.add(param.name)
        assert names <= query_params, f"{name}: configured query names not mounted: {names - query_params}"
    # Documented non-UUID query params remain excluded.
    procurement = importlib.import_module("app.api.routers.procurement.router")
    assert "tax_id" not in procurement.UUID_QUERY_PARAMS
    # Pricing/traceability UUID query filters are already declared as UUID and need no name set.
    pricing_module = importlib.import_module("app.api.routers.pricing.router")
    traceability_module = importlib.import_module("app.api.routers.traceability.router")
    assert not hasattr(pricing_module, "UUID_QUERY_PARAMS")
    assert not hasattr(traceability_module, "UUID_QUERY_PARAMS")


async def test_uuid_validation_runs_after_auth_and_scope_for_both_scope_patterns() -> None:
    """Ordering-safe wrapper: 401 unauth / 403 scope-denied before UUID validation for both
    ``dependencies=[Depends(require_scope(...))]`` and ``principal: ReadDep`` parameter patterns."""
    router = APIRouter(route_class=uuid_validated_route_class(query_names=("item_id",)))

    @router.get("/route-scope/{thing_id}", dependencies=[Depends(require_scope("items.read"))])
    async def route_scope_pattern(thing_id: str, item_id: str | None = None) -> dict[str, Any]:
        return {"thing_id": thing_id, "item_id": item_id}

    @router.get("/param-scope/{thing_id}")
    async def param_scope_pattern(
        thing_id: str, principal: _TEST_READ_DEP, item_id: str | None = None
    ) -> dict[str, Any]:
        return {"thing_id": thing_id, "item_id": item_id, "tenant_id": principal.tenant_id}

    @router.get("/with-request/{thing_id}")
    async def with_existing_request_param(
        request: Request, thing_id: str, principal: _TEST_READ_DEP
    ) -> dict[str, Any]:
        return {"thing_id": thing_id, "path": request.url.path}

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router)

    async def _fake_db() -> Any:
        yield None

    app.dependency_overrides[get_db] = _fake_db
    valid_id = "00000000-0000-4000-8000-000000000001"
    headers = {"Authorization": "Bearer test-token"}

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unauthenticated (real get_current_principal → get_request_auth): malformed UUID must not
        # pre-empt 401 TOKEN_INVALID.
        for path in [
            "/route-scope/not-a-uuid",
            "/param-scope/not-a-uuid",
            f"/route-scope/{valid_id}?item_id=not-a-uuid",
            f"/param-scope/{valid_id}?item_id=not-a-uuid",
            f"/route-scope/{valid_id}",
        ]:
            response = await client.get(path, headers=headers)
            assert response.status_code == 401, (path, response.text)
            assert response.json()["code"] == "TOKEN_INVALID", (path, response.text)

        # Authenticated principal WITHOUT the route capability scope: 403 FORBIDDEN_SCOPE wins over
        # malformed-UUID validation for both scope patterns.
        forbidden = Principal(
            identity_id="u-1", app_user_id="u-1", tenant_id="t-1", token_version=0, scopes=frozenset()
        )
        app.dependency_overrides[get_current_principal] = lambda: forbidden
        for path in [
            "/route-scope/not-a-uuid",
            "/param-scope/not-a-uuid",
            f"/route-scope/{valid_id}?item_id=not-a-uuid",
            f"/param-scope/{valid_id}?item_id=not-a-uuid",
            f"/route-scope/{valid_id}",
            f"/param-scope/{valid_id}",
        ]:
            response = await client.get(path, headers=headers)
            assert response.status_code == 403, (path, response.text)
            assert response.json()["code"] == "FORBIDDEN_SCOPE", (path, response.text)

        # Authenticated + authorised: malformed path/query UUIDs now fail 422 VALIDATION_FAILED;
        # valid values reach the handler.
        allowed = Principal(
            identity_id="u-1", app_user_id="u-1", tenant_id="t-1", token_version=0,
            scopes=frozenset({"items.read"}),
        )
        app.dependency_overrides[get_current_principal] = lambda: allowed
        for path, field in [
            ("/route-scope/not-a-uuid", "thing_id"),
            ("/param-scope/not-a-uuid", "thing_id"),
            (f"/route-scope/{valid_id}?item_id=not-a-uuid", "item_id"),
            (f"/param-scope/{valid_id}?item_id=not-a-uuid", "item_id"),
            ("/with-request/not-a-uuid", "thing_id"),
        ]:
            response = await client.get(path, headers=headers)
            assert response.status_code == 422, (path, response.text)
            body = response.json()
            assert body["code"] == "VALIDATION_FAILED", (path, body)
            assert body["details"][0]["field"] == field, (path, body)

        for path in [
            f"/route-scope/{valid_id}",
            f"/param-scope/{valid_id}",
            f"/with-request/{valid_id}",
            f"/route-scope/{valid_id}?item_id={valid_id}",
            f"/param-scope/{valid_id}?item_id={valid_id}",
        ]:
            response = await client.get(path, headers=headers)
            assert response.status_code == 200, (path, response.text)
