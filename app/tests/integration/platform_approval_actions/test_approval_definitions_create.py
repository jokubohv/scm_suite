"""BUG-004 regression: POST /api/v1/admin/approval-definitions creates definitions (no 500)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api.deps import Principal, get_current_principal, get_db
from app.api.errors import install_error_handlers
from app.api.routers.platform import approvals as approvals_router
from app.core.models import platform as p

pytestmark = pytest.mark.integration

TENANT_ID = UUID("a1000000-0000-7000-8000-000000000001")
SCOPES = frozenset({"platform.approval.definition.manage", "platform.approval.act"})
DEFINITIONS = "/api/v1/admin/approval-definitions"


@pytest.fixture()
async def api(db_session: Any) -> AsyncIterator[httpx.AsyncClient]:
    await db_session.execute(
        p.tenant.insert().values(
            id=TENANT_ID, tenant_id=TENANT_ID, code="APDEF", name="Approval Def Co",
            base_currency_code="USD", timezone="UTC", status="ACTIVE",
            negative_inventory_policy="BLOCK", rounding_mode="PER_MOVEMENT",
        )
    )
    principal = Principal(
        identity_id=str(uuid4()), app_user_id=str(uuid4()), tenant_id=str(TENANT_ID),
        token_version=0, scopes=SCOPES,
    )
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(approvals_router.router)

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def test_create_scoped_and_minimal_approval_definitions(api: httpx.AsyncClient, db_session: Any) -> None:
    scoped = await api.post(
        DEFINITIONS,
        json={
            "document_type": "PURCHASE_ORDER",
            "name": "Large PO approval",
            "condition": {"amount": {"gte": 500000}},
            "steps": [{"step": 1, "name": "Admin", "mode": "SEQUENTIAL", "roles": ["admin"]}],
            "priority": 10,
            "is_enabled": True,
        },
    )
    assert scoped.status_code == 201, scoped.text
    definition = scoped.json()["definition"]
    assert definition["id"]
    assert definition["document_type"] == "PURCHASE_ORDER"
    assert definition["condition"] == {"amount": {"gte": 500000}}
    assert definition["steps"][0]["roles"] == ["admin"]
    assert definition["is_enabled"] is True
    assert definition["priority"] == 10
    row = (
        await db_session.execute(
            select(p.approval_definition).where(
                p.approval_definition.c.tenant_id == TENANT_ID,
                p.approval_definition.c.id == UUID(definition["id"]),
            )
        )
    ).mappings().one()
    assert row["name"] == "Large PO approval"
    assert row["condition"] == {"amount": {"gte": 500000}}

    # Minimal payload: condition defaults to {} (NOT NULL), steps default to [].
    minimal = await api.post(DEFINITIONS, json={"document_type": "VENDOR_BILL", "name": "Bill approval"})
    assert minimal.status_code == 201, minimal.text
    assert minimal.json()["definition"]["condition"] == {}
    assert minimal.json()["definition"]["steps"] == []
    assert minimal.json()["definition"]["is_enabled"] is True
    bill_rows = (
        await db_session.execute(
            select(p.approval_definition.c.id).where(
                p.approval_definition.c.tenant_id == TENANT_ID,
                p.approval_definition.c.name == "Bill approval",
            )
        )
    ).all()
    assert len(bill_rows) == 1

    listed = await api.get(DEFINITIONS, params={"document_type": "PURCHASE_ORDER"})
    assert listed.status_code == 200
    assert [item["name"] for item in listed.json()["items"]] == ["Large PO approval"]

    # m9 / RULE-PLAT-01: creating a definition writes an audit_event row for the actor.
    audits = (
        await db_session.execute(
            select(p.audit_event).where(
                p.audit_event.c.tenant_id == TENANT_ID,
                p.audit_event.c.resource_type == "approval_definition",
                p.audit_event.c.resource_id == str(definition["id"]),
            )
        )
    ).mappings().all()
    assert len(audits) == 1
    assert audits[0]["action"] == "approval_definition.created"
    assert audits[0]["actor_id"] is not None
    assert audits[0]["diff"]["document_type"] == "PURCHASE_ORDER"

    # Duplicate (tenant, document_type, name) is a 409 conflict, never a 500. (This aborts the
    # shared test session transaction, so DB read-backs above happen before it.)
    duplicate = await api.post(DEFINITIONS, json={"document_type": "VENDOR_BILL", "name": "Bill approval"})
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "CONFLICT"
