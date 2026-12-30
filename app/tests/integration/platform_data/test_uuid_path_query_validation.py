"""BUG-048 regression: malformed UUID path/query params never return 500.

Live full-app regression using the real ``create_app()`` with DB/principal overrides and rollback
isolation. Covers:
* an OpenAPI-driven sweep of every mounted GET detail route with UUID-like path params (the V2
  93/186 scope + alias twins) — malformed values return 4xx, never 500;
* nested second path params and malformed PATCH path ids;
* every configured UUID query filter on the 9 fixed routers + the 19 V2 query probes;
* controls: valid existing 200, valid unknown UUID 404, hyphenless 32-hex UUID 404, malformed body
  UUID 422 VALIDATION_ERROR, no audit/state changes on rejected requests.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy import text

from app.api.deps import Principal, get_current_principal, get_db
from app.api.main import create_app
from app.modules.procurement import tables as proc_tables
from app.tests.integration.inventory_ledger.conftest import seed_world

pytestmark = pytest.mark.integration

FEATURE_FLAGS = (
    "traceability.registry.enabled",
    "wms.execution.enabled",
    "procurement.p2p.enabled",
    "extensions.registry.enabled",
    "consigned.inventory.enabled",
    "replenishment.planning.enabled",
    "costing.engine.enabled",
    "pricing.engine.enabled",
    "quality.management.enabled",
    "manufacturing.enabled",
    "manufacturing.wip.enabled",
    "inventory.counts.enabled",
    "inventory.numbered.enabled",
    "reporting.readmodels.enabled",
)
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
MALFORMED_FORMS = ("not-a-uuid", "123", "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz", "a" * 64)


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-token", "X-Test-Tenant-Id": "test"}


def _idem() -> dict[str, str]:
    return {"Idempotency-Key": uuid4().hex, **_headers()}


def _principal(tenant: Any, scopes: frozenset[str]) -> Principal:
    return Principal(
        identity_id=str(uuid4()),
        app_user_id=str(uuid4()),
        tenant_id=str(tenant),
        token_version=0,
        scopes=scopes,
    )


def _app_for(db_session: Any, principal: Principal) -> FastAPI:
    app = create_app()

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    return app


def _is_uuidish(name: str, schema: dict[str, Any]) -> bool:
    return name.lower() == "id" or name.lower().endswith("_id") or schema.get("format") == "uuid"


def _router_routes(name: str) -> Iterator[APIRoute]:
    module = importlib.import_module(f"app.api.routers.{name}.router")
    for route in module.router.routes:
        if isinstance(route, APIRoute):
            yield route


def _concrete_path(template: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name == "id" or name.endswith("_id"):
            return str(uuid4())
        return "x"

    return re.sub(r"\{([^}]+)\}", _replace, template)


def _openapi_detail_urls(app: FastAPI) -> list[str]:
    """OpenAPI-derived concrete GET URLs with UUID-like path params (V2 methodology)."""
    spec = app.openapi()
    urls: set[str] = set()
    for path, item in spec.get("paths", {}).items():
        if "{" not in path or not isinstance(item, dict):
            continue
        path_level = {
            p["name"]: p.get("schema", {})
            for p in item.get("parameters", [])
            if isinstance(p, dict) and p.get("in") == "path"
        }
        for method, operation in item.items():
            if method.lower() != "get" or not isinstance(operation, dict):
                continue
            params = dict(path_level)
            for p in operation.get("parameters", []):
                if isinstance(p, dict) and p.get("in") == "path":
                    params[p["name"]] = p.get("schema", {})
            uuidish = [name for name, schema in params.items() if _is_uuidish(name, schema)]
            if not uuidish:
                continue
            concrete = path
            for name in uuidish:
                concrete = concrete.replace("{" + name + "}", "not-a-uuid")
            urls.add(concrete)
    return sorted(urls)


@pytest.fixture()
async def world(db_session: Any, admin_scopes: frozenset[str]) -> dict[str, Any]:
    seeded = await seed_world(db_session, code_prefix="UUID")
    vendor_id = uuid4()
    await db_session.execute(
        proc_tables.vendor.insert().values(
            id=vendor_id,
            tenant_id=seeded["tenant_id"],
            vendor_number=f"UUID-V-{uuid4().hex[:6]}",
            name=f"UUID Vendor {uuid4().hex[:6]}",
        )
    )
    for flag_key in FEATURE_FLAGS:
        await db_session.execute(
            text(
                "INSERT INTO platform.feature_flag "
                "(id, tenant_id, flag_key, is_enabled, source, created_at, updated_at, version) "
                "VALUES (gen_random_uuid(), :t, :key, true, 'TEST', now(), now(), 1) "
                "ON CONFLICT (tenant_id, flag_key) DO UPDATE SET is_enabled = true"
            ),
            {"t": seeded["tenant_id"], "key": flag_key},
        )
    await db_session.flush()
    seeded["vendor_id"] = vendor_id
    seeded["session"] = db_session
    app = _app_for(db_session, _principal(seeded["tenant_id"], admin_scopes))
    seeded["app"] = app
    return seeded


# --------------------------------------------------------------------------- route sweep
async def test_openapi_uuid_like_get_detail_routes_never_500_on_malformed_path(
    world: dict[str, Any],
) -> None:
    app = world["app"]
    urls = _openapi_detail_urls(app)
    assert len(urls) >= 180, len(urls)  # V2 scope was 186 concrete GET URLs
    failures: list[tuple[str, int, str]] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for url in urls:
            response = await client.get(url, headers=_headers())
            if response.status_code == 500 or not (400 <= response.status_code < 500):
                failures.append((url, response.status_code, response.text[:200]))
    assert failures == [], failures[:20]


async def test_nested_second_path_params_and_patch_malformed_ids_are_422(
    world: dict[str, Any],
) -> None:
    app = world["app"]
    item_id = world["item_id"]
    vendor_id = world["vendor_id"]
    location_id = world["location_id"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        nested = [
            (f"/api/v1/items/{item_id}/locations/not-a-uuid", "location_id"),
            (f"/api/v1/items/{item_id}/locations/not-a-uuid/planning-values", "location_id"),
            (f"/api/v1/items/{item_id}/barcodes/not-a-uuid", "barcode_id"),
            (f"/api/v1/items/{item_id}/kit-members/not-a-uuid", "member_id"),
        ]
        for path, field in nested:
            response = await client.get(path, headers=_headers())
            assert response.status_code == 422, (path, response.text)
            body = response.json()
            assert body["code"] == "VALIDATION_FAILED", (path, body)
            assert body["details"][0]["field"] == field, (path, body)
            assert body["details"][0]["location"] == "path", (path, body)

        # PATCH inherits the same malformed-id failure (non-empty body passes the empty-body guard).
        for path, body in [
            ("/api/v1/items/not-a-uuid", {"display_name": "x", "version": 1}),
            ("/api/v1/vendors/not-a-uuid", {"name": "x", "version": 1}),
            ("/api/v1/locations/not-a-uuid", {"name": "x"}),
            ("/api/v1/purchase-orders/not-a-uuid", {"memo": "x", "version": 1}),
            ("/api/v1/warehouses/not-a-uuid", {"name": "x", "version": 1}),
            ("/api/v1/cost-categories/not-a-uuid", {"name": "x"}),
            ("/api/v1/price-levels/not-a-uuid", {"name": "x", "version": 1}),
            ("/api/v1/customer-parts/not-a-uuid", {"notes": "x"}),
            ("/api/v1/consignment-agreements/not-a-uuid", {"notes": "x", "version": 1}),
        ]:
            response = await client.patch(path, json=body, headers=_idem())
            assert response.status_code == 422, (path, response.text)
            assert response.json()["code"] == "VALIDATION_FAILED", (path, response.text)
            assert response.json()["details"][0]["field"] in {
                "item_id", "vendor_id", "id", "po_id", "category_id", "price_level_id", "mapping_id",
                "agreement_id",
            }

        # No state/audit change on any rejected request: valid fixtures keep their version and the
        # tenant's audit-event count is unchanged.
        before_audit = int(
            await _scalar(
                world,
                "SELECT count(*) FROM platform.audit_event WHERE tenant_id = :t",
                {"t": world["tenant_id"]},
            )
        )
        for path in [f"/api/v1/items/{item_id}", f"/api/v1/vendors/{vendor_id}", f"/api/v1/locations/{location_id}"]:
            rejected = await client.patch(
                path.replace(str(item_id), "not-a-uuid").replace(str(vendor_id), "not-a-uuid").replace(str(location_id), "not-a-uuid"),
                json={"version": 1},
                headers=_idem(),
            )
            assert rejected.status_code == 422, rejected.text
        after_audit = int(
            await _scalar(
                world,
                "SELECT count(*) FROM platform.audit_event WHERE tenant_id = :t",
                {"t": world["tenant_id"]},
            )
        )
        assert after_audit == before_audit
        assert (await client.get(f"/api/v1/items/{item_id}", headers=_headers())).status_code == 200
        assert (await client.get(f"/api/v1/vendors/{vendor_id}", headers=_headers())).status_code == 200
        assert (await client.get(f"/api/v1/locations/{location_id}", headers=_headers())).status_code == 200


async def _scalar(world: dict[str, Any], sql: str, params: dict[str, Any]) -> Any:
    # The full app overrides get_db with the same ``db_session`` bound to the request transaction;
    # query through a fresh request-independent helper on the seeded session retained in the world.
    session = world["session"]
    return await session.scalar(text(sql), params)


# --------------------------------------------------------------------------- query params
async def test_every_configured_uuid_query_param_rejects_malformed_value(world: dict[str, Any]) -> None:
    app = world["app"]
    probed = 0
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for name in AFFECTED_ROUTERS:
            module = importlib.import_module(f"app.api.routers.{name}.router")
            query_names = getattr(module, "UUID_QUERY_PARAMS", frozenset())
            for query_name in sorted(query_names):
                route = next(
                    (
                        route
                        for route in _router_routes(name)
                        if "GET" in (route.methods or set())
                        and any(param.name == query_name for param in route.dependant.query_params)
                    ),
                    None,
                )
                assert route is not None, f"{name}: no GET route with query param {query_name!r}"
                url = _concrete_path(route.path) + "?" + urlencode({query_name: "not-a-uuid"})
                response = await client.get(url, headers=_headers())
                assert response.status_code == 422, (name, query_name, url, response.text)
                body = response.json()
                assert body["code"] == "VALIDATION_FAILED", (name, query_name, body)
                assert body["details"][0]["field"] == query_name, (name, query_name, body)
                assert body["details"][0]["location"] == "query", (name, query_name, body)
                probed += 1
        assert probed >= 35, probed


async def test_v2_query_probes_all_4xx_and_valid_uuid_controls_preserved(world: dict[str, Any]) -> None:
    app = world["app"]
    item_id = str(world["item_id"])
    location_id = str(world["location_id"])
    malformed_probes = [
        ("/api/v1/items", {"category_id": "not-a-uuid"}),
        ("/api/v1/items", {"cursor": "not-a-uuid"}),
        ("/api/v1/vendors", {"category_id": "not-a-uuid"}),
        ("/api/v1/vendors", {"cursor": "not-a-uuid"}),
        ("/api/v1/locations", {"parent_id": "not-a-uuid"}),
        (f"/api/v1/locations/{location_id}/posting-eligibility", {"item_id": "not-a-uuid"}),
        ("/api/v1/atp", {"item_id": "not-a-uuid", "location_id": location_id}),
        ("/api/v1/atp", {"item_id": item_id, "location_id": "not-a-uuid"}),
        ("/api/v1/atp/projection", {"item_id": "not-a-uuid", "location_id": location_id}),
        ("/api/v1/atp/projection", {"item_id": item_id, "location_id": "not-a-uuid"}),
        ("/api/v1/prices/effective", {"item_id": "not-a-uuid", "currency_code": "USD"}),
        ("/api/v1/custom-field-values", {"entity_type": "item", "entity_id": "not-a-uuid"}),
        ("/api/v1/component-usage/where-used", {"component_item_id": "not-a-uuid"}),
        ("/api/v1/available-to-build", {"item_id": "not-a-uuid"}),
        ("/api/v1/inventory/availability", {"item_id": "not-a-uuid", "location_id": location_id}),
        ("/api/v1/inventory/availability", {"item_id": item_id, "location_id": "not-a-uuid"}),
        ("/api/v1/warranty/coverage", {"item_id": "not-a-uuid"}),
        ("/api/v1/consignment/eligibility", {"item_id": "not-a-uuid", "location_id": location_id}),
        ("/api/v1/consignment/eligibility", {"item_id": item_id, "location_id": "not-a-uuid"}),
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for path, params in malformed_probes:
            response = await client.get(path, params=params, headers=_headers())
            assert response.status_code != 500, (path, params, response.text)
            assert 400 <= response.status_code < 500, (path, params, response.status_code, response.text)

        # Valid UUID query controls keep working (previously 200/404).
        valid_uuid = str(uuid4())
        valid_controls = [
            ("/api/v1/items", {"category_id": valid_uuid}, {200}),
            ("/api/v1/items", {"cursor": valid_uuid}, {200}),
            ("/api/v1/vendors", {"category_id": valid_uuid}, {200}),
            ("/api/v1/vendors", {"cursor": valid_uuid}, {200, 404}),
            ("/api/v1/atp/projection", {"item_id": item_id, "location_id": location_id}, {200}),
            ("/api/v1/warranty/coverage", {"item_id": item_id}, {200, 409}),
            ("/api/v1/consignment/eligibility", {"item_id": item_id, "location_id": location_id}, {200, 409}),
        ]
        for path, params, expected in valid_controls:
            response = await client.get(path, params=params, headers=_headers())
            assert response.status_code in expected, (path, params, response.status_code, response.text)


async def test_empty_and_repeated_uuid_query_values_never_500(world: dict[str, Any]) -> None:
    """Reviewer Phase-1 edges: empty required filters -> 422; empty optional filters stay 200;
    repeated malformed values are all validated (never 500)."""
    app = world["app"]
    item_id = str(world["item_id"])
    location_id = str(world["location_id"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        # Required UUID query filters with an empty-string value must be 422 (previously 500 in
        # atp / atp/projection / warranty/coverage / consignment/eligibility).
        required_empty = [
            ("/api/v1/atp", [("item_id", ""), ("location_id", location_id)], "item_id"),
            ("/api/v1/atp", [("item_id", item_id), ("location_id", "")], "location_id"),
            ("/api/v1/atp/projection", [("item_id", ""), ("location_id", location_id)], "item_id"),
            ("/api/v1/atp/projection", [("item_id", item_id), ("location_id", "")], "location_id"),
            ("/api/v1/warranty/coverage", [("item_id", "")], "item_id"),
            ("/api/v1/consignment/eligibility", [("item_id", ""), ("location_id", location_id)], "item_id"),
            ("/api/v1/consignment/eligibility", [("item_id", item_id), ("location_id", "")], "location_id"),
        ]
        for path, params, field in required_empty:
            response = await client.get(path, params=params, headers=_headers())
            assert response.status_code == 422, (path, params, response.text)
            body = response.json()
            assert body["code"] == "VALIDATION_FAILED", (path, params, body)
            assert body["details"][0]["field"] == field, (path, params, body)

        # Optional empty list filters keep their pre-existing ignored/200 behavior.
        for path, params in [
            ("/api/v1/items", {"category_id": ""}),
            ("/api/v1/items", {"cursor": ""}),
            ("/api/v1/vendors", {"category_id": ""}),
            ("/api/v1/vendors", {"cursor": ""}),
        ]:
            response = await client.get(path, params=params, headers=_headers())
            assert response.status_code == 200, (path, params, response.status_code, response.text)

        # Optional empty values on other configured filters are skipped (not 4xx from the UUID dep).
        for path, params in [
            ("/api/v1/item-categories", {"parent_id": ""}),
            ("/api/v1/uoms", {"uom_type_id": ""}),
            ("/api/v1/purchase-orders", {"vendor_id": ""}),
            ("/api/v1/costs/item-costs", {"item_id": ""}),
            ("/api/v1/warehouses", {"location_id": ""}),
        ]:
            response = await client.get(path, params=params, headers=_headers())
            assert response.status_code not in {422, 500}, (path, params, response.status_code, response.text)

        # Repeated malformed query values (previously 500 on all 3 reviewer probes) are rejected.
        repeated_malformed = [
            ("/api/v1/items", [("category_id", "not-a-uuid"), ("category_id", "not-a-uuid")], "category_id"),
            ("/api/v1/vendors", [("category_id", "not-a-uuid"), ("category_id", "not-a-uuid")], "category_id"),
            (
                "/api/v1/atp/projection",
                [("item_id", "not-a-uuid"), ("item_id", "not-a-uuid"), ("location_id", location_id)],
                "item_id",
            ),
        ]
        for path, params, field in repeated_malformed:
            response = await client.get(path, params=params, headers=_headers())
            assert response.status_code == 422, (path, params, response.text)
            body = response.json()
            assert body["code"] == "VALIDATION_FAILED", (path, params, body)
            assert body["details"][0]["field"] == field, (path, params, body)

        # Repeated valid + malformed: every repeated value is validated, so the malformed one wins.
        mixed = [
            ("/api/v1/items", [("category_id", item_id), ("category_id", "not-a-uuid")], "category_id"),
            ("/api/v1/vendors", [("cursor", "not-a-uuid"), ("cursor", item_id)], "cursor"),
            (
                "/api/v1/atp/projection",
                [("item_id", item_id), ("item_id", "not-a-uuid"), ("location_id", location_id)],
                "item_id",
            ),
        ]
        for path, params, field in mixed:
            response = await client.get(path, params=params, headers=_headers())
            assert response.status_code == 422, (path, params, response.text)
            assert response.json()["details"][0]["field"] == field, (path, params, response.text)


# --------------------------------------------------------------------------- controls
async def test_valid_existing_unknown_hyphenless_and_malformed_body_controls(world: dict[str, Any]) -> None:
    app = world["app"]
    item_id = str(world["item_id"])
    vendor_id = str(world["vendor_id"])
    location_id = str(world["location_id"])
    unknown = str(uuid4())
    hyphenless = "a" * 32
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        # Valid existing resource -> 200 (primary bug endpoints).
        for path in [f"/api/v1/items/{item_id}", f"/api/v1/vendors/{vendor_id}", f"/api/v1/locations/{location_id}"]:
            response = await client.get(path, headers=_headers())
            assert response.status_code == 200, (path, response.text)

        # Valid unknown UUID -> 404 across modules (no feature flag required for these reads; domain
        # disabled routes return 409, still not 422/500).
        unknown_routes = [
            f"/api/v1/items/{unknown}",
            f"/api/v1/vendors/{unknown}",
            f"/api/v1/locations/{unknown}",
            f"/api/v1/purchase-orders/{unknown}",
            f"/api/v1/warehouses/{unknown}",
            f"/api/v1/cost-versions/{unknown}",
            f"/api/v1/price-levels/{unknown}",
            f"/api/v1/warranty/claims/{unknown}",
            f"/api/v1/consignment-agreements/{unknown}",
            f"/api/v1/allocation-strategies/{unknown}/rules",
        ]
        for path in unknown_routes:
            response = await client.get(path, headers=_headers())
            assert response.status_code in {200, 404, 409}, (path, response.status_code, response.text)
            assert response.status_code not in {422, 500}, (path, response.status_code, response.text)
        for path in [f"/api/v1/items/{unknown}", f"/api/v1/vendors/{unknown}", f"/api/v1/locations/{unknown}"]:
            response = await client.get(path, headers=_headers())
            assert response.status_code == 404, (path, response.text)

        # Hyphenless 32-hex UUID is accepted as a valid UUID and reaches the not-found lookup.
        for path in [f"/api/v1/items/{hyphenless}", f"/api/v1/vendors/{hyphenless}", f"/api/v1/locations/{hyphenless}"]:
            response = await client.get(path, headers=_headers())
            assert response.status_code == 404, (path, response.text)

        # Malformed body UUID in a UUID-typed schema is still FastAPI 422 VALIDATION_ERROR (body
        # validation untouched by the path/query UUID dependency).
        response = await client.post(
            "/api/v1/purchase-orders",
            json={"vendor_id": "not-a-uuid", "lines": []},
            headers=_idem(),
        )
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "VALIDATION_ERROR", response.text


async def test_malformed_api_key_path_ids_and_inventory_cursor_never_500(world: dict[str, Any]) -> None:
    """Reviewer broad sweeps found two 500s outside the 9 module routers: admin API-key rotate/delete
    (UUID path param) and ``/inventory-transactions?cursor=malformed`` (integer cursor)."""
    app = world["app"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for method, path in [
            ("DELETE", "/api/v1/admin/api-keys/not-a-uuid"),
            ("POST", "/api/v1/admin/api-keys/not-a-uuid/rotate"),
            ("POST", "/api/v1/admin/api-keys/not-a-uuid/revoke"),
        ]:
            response = await client.request(method, path, json={"reason": "probe"}, headers=_idem())
            assert response.status_code == 422, (method, path, response.text)
            assert response.json()["code"] == "VALIDATION_FAILED", (method, path, response.text)

        cursor = await client.get("/api/v1/inventory-transactions", params={"cursor": "not-a-uuid"}, headers=_headers())
        assert cursor.status_code == 422, cursor.text
        assert cursor.json()["code"] == "VALIDATION_FAILED", cursor.text
        assert cursor.json()["details"][0]["field"] == "cursor", cursor.text


# --------------------------------------------------------------------------- auth/scope ordering
# Representative malformed-UUID requests across all 10 routers that carry the UUID endpoint wrapper
# (9 module routers + platform api-keys). Covers both FS-00 scope patterns:
#   * parameter dependency pattern (``principal: ReadDep`` = Annotated[PrincipalDep, Depends(require_scope(...))]):
#     item_master GET/PATCH, pricing GET/PATCH;
#   * route ``dependencies=[Depends(require_scope(...))]`` pattern:
#     procurement, costing, traceability, wms, extensions, consigned, replenishment, admin api-keys.
AUTH_ORDERING_CASES: list[tuple[str, str, Any]] = [
    ("GET", "/api/v1/items/not-a-uuid", None),
    ("GET", "/api/v1/items?category_id=not-a-uuid", None),
    ("GET", "/api/v1/vendors/not-a-uuid", None),
    ("GET", "/api/v1/vendors?cursor=not-a-uuid", None),
    ("GET", "/api/v1/cost-versions/not-a-uuid", None),
    ("GET", "/api/v1/price-levels/not-a-uuid", None),
    ("GET", "/api/v1/locations/not-a-uuid", None),
    ("GET", "/api/v1/warehouses/not-a-uuid", None),
    ("GET", "/api/v1/warranty/claims/not-a-uuid", None),
    ("GET", "/api/v1/consignment-agreements/not-a-uuid", None),
    ("GET", "/api/v1/allocation-strategies/not-a-uuid/rules", None),
    ("DELETE", "/api/v1/admin/api-keys/not-a-uuid", None),
    ("GET", "/api/v1/atp/projection?item_id=not-a-uuid&location_id=not-a-uuid", None),
    ("PATCH", "/api/v1/items/not-a-uuid", {"display_name": "x", "version": 1}),
    ("PATCH", "/api/v1/vendors/not-a-uuid", {"name": "x", "version": 1}),
    ("PATCH", "/api/v1/warehouses/not-a-uuid", {"name": "x", "version": 1}),
]

READONLY_SCOPE_CASES: list[tuple[str, str, Any]] = [
    ("DELETE", "/api/v1/admin/api-keys/{id}", None),
    ("POST", "/api/v1/admin/api-keys/{id}/rotate", None),
    ("PATCH", "/api/v1/items/{id}", {"display_name": "x", "version": 1}),
    ("PATCH", "/api/v1/vendors/{id}", {"name": "x", "version": 1}),
    ("PATCH", "/api/v1/cost-categories/{id}", {"name": "x"}),
    ("PATCH", "/api/v1/price-levels/{id}", {"name": "x", "version": 1}),
    ("PATCH", "/api/v1/locations/{id}", {"name": "x", "version": 1}),
    ("PATCH", "/api/v1/warehouses/{id}", {"name": "x", "version": 1}),
    ("PATCH", "/api/v1/customer-parts/{id}", {"notes": "x"}),
    ("PATCH", "/api/v1/consignment-agreements/{id}", {"notes": "x", "version": 1}),
    ("PATCH", "/api/v1/allocation-strategies/{id}", {"name": "x", "version": 1}),
]


def _app_unauthenticated(db_session: Any) -> FastAPI:
    """Full app with real auth/scope dependencies (only DB overridden) for 401 ordering tests."""
    app = create_app()

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return app


async def test_auth_ordering_unauth_and_invalid_token_401_before_malformed_uuid_422(
    world: dict[str, Any],
) -> None:
    app = _app_unauthenticated(world["session"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for method, path, body in AUTH_ORDERING_CASES:
            kwargs: dict[str, Any] = {}
            if body is not None:
                kwargs["json"] = body
            # Missing Authorization + malformed UUID path/query -> 401 TOKEN_INVALID (not 422).
            unauth = await client.request(
                method, path, headers={"Idempotency-Key": uuid4().hex} if method != "GET" else {}, **kwargs
            )
            assert unauth.status_code == 401, (method, path, unauth.text)
            assert unauth.json()["code"] == "TOKEN_INVALID", (method, path, unauth.text)
            # Invalid bearer token + malformed UUID -> 401 TOKEN_INVALID (not 422). Non-empty body
            # keeps the app-level empty-body guard out of the way (PATCH bodies above are non-empty).
            invalid = await client.request(
                method, path,
                headers={"Idempotency-Key": uuid4().hex, "Authorization": "Bearer invalid-token"}
                if method != "GET"
                else {"Authorization": "Bearer invalid-token"},
                **kwargs,
            )
            assert invalid.status_code == 401, (method, path, invalid.text)
            assert invalid.json()["code"] == "TOKEN_INVALID", (method, path, invalid.text)


async def test_auth_ordering_readonly_scope_denied_403_before_malformed_uuid_422(
    world: dict[str, Any], rbac_catalogue: dict[str, Any]
) -> None:
    readonly_scopes = frozenset(
        next(template["scopes"] for template in rbac_catalogue["role_templates"] if template["key"] == "readonly")
    )
    readonly = _principal(world["tenant_id"], readonly_scopes)
    app = _app_for(world["session"], readonly)
    unknown = str(uuid4())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for method, template, body in READONLY_SCOPE_CASES:
            kwargs: dict[str, Any] = {}
            if body is not None:
                kwargs["json"] = body
            for value in ("not-a-uuid", unknown):
                path = template.replace("{id}", value)
                response = await client.request(method, path, headers=_idem(), **kwargs)
                assert response.status_code == 403, (method, path, response.text)
                assert response.json()["code"] == "FORBIDDEN_SCOPE", (method, path, response.text)


async def test_auth_ordering_authenticated_authorized_malformed_uuid_422_across_ten_routers(
    world: dict[str, Any],
) -> None:
    app = world["app"]  # admin-scoped principal (authorized for all 10 routers)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for method, path, body in AUTH_ORDERING_CASES:
            kwargs: dict[str, Any] = {}
            if body is not None:
                kwargs["json"] = body
            response = await client.request(method, path, headers=_idem() if method != "GET" else _headers(), **kwargs)
            assert response.status_code == 422, (method, path, response.text)
            assert response.json()["code"] == "VALIDATION_FAILED", (method, path, response.text)


# Exact 14 routes from reviewer Phase-2 probe_query_edges (empty optional UUID filters previously 500).
EMPTY_QUERY_FILTER_CASES: list[tuple[str, str]] = [
    ("/api/v1/costs/valuation", "item_id"),
    ("/api/v1/costs/valuation", "location_id"),
    ("/api/v1/costs/valuation/by-layer", "item_id"),
    ("/api/v1/costs/valuation/by-layer", "location_id"),
    ("/api/v1/costs/pending-recalculations", "item_id"),
    ("/api/v1/standard-costs", "cost_category_id"),
    ("/api/v1/standard-costs", "item_id"),
    ("/api/v1/cost-rollups", "cost_version_id"),
    ("/api/v1/cost-variances", "fiscal_period_id"),
    ("/api/v1/cost-variances", "item_id"),
    ("/api/v1/cost-variances", "work_order_id"),
    ("/api/v1/group-average-balances", "group_id"),
    ("/api/v1/group-average-balances", "item_id"),
    ("/api/v1/consigned/balances", "agreement_id"),
]


async def test_empty_optional_uuid_filters_treated_as_absent_all_fourteen_routes(
    world: dict[str, Any],
) -> None:
    app = world["app"]
    item_id = str(world["item_id"])
    location_id = str(world["location_id"])
    valid_values = {
        "item_id": item_id,
        "location_id": location_id,
        "cost_category_id": str(uuid4()),
        "cost_version_id": str(uuid4()),
        "fiscal_period_id": str(uuid4()),
        "work_order_id": str(uuid4()),
        "group_id": str(uuid4()),
        "agreement_id": str(uuid4()),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        for path, param in EMPTY_QUERY_FILTER_CASES:
            baseline = await client.get(path, headers=_headers())
            empty = await client.get(path, params={param: ""}, headers=_headers())
            assert baseline.status_code == 200, (path, param, baseline.text)
            assert empty.status_code == 200, (path, param, empty.text)
            assert empty.json() == baseline.json(), (path, param, "empty filter must be ignored")
            # Valid UUID filter continues to be accepted (200, no validation error/500).
            valid = await client.get(path, params={param: valid_values[param]}, headers=_headers())
            assert valid.status_code == 200, (path, param, valid.text)
            # Non-empty malformed value is still rejected by the post-auth UUID validator.
            malformed = await client.get(path, params={param: "not-a-uuid"}, headers=_headers())
            assert malformed.status_code == 422, (path, param, malformed.text)
            assert malformed.json()["code"] == "VALIDATION_FAILED", (path, param, malformed.text)
            assert malformed.json()["details"][0]["field"] == param, (path, param, malformed.text)
