"""Required Idempotency-Key header error contract for item-master (no DB)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient

from app.api.deps import Principal, require_scope, token_service
from app.api.main import create_app
from app.api.routers.item_master.router import IdempotencyDep


def _client() -> TestClient:
    app = create_app()
    router = APIRouter()

    @router.post("/probe-idempotency")
    async def probe(
        principal: Annotated[Principal, Depends(require_scope("items.create"))],
        key: IdempotencyDep = None,
    ) -> dict[str, str | None]:
        return {"key": key}

    app.include_router(router)
    return TestClient(app)


def _token() -> str:
    token, _ = token_service().issue_access_token(
        identity_id=str(uuid.uuid4()), app_user_id=str(uuid.uuid4()), tenant_id=str(uuid.uuid4()),
        token_version=1, scopes=("items.create",),
    )
    return token


def test_missing_idempotency_key_is_400_with_stable_code() -> None:
    response = _client().post("/probe-idempotency", headers={"Authorization": f"Bearer {_token()}"}, json={"x": 1})
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_present_idempotency_key_reaches_handler() -> None:
    response = _client().post(
        "/probe-idempotency",
        headers={"Authorization": f"Bearer {_token()}", "Idempotency-Key": "k-1"},
        json={"x": 1},
    )
    assert response.status_code == 200 and response.json() == {"key": "k-1"}


def test_unauthenticated_request_still_401_before_header_error() -> None:
    response = _client().post("/probe-idempotency", json={"x": 1})
    assert response.status_code == 401
