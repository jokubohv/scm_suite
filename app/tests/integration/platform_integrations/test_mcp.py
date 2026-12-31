"""MCP gateway: API-key-only auth, protocol surface and curated tool catalogue."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from app.api.deps import AuthContext, get_db, get_request_auth, require_api_key_auth, scope_registry
from app.api.main import create_app
from app.api.routers.platform import mcp as mcp_router
from app.core.models import platform as p

pytestmark = pytest.mark.asyncio

EXCLUDED = ("/api/v1/auth", "/api/v1/admin", "/api/v1/me", "/api/v1/platform", "/api/v1/internal", "/api/v1/bootstrap")


def _fake_auth() -> AuthContext:
    return AuthContext(
        kind="api_key",
        identity_id="00000000-0000-0000-0000-000000000001",
        app_user_id="00000000-0000-0000-0000-000000000002",
        tenant_id="00000000-0000-0000-0000-000000000003",
        token_version=0,
        scopes=frozenset({"items.read"}),
    )


def _app():
    app = create_app()
    app.dependency_overrides[require_api_key_auth] = _fake_auth
    return app


async def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def test_tool_registry_is_derived_from_runtime_openapi() -> None:
    app = create_app()
    spec = app.openapi()
    tools = mcp_router.build_tool_registry(spec)
    names = [tool.name for tool in tools]
    assert len(tools) >= 200
    assert len(names) == len(set(names))
    assert "scm_api_request" in names
    assert any(name.startswith("inventory_adjustments_") for name in names)
    assert any(name.startswith("purchase_orders_") for name in names)
    assert any(name.startswith("work_orders_") for name in names)
    opaque_body_tools = [tool.name for tool in tools
                         if tool.has_body and tool.body_additional and not tool.body_properties]
    assert not opaque_body_tools, opaque_body_tools
    for tool in tools:
        if tool.name == "scm_api_request":
            continue
        assert tool.path.startswith("/api/v1/")
        assert not any(tool.path == prefix or tool.path.startswith(prefix + "/") for prefix in EXCLUDED)
        assert tool.method.lower() in spec["paths"][tool.path]
        assert tool.input_schema.get("type") == "object"
        # Path parameters must be required in the generated schema.
        for parameter in tool.path_params:
            assert parameter in tool.input_schema.get("properties", {})
            assert parameter in tool.input_schema.get("required", [])
        assert re.match(r"^[a-z0-9_]+$", tool.name)


async def test_p1_resource_tools_are_curated_and_empty_tools_removed() -> None:
    """P1 residual cleanup: lots/fulfilments/inventory-transactions are curated; empty list tools go."""
    tools = mcp_router.build_tool_registry(create_app().openapi())
    names = {tool.name for tool in tools}
    for expected in (
        "lots_list",
        "lots_get",
        "lots_create",
        "fulfillments_create",
        "inventory_transactions_list",
        "inventory_transactions_create",
        "inventory_transactions_get",
        "inventory_transactions_reverse",
    ):
        assert expected in names, expected
    assert "reports_list" not in names
    assert "work_centers_list" not in names
    # Still reachable through the generic escape hatch, which remains present.
    assert "scm_api_request" in names


async def test_api_request_schemas_are_typed_and_injected() -> None:
    spec = create_app().openapi()

    def resolve(schema: dict) -> dict:
        while isinstance(schema, dict) and "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            schema = spec["components"]["schemas"][name]
        return schema

    def schemas_is_opaque(schema: dict) -> bool:
        return schema.get("type") == "object" and not (schema.get("properties") or {})

    opaque = []
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method not in {"post", "put", "patch"}:
                continue
            request_body = operation.get("requestBody")
            if not request_body:
                continue
            schema = resolve((request_body.get("content") or {}).get("application/json", {}).get("schema") or {})
            properties = schema.get("properties") or {}
            if schema.get("type") == "object" and not properties:
                opaque.append(f"{method.upper()} {path}")
    assert not opaque, opaque
    receipt = resolve(spec["paths"]["/api/v1/item-receipts"]["post"]["requestBody"]["content"]["application/json"]["schema"])
    assert {"vendor_id", "lines", "receipt_type", "location_id"} <= set(receipt["properties"])
    assert "lines" in receipt["required"]
    receipt_type_schema = receipt["properties"]["receipt_type"]
    receipt_type_enum = receipt_type_schema.get("enum") or [
        branch.get("enum") for branch in receipt_type_schema.get("anyOf", []) if branch.get("enum")
    ][0]
    assert "STANDALONE" in receipt_type_enum
    adjustment = resolve(spec["paths"]["/api/v1/inventory-adjustments"]["post"]["requestBody"]["content"]["application/json"]["schema"])
    assert "lines" in adjustment["properties"]

    from app.api.main import create_app as _create

    tools = mcp_router.build_tool_registry(_create().openapi())
    by_name = {tool.name: tool for tool in tools}
    receipt_tool = by_name["item_receipts_create"]
    assert "vendor_id" in receipt_tool.input_schema["properties"]
    assert "lines" in receipt_tool.input_schema["properties"]
    receipt_type_schema = receipt_tool.input_schema["properties"]["receipt_type"]
    receipt_type_enum = receipt_type_schema.get("enum") or [
        branch.get("enum") for branch in receipt_type_schema.get("anyOf", []) if branch.get("enum")
    ][0]
    assert "STANDALONE" in receipt_type_enum
    assert receipt_tool.body_additional is False
    count_approve = by_name["inventory_counts_approve"]
    assert "comment" in count_approve.input_schema["properties"]
    assert "body" not in count_approve.input_schema["properties"]
    count_capture = by_name["inventory_counts_lines"]
    assert "lines" in count_capture.input_schema["properties"]
    count_capture_line = count_capture.input_schema["properties"]["lines"]["items"]
    if "$ref" in count_capture_line:
        count_capture_line = spec["components"]["schemas"][count_capture_line["$ref"].rsplit("/", 1)[-1]]
    assert "line_id" in (count_capture_line.get("properties") or {})
    commitment_release = by_name["inventory_commitments_release"]
    assert "qty" in commitment_release.input_schema["properties"]


async def test_mcp_info_and_tools_list_require_api_key_dependency() -> None:
    app = _app()
    async with await _client(app) as client:
        info = await client.get("/api/v1/mcp")
        assert info.status_code == 200
        body = info.json()
        assert body["auth"] == {"header": "X-API-Key", "jwt_allowed": False}
        assert body["tool_count"] >= 200
        assert body["tools"]
        tools = await client.post(
            "/api/v1/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert tools.status_code == 200
        payload = tools.json()
        assert payload["result"]["tools"]
        assert payload["result"]["tools"][0]["inputSchema"]["type"] == "object"


async def test_mcp_protocol_initialize_resources_prompts_and_notifications() -> None:
    app = _app()
    async with await _client(app) as client:
        initialized = await client.post(
            "/api/v1/mcp",
            json={"jsonrpc": "2.0", "id": "init", "method": "initialize",
                  "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}}},
        )
        assert initialized.status_code == 200
        assert initialized.json()["result"]["serverInfo"]["name"] == "scm-inventory-mcp"
        assert initialized.json()["result"]["capabilities"]["tools"]

        resources = await client.post(
            "/api/v1/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}})
        assert resources.status_code == 200
        uris = [row["uri"] for row in resources.json()["result"]["resources"]]
        assert "scm://openapi" in uris

        read = await client.post(
            "/api/v1/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "scm://mcp/tools"}})
        assert read.status_code == 200
        assert read.json()["result"]["contents"][0]["mimeType"] == "application/json"

        prompts = await client.post(
            "/api/v1/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "prompts/list", "params": {}})
        assert prompts.status_code == 200
        names = [row["name"] for row in prompts.json()["result"]["prompts"]]
        assert "inventory_adjustment" in names
        assert "procure_to_pay" in names

        notification = await client.post(
            "/api/v1/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notification.status_code == 202

        unknown = await client.post(
            "/api/v1/mcp", json={"jsonrpc": "2.0", "id": 5, "method": "not/a/method", "params": {}})
        assert unknown.status_code == 200
        assert unknown.json()["error"]["code"] == -32601


async def test_generic_tool_blocks_auth_and_admin_paths() -> None:
    app = _app()
    async with await _client(app) as client:
        blocked = await client.post(
            "/api/v1/mcp",
            json={"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                  "params": {"name": "scm_api_request", "arguments": {"method": "GET", "path": "/api/v1/auth/login"}}},
        )
        assert blocked.status_code == 200
        result = blocked.json()["result"]
        assert result["isError"] is True
        assert "TOOL_ARGUMENT_ERROR" in result["content"][0]["text"]


async def test_mcp_argument_type_and_invalid_envelope_error_shape() -> None:
    """BUG-044/045: [] arguments are rejected and invalid envelopes keep a plain error message."""
    app = _app()
    async with await _client(app) as client:
        empty_arguments = await client.post(
            "/api/v1/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                  "params": {"name": "items_list", "arguments": []}},
        )
        assert empty_arguments.status_code == 200
        body = empty_arguments.json()
        assert "result" not in body
        assert body["error"]["code"] == -32602
        assert body["error"]["message"] == "tools/call requires name and object arguments"

        non_empty_list = await client.post(
            "/api/v1/mcp",
            json={"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                  "params": {"name": "items_list", "arguments": ["x"]}},
        )
        assert non_empty_list.status_code == 200
        assert non_empty_list.json()["error"]["code"] == -32602

        invalid = await client.post(
            "/api/v1/mcp", json={"jsonrpc": "1.0", "id": "env-1", "method": "ping"}
        )
        assert invalid.status_code == 400
        invalid_body = invalid.json()
        assert invalid_body["jsonrpc"] == "2.0"
        assert invalid_body["id"] == "env-1"
        assert invalid_body["error"]["code"] == -32600
        assert invalid_body["error"]["message"] == "Invalid JSON-RPC request"
        assert "{" not in invalid_body["error"]["message"]

        not_object = await client.post(
            "/api/v1/mcp", json={"jsonrpc": "2.0", "id": "env-2", "method": "ping", "params": []}
        )
        # Non-object params are rejected at the request-model boundary with a 422 validation error.
        assert not_object.status_code == 422
        assert not_object.json()["code"] == "VALIDATION_ERROR"


async def test_mcp_rejects_jwt_bearer() -> None:
    app = create_app()  # no dependency override
    async with await _client(app) as client:
        missing = await client.post("/api/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}})
        assert missing.status_code == 401
        jwt = await client.post(
            "/api/v1/mcp",
            headers={"Authorization": "Bearer not-a-valid-jwt"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
        )
        assert jwt.status_code == 401


async def test_openapi_contract_is_complete() -> None:
    from app.api.main import create_app as _create

    spec = _create().openapi()

    def deref(schema):
        seen = set()
        while isinstance(schema, dict) and "$ref" in schema:
            ref = schema["$ref"]
            if ref in seen:
                break
            seen.add(ref)
            node = spec
            for part in ref[2:].split("/"):
                node = node.get(part, {}) if isinstance(node, dict) else {}
            schema = node
        return schema

    def typed(schema) -> bool:
        schema = deref(schema)
        if not isinstance(schema, dict) or not schema:
            return False
        if schema.get("type") == "object" or "properties" in schema:
            return bool(schema.get("properties")) or schema.get("additionalProperties") is False
        if schema.get("type") == "array":
            return typed(schema.get("items") or {})
        return bool(schema.get("type") or schema.get("anyOf") or schema.get("oneOf"))

    opaque_requests = []
    opaque_2xx = []
    missing_problem = []
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            request_body = operation.get("requestBody")
            if request_body:
                schema = deref((request_body.get("content") or {}).get("application/json", {}).get("schema") or {})
                props = schema.get("properties") or {}
                if schema.get("type") == "object" and not props:
                    opaque_requests.append(f"{method.upper()} {path}")
            responses = operation.get("responses") or {}
            for code, response in responses.items():
                if code.startswith("2"):
                    for media, content in (response.get("content") or {}).items():
                        if "json" not in media:
                            continue
                        if not typed(content.get("schema") or {}):
                            opaque_2xx.append(f"{method.upper()} {path} {code}")
            for code in ("400", "401", "403", "404", "409", "412", "422", "500", "503"):
                if "application/problem+json" not in (responses.get(code, {}).get("content") or {}):
                    missing_problem.append(f"{method.upper()} {path} {code}")

    assert not opaque_requests, opaque_requests[:10]
    assert not opaque_2xx, opaque_2xx[:10]
    assert not missing_problem, missing_problem[:10]
    def deref(schema):
        while isinstance(schema, dict) and "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            schema = spec["components"]["schemas"][name]
        return schema

    detail = deref(spec["paths"]["/api/v1/items/{item_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"])
    assert "item_number" in detail["properties"] and "items" not in detail["properties"]
    listing = deref(spec["paths"]["/api/v1/items"]["get"]["responses"]["200"]["content"]["application/json"]["schema"])
    assert "items" in listing["properties"]
    assert {"BearerAuth", "ApiKeyAuth", "SuperAdminToken"} <= set(
        spec["components"]["securitySchemes"]
    )
    assert spec.get("security")
    reports = [p for p in spec["paths"] if p.startswith("/api/v1/reports")]
    # 24 pre-tranche-2 report paths + /reports/revenue + /reports/revenue-detail.
    assert len(reports) == 26


async def test_p1_routes_use_native_fastapi_response_models() -> None:
    spec = create_app().openapi()
    schemas = spec["components"]["schemas"]
    expected = {
        ("/api/v1/items", "get"): "ItemPage",
        ("/api/v1/items/{item_id}", "get"): "ItemOut",
        ("/api/v1/item-receipts", "get"): "ReceiptPage",
        ("/api/v1/item-receipts/{receipt_id}", "get"): "ReceiptOut",
        ("/api/v1/inventory-adjustments", "get"): "AdjustmentPage",
        ("/api/v1/inventory-adjustments/{id}", "get"): "AdjustmentOut",
        ("/api/v1/inventory-transfers", "get"): "TransferPage",
        ("/api/v1/inventory-transfers/{id}", "get"): "TransferOut",
        ("/api/v1/inventory-counts", "get"): "CountPage",
        ("/api/v1/inventory-counts/{count_id}", "get"): "CountOut",
    }
    for (path, method), model in expected.items():
        schema = spec["paths"][path][method]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema.get("$ref", "").endswith("/" + model), (path, schema)
        assert model in schemas, model
        assert spec["paths"][path][method].get("x-schema-source") is None
    item_request = spec["paths"]["/api/v1/items"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert item_request.get("$ref", "").endswith("/ItemCreate")
    receipt_request = spec["paths"]["/api/v1/item-receipts"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert receipt_request.get("$ref", "").endswith("/ReceiptCreate")


# --------------------------------------------------------------------------- generic write idempotency (R-11)
def _mcp_request(headers: dict[str, str] | None = None) -> Any:
    from starlette.requests import Request

    raw_headers = [
        (name.lower().encode(), value.encode())
        for name, value in (headers or {"X-API-Key": "test-key"}).items()
    ]

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/api/v1/mcp",
        "raw_path": b"/api/v1/mcp",
        "query_string": b"",
        "headers": raw_headers,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
    }
    return Request(scope, receive)


async def test_generic_write_auto_attaches_idempotency_key_and_preserves_caller_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generic ``scm_api_request`` writes always carry an Idempotency-Key; reads never do."""
    tools = {tool.name: tool for tool in mcp_router.build_tool_registry(create_app().openapi())}
    generic = tools["scm_api_request"]
    assert "idempotency_key" in generic.input_schema["properties"]
    captured: list[dict[str, Any]] = []

    async def _fake_proxy(
        request: Any,
        method: str,
        path: str,
        *,
        api_key: str,
        query: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        captured.append({"method": method, "path": path, "headers": dict(headers or {}), "body": body})
        return mcp_router._tool_result(201 if method != "GET" else 200, {"ok": True})

    monkeypatch.setattr(mcp_router, "_proxy_http", _fake_proxy)

    # POST/PUT/PATCH/DELETE each receive a generated 32-hex key when the caller supplies neither form.
    generated: list[str] = []
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        arguments: dict[str, Any] = {"method": method, "path": "/api/v1/inventory-reason-codes"}
        if method != "DELETE":
            arguments["body"] = {"code": f"K-{method}"}
        await mcp_router._call_tool(generic, arguments, _mcp_request())
        key = captured[-1]["headers"].get("Idempotency-Key")
        assert key is not None and re.fullmatch(r"[0-9a-f]{32}", key), (method, captured[-1]["headers"])
        generated.append(key)
    assert len(set(generated)) == len(generated), "generated keys must be distinct per call"

    # Caller-supplied tool argument is preserved verbatim.
    await mcp_router._call_tool(
        generic,
        {"method": "POST", "path": "/api/v1/inventory-reason-codes", "idempotency_key": "caller-key-1"},
        _mcp_request(),
    )
    assert captured[-1]["headers"]["Idempotency-Key"] == "caller-key-1"

    # Outer MCP Idempotency-Key header is forwarded when the tool argument is absent.
    await mcp_router._call_tool(
        generic,
        {"method": "POST", "path": "/api/v1/inventory-reason-codes"},
        _mcp_request({"X-API-Key": "test-key", "Idempotency-Key": "outer-key-2"}),
    )
    assert captured[-1]["headers"]["Idempotency-Key"] == "outer-key-2"

    # Explicit argument wins over the outer header.
    await mcp_router._call_tool(
        generic,
        {"method": "POST", "path": "/api/v1/inventory-reason-codes", "idempotency_key": "arg-key-3"},
        _mcp_request({"X-API-Key": "test-key", "Idempotency-Key": "outer-key-2"}),
    )
    assert captured[-1]["headers"]["Idempotency-Key"] == "arg-key-3"

    # GET/read behavior unchanged: no Idempotency-Key forwarded even if the outer request carries one.
    await mcp_router._call_tool(
        generic,
        {"method": "GET", "path": "/api/v1/inventory-reason-codes"},
        _mcp_request({"X-API-Key": "test-key", "Idempotency-Key": "outer-key-2"}),
    )
    assert "Idempotency-Key" not in captured[-1]["headers"]
    assert captured[-1]["method"] == "GET"

    # Non-string caller key is rejected with the existing argument-error path.
    with pytest.raises(ValueError, match="idempotency_key must be a string"):
        await mcp_router._call_tool(
            generic,
            {"method": "POST", "path": "/api/v1/inventory-reason-codes", "idempotency_key": 123},
            _mcp_request(),
        )


async def test_curated_tools_idempotency_headers_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Curated writes keep auto-generating a key; curated reads still send no key."""
    tools = {tool.name: tool for tool in mcp_router.build_tool_registry(create_app().openapi())}
    captured: list[dict[str, Any]] = []

    async def _fake_proxy(
        request: Any,
        method: str,
        path: str,
        *,
        api_key: str,
        query: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        captured.append({"method": method, "path": path, "headers": dict(headers or {}), "body": body})
        return mcp_router._tool_result(201 if method != "GET" else 200, {"ok": True})

    monkeypatch.setattr(mcp_router, "_proxy_http", _fake_proxy)

    await mcp_router._call_tool(
        tools["item_categories_create"],
        {"code": "MCP-CAT", "name": "MCP Category"},
        _mcp_request(),
    )
    assert captured[-1]["method"] == "POST"
    assert captured[-1]["path"] == "/api/v1/item-categories"
    assert re.fullmatch(r"[0-9a-f]{32}", captured[-1]["headers"].get("Idempotency-Key", ""))

    await mcp_router._call_tool(tools["item_categories_list"], {}, _mcp_request())
    assert captured[-1]["method"] == "GET"
    assert "Idempotency-Key" not in captured[-1]["headers"]


def _proxy_app(db_session: Any, tenant: Any) -> Any:
    """Real app with DB + API-key auth pinned to a seeded tenant for end-to-end MCP proxy tests."""
    app = create_app()
    scopes = frozenset(scope_registry().catalogue.scopes_by_name)

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    async def _override_auth() -> AuthContext:
        return AuthContext(
            kind="api_key",
            identity_id="00000000-0000-4000-8000-000000000011",
            app_user_id="00000000-0000-4000-8000-000000000012",
            tenant_id=str(tenant),
            token_version=0,
            scopes=scopes,
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_request_auth] = _override_auth
    return app


def _disable_test_client_idempotency_injection(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared harness injects Idempotency-Key into every mutating test request; disable it so the
    inner generic write is accepted only because ``mcp._call_tool`` itself attaches the header."""
    import app.tests.conftest as tests_conftest

    monkeypatch.setattr(tests_conftest, "_apply_default_idempotency_key", lambda request: None)


async def test_generic_post_through_real_proxy_is_201_replays_and_curated_still_works(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: generic POST to a non-curated write route returns 201 (was 400
    IDEMPOTENCY_KEY_REQUIRED), replays with the same caller-supplied key, and curated writes still work."""
    _disable_test_client_idempotency_injection(monkeypatch)
    tenant = uuid4()
    await db_session.execute(
        p.tenant.insert().values(
            id=tenant,
            tenant_id=tenant,
            code=f"MCP-{tenant.hex[:10]}",
            name="MCP Proxy Tenant",
            base_currency_code="USD",
            timezone="UTC",
            status="ACTIVE",
            negative_inventory_policy="ALLOW",
            rounding_mode="PER_MOVEMENT",
            retention_ledger_years=7,
            settings={},
            version=1,
        )
    )
    await db_session.execute(
        p.feature_flag.insert().values(
            id=uuid4(),
            tenant_id=tenant,
            flag_key="traceability.registry.enabled",
            is_enabled=True,
            source="TEST",
            version=1,
        )
    )
    await db_session.flush()
    app = _proxy_app(db_session, tenant)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        async def call_tool(
            name: str, arguments: dict[str, Any], *, headers: dict[str, str] | None = None
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            response = await client.post(
                "/api/v1/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": uuid4().hex[:8],
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                headers={"X-API-Key": "test-key", **(headers or {})},
            )
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            return result, json.loads(result["content"][0]["text"])

        # 1) No supplied key: the generic branch generates one; POST succeeds through the real proxy.
        auto_code = f"MCG-{uuid4().hex[:8].upper()}"
        result, payload = await call_tool(
            "scm_api_request",
            {
                "method": "POST",
                "path": "/api/v1/locations",
                "body": {"code": auto_code, "name": "Auto", "location_type": "WAREHOUSE"},
            },
        )
        assert result["isError"] is False, result
        assert payload["status_code"] == 201, payload
        assert payload["data"]["location"]["code"] == auto_code, payload

        # 2) Caller-supplied key via tool argument: identical writes replay one resource.
        replay_code = f"MCR-{uuid4().hex[:8].upper()}"
        replay_key = f"mcp-replay-{uuid4().hex}"
        replay_args = {
            "method": "POST",
            "path": "/api/v1/locations",
            "body": {"code": replay_code, "name": "Replay", "location_type": "WAREHOUSE"},
            "idempotency_key": replay_key,
        }
        first_result, first = await call_tool("scm_api_request", replay_args)
        second_result, second = await call_tool("scm_api_request", replay_args)
        assert first_result["isError"] is False and second_result["isError"] is False
        assert first["status_code"] == 201 and second["status_code"] == 201
        assert first["data"]["location"]["id"] == second["data"]["location"]["id"], (first, second)
        count = await db_session.scalar(
            text("SELECT count(*) FROM traceability.location WHERE tenant_id = :tenant AND code = :code"),
            {"tenant": tenant, "code": replay_code},
        )
        assert count == 1, count

        # 3) Caller-supplied key via outer MCP Idempotency-Key header also replays one resource.
        header_code = f"MCH-{uuid4().hex[:8].upper()}"
        header_key = f"mcp-outer-{uuid4().hex}"
        header_args = {
            "method": "POST",
            "path": "/api/v1/locations",
            "body": {"code": header_code, "name": "Outer", "location_type": "WAREHOUSE"},
        }
        first_h_result, first_h = await call_tool(
            "scm_api_request", header_args, headers={"Idempotency-Key": header_key}
        )
        second_h_result, second_h = await call_tool(
            "scm_api_request", header_args, headers={"Idempotency-Key": header_key}
        )
        assert first_h_result["isError"] is False and second_h_result["isError"] is False
        assert first_h["status_code"] == 201 and second_h["status_code"] == 201
        assert first_h["data"]["location"]["id"] == second_h["data"]["location"]["id"], (first_h, second_h)
        h_count = await db_session.scalar(
            text("SELECT count(*) FROM traceability.location WHERE tenant_id = :tenant AND code = :code"),
            {"tenant": tenant, "code": header_code},
        )
        assert h_count == 1, h_count

        # 4) Generic GET still reads through the proxy (no Idempotency-Key required).
        get_result, get_payload = await call_tool(
            "scm_api_request", {"method": "GET", "path": "/api/v1/locations"}
        )
        assert get_result["isError"] is False, get_result
        assert get_payload["status_code"] == 200, get_payload
        listed = {row["code"] for row in get_payload["data"]["items"]}
        assert {auto_code, replay_code, header_code} <= listed, listed

        # 5) Curated write tool regression: existing auto-generated key path still creates.
        curated_code = f"MCC-{uuid4().hex[:8].upper()}"
        curated_result, curated = await call_tool(
            "locations_create",
            {"code": curated_code, "name": "Curated MCP", "location_type": "WAREHOUSE"},
        )
        assert curated_result["isError"] is False, curated_result
        assert curated["status_code"] == 201, curated
        assert curated["data"]["location"]["code"] == curated_code, curated

        # 6) Blocked path error shape unchanged (TOOL_ARGUMENT_ERROR, isError true).
        blocked_result, blocked = await call_tool(
            "scm_api_request", {"method": "GET", "path": "/api/v1/auth/login"}
        )
        assert blocked_result["isError"] is True
        assert blocked["status_code"] == 422 and blocked["data"]["code"] == "TOOL_ARGUMENT_ERROR", blocked
