"""BUG-036: central mapping of DB constraint/DataError failures to 409/422 problem+json."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import DataError, IntegrityError

from app.api.errors import install_error_handlers

pytestmark = pytest.mark.asyncio


class _Orig(Exception):
    def __init__(self, sqlstate: str, constraint_name: str | None = None) -> None:
        super().__init__("db error")
        self.sqlstate = sqlstate
        self.constraint_name = constraint_name


def _app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/unique-vendor")
    async def unique_vendor() -> dict[str, str]:
        raise IntegrityError("INSERT", {}, _Orig("23505", "uq_vendor_name"))

    @app.get("/unique-other")
    async def unique_other() -> dict[str, str]:
        raise IntegrityError("INSERT", {}, _Orig("23505", "uq_planning_rule_code"))

    @app.get("/fk")
    async def fk() -> dict[str, str]:
        raise IntegrityError("INSERT", {}, _Orig("23503", "fk_bom_component_item"))

    @app.get("/check")
    async def check() -> dict[str, str]:
        raise IntegrityError("INSERT", {}, _Orig("23514", "ck_bom_component_qty"))

    @app.get("/not-null")
    async def not_null() -> dict[str, str]:
        raise IntegrityError("INSERT", {}, _Orig("23502", "code"))

    @app.get("/data")
    async def data() -> dict[str, str]:
        raise DataError("SELECT", {}, _Orig("22P02"))

    return app


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        ("/unique-vendor", 409, "DUPLICATE_DOCUMENT"),
        ("/unique-other", 409, "CONFLICT"),
        ("/fk", 422, "VALIDATION_FAILED"),
        ("/check", 422, "VALIDATION_FAILED"),
        ("/not-null", 422, "VALIDATION_FAILED"),
        ("/data", 422, "VALIDATION_FAILED"),
    ],
)
async def test_db_failures_map_to_problem_4xx_without_leaking_constraints(
    path: str, status: int, code: str
) -> None:
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(path)
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == code
    assert body["status"] == status
    # Constraint names / raw DB text are never echoed to the caller.
    text = response.text
    for leaked in ("uq_vendor_name", "uq_planning_rule_code", "fk_bom_component_item", "ck_bom_component_qty"):
        assert leaked not in text
