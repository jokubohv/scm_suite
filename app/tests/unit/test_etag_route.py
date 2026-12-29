"""Version ETag on GET responses returned by SCMAPIRoute (no DB)."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.api.routing import SCMAPIRoute
from app.api.schemas.platform import PlatformObject, VersionedPlatformObject


def _client() -> TestClient:
    app = FastAPI()
    router = APIRouter(route_class=SCMAPIRoute)

    @router.get("/resource")
    async def resource() -> dict:
        return {"id": "x", "version": 3, "name": "demo"}

    @router.get("/list")
    async def listing() -> dict:
        return {"items": [{"id": "x", "version": 3}], "count": 1}

    app.include_router(router)
    return TestClient(app)


def test_get_with_version_sets_quoted_etag() -> None:
    response = _client().get("/resource")
    assert response.status_code == 200
    assert response.headers["etag"] == '"3"'


def test_list_without_top_level_version_has_no_etag() -> None:
    response = _client().get("/list")
    assert response.status_code == 200
    assert "etag" not in response.headers


def test_non_integer_or_bool_version_has_no_etag() -> None:
    app = FastAPI()
    router = APIRouter(route_class=SCMAPIRoute)

    @router.get("/string-version")
    async def string_version() -> dict:
        return {"id": "x", "version": "3"}

    @router.get("/bool-version")
    async def bool_version() -> dict:
        return {"id": "x", "version": True}

    app.include_router(router)
    client = TestClient(app)
    assert "etag" not in client.get("/string-version").headers
    assert "etag" not in client.get("/bool-version").headers


def test_platform_object_stays_unversioned_and_versioned_subclass_declares_version() -> None:
    """R-12 contract truthing: only the narrow subclass declares version; PlatformObject stays shared."""

    assert "version" not in PlatformObject.model_json_schema().get("properties", {})
    versioned = VersionedPlatformObject.model_json_schema()
    assert "version" in versioned.get("properties", {})
    assert versioned["additionalProperties"] is True


def test_versioned_platform_object_get_emits_etag_and_keeps_extra_body_fields() -> None:
    app = FastAPI()
    router = APIRouter(route_class=SCMAPIRoute)

    @router.get("/currencies/{code}", response_model=VersionedPlatformObject)
    async def currency(code: str) -> dict:
        return {"code": code.upper(), "name": "Demo", "version": 4, "extra": "kept"}

    app.include_router(router)
    response = TestClient(app).get("/currencies/zzz")
    assert response.status_code == 200
    assert response.headers["etag"] == '"4"'
    body = response.json()
    assert body["version"] == 4
    assert body["code"] == "ZZZ" and body["extra"] == "kept"
