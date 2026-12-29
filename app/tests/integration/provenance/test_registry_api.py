"""P4-3b registry read API: ``GET /api/v1/source-document-types`` (+ detail).

Real FastAPI app over the shared rollback-isolated ``db_session`` fixture. Verifies the read-only
global source-document registry surface (D-09): scope enforcement (``platform.reference.read``),
the 35 seeded active codes, domain/active filters, detail lookup, 422 invalid domain, 404 unknown
code, and global/tenant-independent visibility (no RLS on the registry).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, text

from app.api.deps import get_db, token_service
from app.api.main import create_app
from app.core.models import platform as p

pytestmark = pytest.mark.integration

REFERENCE_SCOPE = "platform.reference.read"
DOCUMENTLINK_SCOPE = "platform.documentlink.read"


def _bearer(*, tenant_id: UUID, scopes: frozenset[str]) -> dict[str, str]:
    token, _claims = token_service().issue_access_token(
        identity_id=str(uuid4()),
        app_user_id=str(uuid4()),
        tenant_id=str(tenant_id),
        token_version=0,
        scopes=scopes,
    )
    return {"Authorization": f"Bearer {token}"}


async def _seed_tenant(session: Any, *, code: str) -> UUID:
    tenant_id = uuid4()
    await session.execute(
        insert(p.tenant).values(
            id=tenant_id,
            tenant_id=tenant_id,
            code=code,
            name=f"{code} Inc",
            base_currency_code="USD",
            timezone="UTC",
            status="ACTIVE",
        )
    )
    return tenant_id


@pytest.fixture()
async def registry_app(db_session: Any) -> Any:
    app = create_app()

    async def _override_db() -> Any:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return app


@pytest.fixture()
async def registry_client(registry_app: Any, requires_db: Any) -> Any:
    async with AsyncClient(transport=ASGITransport(app=registry_app), base_url="http://testserver") as client:
        yield client


async def test_list_registry_returns_35_active_codes_for_reference_reader(
    registry_client: Any, db_session: Any
) -> None:
    tenant_id = await _seed_tenant(db_session, code=f"REF-{uuid4().hex[:6]}")
    headers = _bearer(tenant_id=tenant_id, scopes=frozenset({REFERENCE_SCOPE}))

    response = await registry_client.get("/api/v1/source-document-types", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 35 and len(body["items"]) == 35
    assert all(set(item) == {"code", "label", "domain", "description", "is_active"} for item in body["items"])
    assert all(item["is_active"] is True for item in body["items"])
    codes = [item["code"] for item in body["items"]]
    assert codes == sorted(codes, key=lambda code: (body["items"][codes.index(code)]["domain"], code))
    assert len(set(codes)) == 35
    assert {"quality.inspection", "WMS_SHIPMENT", "TRANSFER_ORDER", "SALES_ORDER", "LANDED_COST_REVERSAL"} <= set(codes)
    assert "IMPORT" not in codes and "STANDARD" not in codes
    quality = next(item for item in body["items"] if item["code"] == "quality.inspection")
    assert quality["domain"] == "QUALITY" and quality["label"] and quality["description"]

    # No token / wrong scope: deny-by-default; document-link read scope is not enough.
    assert (await registry_client.get("/api/v1/source-document-types")).status_code == 401
    link_headers = _bearer(tenant_id=tenant_id, scopes=frozenset({DOCUMENTLINK_SCOPE}))
    denied = await registry_client.get("/api/v1/source-document-types", headers=link_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["details"][0]["required_scope"] == REFERENCE_SCOPE


async def test_registry_domain_filter_and_invalid_domain(registry_client: Any, db_session: Any) -> None:
    tenant_id = await _seed_tenant(db_session, code=f"REF-{uuid4().hex[:6]}")
    headers = _bearer(tenant_id=tenant_id, scopes=frozenset({REFERENCE_SCOPE}))

    quality = await registry_client.get("/api/v1/source-document-types", params={"domain": "QUALITY"}, headers=headers)
    assert quality.status_code == 200, quality.text
    assert [item["code"] for item in quality.json()["items"]] == ["quality.inspection"]

    wms = await registry_client.get("/api/v1/source-document-types", params={"domain": "WMS"}, headers=headers)
    assert wms.status_code == 200, wms.text
    wms_codes = {item["code"] for item in wms.json()["items"]}
    assert wms_codes == {
        "WMS_INVENTORY_CREATE",
        "WMS_PUTAWAY_TASK",
        "WMS_PICK_TASK",
        "WMS_SHIPMENT",
        "WMS_REPLENISHMENT_TASK",
        "WMS_STATUS_CHANGE_TASK",
    }
    assert all(item["domain"] == "WMS" for item in wms.json()["items"])

    invalid = await registry_client.get(
        "/api/v1/source-document-types", params={"domain": "NOT_A_DOMAIN"}, headers=headers
    )
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["code"] == "VALIDATION_ERROR"
    assert "domain" in invalid.text


async def test_registry_detail_unknown_and_inactive_retirement(
    registry_client: Any, db_session: Any
) -> None:
    tenant_id = await _seed_tenant(db_session, code=f"REF-{uuid4().hex[:6]}")
    headers = _bearer(tenant_id=tenant_id, scopes=frozenset({REFERENCE_SCOPE}))

    detail = await registry_client.get("/api/v1/source-document-types/quality.inspection", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["code"] == "quality.inspection"
    assert detail.json()["domain"] == "QUALITY" and detail.json()["is_active"] is True

    missing = await registry_client.get("/api/v1/source-document-types/NOT_REGISTERED", headers=headers)
    assert missing.status_code == 404, missing.text
    assert missing.json()["code"] == "SOURCE_DOCUMENT_TYPE_NOT_FOUND"

    # Retiring a code hides it from the default list but historical rows/detail remain readable.
    await db_session.execute(
        text("UPDATE platform.source_document_type SET is_active = false WHERE code = 'SALES_ORDER'")
    )
    active = await registry_client.get("/api/v1/source-document-types", headers=headers)
    assert active.status_code == 200 and active.json()["count"] == 34
    assert "SALES_ORDER" not in {item["code"] for item in active.json()["items"]}
    all_rows = await registry_client.get(
        "/api/v1/source-document-types", params={"include_inactive": True}, headers=headers
    )
    assert all_rows.status_code == 200 and all_rows.json()["count"] == 35
    retired = next(item for item in all_rows.json()["items"] if item["code"] == "SALES_ORDER")
    assert retired["is_active"] is False
    retired_detail = await registry_client.get("/api/v1/source-document-types/SALES_ORDER", headers=headers)
    assert retired_detail.status_code == 200 and retired_detail.json()["is_active"] is False


async def test_registry_is_global_across_tenants_and_ignores_tenant_id(
    registry_client: Any, db_session: Any
) -> None:
    tenant_a = await _seed_tenant(db_session, code=f"REFA-{uuid4().hex[:5]}")
    tenant_b = await _seed_tenant(db_session, code=f"REFB-{uuid4().hex[:5]}")
    a = await registry_client.get(
        "/api/v1/source-document-types", headers=_bearer(tenant_id=tenant_a, scopes=frozenset({REFERENCE_SCOPE}))
    )
    b = await registry_client.get(
        "/api/v1/source-document-types", headers=_bearer(tenant_id=tenant_b, scopes=frozenset({REFERENCE_SCOPE}))
    )
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json()
    # The registry has no tenant_id column/RLS: it is system reference data like currencies.
    rls = (
        await db_session.execute(
            text("SELECT count(*) FROM pg_policies WHERE schemaname='platform' AND tablename='source_document_type'")
        )
    ).scalar_one()
    assert int(rls) == 0
