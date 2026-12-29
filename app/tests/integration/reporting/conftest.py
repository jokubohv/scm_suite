"""FS-15 reporting API integration fixtures: live DB session + mounted reporting router (graceful skip)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest

from app.api.deps import Principal, get_current_principal, get_db
from app.api.errors import install_error_handlers
from app.api.routers.reporting.router import router

READ_SCOPES = frozenset({"reporting.read", "reporting.cost.view", "reporting.export"})
TENANT_ID = "00000000-0000-0000-0000-000000000000"


def _principal(*, tenant_id: str, app_user_id: str | None = None,
               scopes: frozenset[str] = READ_SCOPES) -> Principal:
    return Principal(identity_id=str(UUID(int=1)), app_user_id=app_user_id, tenant_id=tenant_id,
                     token_version=0, scopes=scopes)


async def _reporting_ready(db_session: Any) -> bool:
    from sqlalchemy import text

    return bool(await db_session.scalar(text("SELECT to_regclass('reporting.v_stock_ledger') IS NOT NULL")))


@asynccontextmanager
async def _open_client(db_session: Any, principal: Principal) -> AsyncIterator[Any]:
    import httpx
    from fastapi import FastAPI

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(router)

    async def _get_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture()
def reporting_principal() -> Principal:
    return _principal(tenant_id=TENANT_ID)


@pytest.fixture()
async def reporting_client(db_session: Any, reporting_principal: Principal) -> AsyncIterator[Any]:
    if not await _reporting_ready(db_session):
        pytest.skip("reporting views not applied yet")
    async with _open_client(db_session, reporting_principal) as client:
        yield client


@pytest.fixture()
def reporting_client_for(db_session: Any) -> Callable[..., Any]:
    """Factory for a reporting API client bound to an arbitrary principal/tenant/scope set.

    Usage::

        async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client: ...

    Lets the D-13 Stock Ledger / period-summary tests exercise their own seeded tenant and the
    ``reporting.cost.view`` / data-scope checks without touching the fixed zero-tenant fixture.
    """

    @asynccontextmanager
    async def _factory(*, tenant_id: str, app_user_id: str | None = None,
                       scopes: frozenset[str] = READ_SCOPES) -> AsyncIterator[Any]:
        if not await _reporting_ready(db_session):
            pytest.skip("reporting views not applied yet")
        principal = _principal(tenant_id=tenant_id, app_user_id=app_user_id, scopes=scopes)
        async with _open_client(db_session, principal) as client:
            yield client

    return _factory
