"""BUG-033: empty JSON ``{}`` is accepted on documented optional-body action endpoints."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.deps import reject_empty_create_body, scope_registry, token_service


def _valid_token(
    *,
    scopes: frozenset[str] | None = None,
    now: datetime | None = None,
    ttl_seconds: int | None = None,
) -> str:
    """Mint a real signed access token (the empty-body guard validates credentials first)."""
    if scopes is None:
        scopes = frozenset(scope_registry().catalogue.scopes_by_name)
    token, _ = token_service().issue_access_token(
        identity_id="00000000-0000-4000-8000-000000000001",
        app_user_id="00000000-0000-4000-8000-000000000002",
        tenant_id="00000000-0000-4000-8000-000000000003",
        token_version=0,
        scopes=scopes,
        now=now,
        ttl_seconds=ttl_seconds,
    )
    return token


def _request(
    path: str,
    *,
    method: str = "POST",
    body: bytes = b"{}",
    authorization: bytes | None = None,
) -> Request:
    if authorization is None:
        authorization = f"Bearer {_valid_token()}".encode()
    headers = [
        (b"authorization", authorization),
        (b"content-type", b"application/json"),
    ]

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {"type": "http", "http_version": "1.1", "method": method, "path": path, "raw_path": path.encode(),
         "query_string": b"", "headers": headers, "scheme": "http", "server": ("testserver", 80),
         "client": ("127.0.0.1", 1234), "root_path": ""},
        receive,
    )


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/shipments/ship-1/ready", "POST"),
        ("/api/v1/wms/device-sessions/session-1/heartbeat", "PATCH"),
        ("/api/v1/wms/device-sessions/session-1/end", "POST"),
        ("/api/v1/special-order-links/link-1/fulfil", "POST"),
        ("/api/v1/putaway-tasks/task-1/complete", "POST"),
    ],
)
async def test_optional_body_action_endpoints_accept_empty_object(path: str, method: str) -> None:
    await reject_empty_create_body(_request(path, method=method))


@pytest.mark.parametrize(
    ("path", "method"),
    [
        # reset-counter's body is required (qty required in OpenAPI): {} stays rejected.
        ("/api/v1/quality/inspection-triggers/trigger-1/reset-counter", "POST"),
        # create-style endpoints still require their payload.
        ("/api/v1/locations", "POST"),
        ("/api/v1/inventory-adjustments", "POST"),
    ],
)
async def test_required_body_endpoints_still_reject_empty_object(path: str, method: str) -> None:
    with pytest.raises(HTTPException) as excinfo:
        await reject_empty_create_body(_request(path, method=method))
    assert excinfo.value.status_code == 422


async def test_non_empty_and_non_json_bodies_pass_guard() -> None:
    await reject_empty_create_body(_request("/api/v1/locations", body=json.dumps({"code": "WH1"}).encode()))
    await reject_empty_create_body(_request("/api/v1/locations", body=b""))

    headers = [(b"authorization", f"Bearer {_valid_token()}".encode()), (b"content-type", b"text/plain")]

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    request = Request(
        {"type": "http", "http_version": "1.1", "method": "POST", "path": "/api/v1/locations",
         "raw_path": b"/api/v1/locations", "query_string": b"", "headers": headers, "scheme": "http",
         "server": ("testserver", 80), "client": ("127.0.0.1", 1234), "root_path": ""},
        receive,
    )
    await reject_empty_create_body(request)


# --------------------------------------------------------------------------- ordering hardening (T95)
@pytest.mark.parametrize(
    "authorization",
    [
        b"Bearer invalid-token",
        b"Bearer ",
        b"Basic dXNlcjpwYXNz",
    ],
)
async def test_invalid_credentials_defer_required_body_guard(authorization: bytes) -> None:
    """Invalid/malformed credentials are left for route auth (401/403); the guard must not 422."""
    await reject_empty_create_body(_request("/api/v1/inventory-adjustments", authorization=authorization))


async def test_expired_bearer_defers_required_body_guard() -> None:
    token = _valid_token(now=datetime(2020, 1, 1, tzinfo=UTC), ttl_seconds=1)
    await reject_empty_create_body(
        _request("/api/v1/inventory-adjustments", authorization=f"Bearer {token}".encode())
    )


async def test_valid_credentials_still_reject_required_body() -> None:
    with pytest.raises(HTTPException) as excinfo:
        await reject_empty_create_body(_request("/api/v1/locations"))
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail == "request body must contain the required fields"
