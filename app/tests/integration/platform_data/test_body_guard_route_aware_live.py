"""BUG-047 live regression: the global empty-body guard is route/schema-aware.

Uses the real ``create_app()`` (so the app-level ``reject_empty_create_body`` dependency runs) with
DB/principal overrides and rollback-isolated tenancy. Covers: job run ``{}`` -> 202 QUEUED with
run_key=Idempotency-Key, demand-plan calculate ``{}`` -> 200, supply-plan run ``{}`` -> 200, prior
BUG-033 optional-body actions, body-less POST/PUT actions, and required-body create/action 422s.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text

from app.api.deps import (
    AuthContext,
    Principal,
    get_current_principal,
    get_db,
    get_request_auth,
    scope_registry,
    token_service,
)
from app.api.main import create_app
from app.core.config import get_settings
from app.core.models import platform as p
from app.core.repositories.api_keys import derive_api_key_pepper
from app.core.security.tenant_context import SYSTEM_TENANT_ID, SYSTEM_TENANT_ID_TEXT
from app.core.security.tokens import ApiKeyHasher
from app.modules.item_master import tables as it

pytestmark = pytest.mark.integration

GUARD_MESSAGE = "request body must contain the required fields"


def _signed_token(
    scopes: frozenset[str] | None = None,
    *,
    identity_id: str = "00000000-0000-4000-8000-000000000001",
    tenant_id: str = "00000000-0000-4000-8000-000000000003",
) -> str:
    """Mint a real signed access token (the empty-body guard validates credentials first)."""
    if scopes is None:
        scopes = frozenset(scope_registry().catalogue.scopes_by_name)
    token, _ = token_service().issue_access_token(
        identity_id=identity_id,
        app_user_id="00000000-0000-4000-8000-000000000002",
        tenant_id=tenant_id,
        token_version=0,
        scopes=scopes,
    )
    return token


def _idem() -> dict[str, str]:
    return {
        "Idempotency-Key": uuid4().hex,
        "Authorization": f"Bearer {_signed_token()}",
        "X-Test-Tenant-Id": "test",
    }


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {_signed_token()}", "X-Test-Tenant-Id": "test"}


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

    async def _override_auth() -> AuthContext:
        # Real signed token is validated by the guard; route auth is pinned to the test principal.
        return AuthContext(
            kind="bearer",
            identity_id=principal.identity_id,
            app_user_id=principal.app_user_id,
            tenant_id=principal.tenant_id,
            token_version=principal.token_version,
            scopes=principal.scopes,
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_request_auth] = _override_auth
    return app


async def _seed_tenant(db_session: Any) -> Any:
    tenant = uuid4()
    await db_session.execute(
        p.tenant.insert().values(
            id=tenant,
            tenant_id=tenant,
            code=f"BG-{tenant.hex[:12]}",
            name="Body Guard Tenant",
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
    await db_session.flush()
    return tenant


async def _seed_job(db_session: Any, tenant: Any, name: str = "reporting.refresh_views") -> Any:
    definition = uuid4()
    await db_session.execute(
        p.job_definition.insert().values(
            id=definition,
            tenant_id=tenant,
            name=name,
            queue="default",
            handler="reporting.refresh_views",
            is_enabled=True,
            version=1,
        )
    )
    await db_session.flush()
    return definition


async def _seed_planning_world(db_session: Any) -> dict[str, Any]:
    tenant = await _seed_tenant(db_session)
    suffix = tenant.hex[:6]
    await db_session.execute(
        p.feature_flag.insert().values(
            id=uuid4(),
            tenant_id=tenant,
            flag_key="replenishment.planning.enabled",
            is_enabled=True,
            source="TEST",
            version=1,
        )
    )
    item_type_id = uuid4()
    await db_session.execute(
        it.item_type_definition.insert().values(
            id=item_type_id, tenant_id=tenant, code=f"INV{suffix}", name="Inventory",
            description=None, can_stock=True, requires_bom=False, requires_numbering=False,
            is_charge_only=False, sort_order=10, is_system=True, version=1,
        )
    )
    uom_type_id = uuid4()
    await db_session.execute(
        it.uom_type.insert().values(
            id=uom_type_id, tenant_id=tenant, name="Quantity", code=f"QTY{suffix}",
            base_uom_id=None, is_active=True, version=1,
        )
    )
    uom_id = uuid4()
    await db_session.execute(
        it.uom.insert().values(
            id=uom_id, tenant_id=tenant, uom_type_id=uom_type_id, code=f"EA{suffix}",
            name="Each", conversion_factor=Decimal("1"), is_base=True, rounding_precision=4,
            is_active=True, version=1,
        )
    )
    category_id = uuid4()
    await db_session.execute(
        it.item_category.insert().values(
            id=category_id, tenant_id=tenant, name="Guard Category", parent_id=None,
            code=f"GCAT{suffix}", is_active=True, sort_order=100, version=1,
        )
    )
    item_id = uuid4()
    await db_session.execute(
        it.item.insert().values(
            id=item_id, tenant_id=tenant, item_number=f"BG-ITEM-{suffix}", display_name="Guard Item",
            description=None, item_type_id=item_type_id, is_active=True, matrix_parent_id=None,
            base_uom_id=uom_id, units_type_id=uom_type_id, item_category_id=category_id,
            upc_code=None, external_ref=None, created_from="MANUAL", version=1,
        )
    )
    await db_session.execute(
        it.item_inventory.insert().values(
            tenant_id=tenant, item_id=item_id, costing_method="AVERAGE",
            costing_method_locked=True, initial_cost=Decimal("4"), allow_negative_inventory=True,
            reorder_point=Decimal("10"), preferred_stock_level=Decimal("50"),
            safety_stock=Decimal("5"), lead_time_days=7, version=1,
        )
    )
    location_id = uuid4()
    await db_session.execute(
        text(
            "INSERT INTO traceability.location (id, tenant_id, code, name, location_type, timezone, "
            "is_unallocated, is_inactive, created_at, updated_at, version) "
            "VALUES (:id, :tenant, :code, :name, 'WAREHOUSE', 'UTC', false, false, now(), now(), 1)"
        ),
        {"id": location_id, "tenant": tenant, "code": f"BG-LOC-{suffix}", "name": "Guard Loc"},
    )
    status_id = uuid4()
    await db_session.execute(
        text(
            "INSERT INTO traceability.inventory_status (id, tenant_id, code, name, "
            "is_available_for_allocation, is_committable, is_sellable, is_consigned, is_default, "
            "is_system, is_active, created_at, updated_at, version) "
            "VALUES (:id, :tenant, :code, :name, true, true, true, false, true, true, true, now(), now(), 1)"
        ),
        {"id": status_id, "tenant": tenant, "code": f"BG-ST-{suffix}", "name": "Guard Status"},
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_balance "
            "(id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, "
            "qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base, "
            "last_ledger_sequence, created_at, updated_at, version) "
            "VALUES (gen_random_uuid(), :tenant, :item, :location, :status, 'OWNED', 'ON_HAND', "
            "10, 0, 0, 0, 40, 1, now(), now(), 1)"
        ),
        {"tenant": tenant, "item": item_id, "location": location_id, "status": status_id},
    )
    await db_session.flush()
    return {"tenant": tenant, "item": item_id, "location": location_id}


def _is_guard_rejection(response: Any) -> bool:
    if response.status_code != 422:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return body.get("code") == "HTTP_ERROR" and body.get("message") == GUARD_MESSAGE


async def test_job_run_empty_object_is_202_queued_with_idempotency_run_key(
    db_session: Any, admin_scopes: frozenset[str]
) -> None:
    tenant = await _seed_tenant(db_session)
    await _seed_job(db_session, tenant)
    app = _app_for(db_session, _principal(tenant, admin_scopes))
    key = f"jobrun-{uuid4().hex}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post(
            "/api/v1/admin/jobs/reporting.refresh_views/run",
            json={},
            headers={"Idempotency-Key": key, **_auth()},
        )
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["status"] == "QUEUED"
        assert body["run"]["status"] == "QUEUED"
        assert body["run"]["run_key"] == key
        assert body["run"]["job_name"] == "reporting.refresh_views"
        row = (
            await db_session.execute(
                select(p.job_run).where(p.job_run.c.tenant_id == tenant, p.job_run.c.run_key == key)
            )
        ).mappings().one()
        assert row["status"] == "QUEUED"
        assert row["started_at"] is None

        # Explicit body remains supported (control).
        explicit_key = f"jobrun-explicit-{uuid4().hex}"
        explicit = await client.post(
            "/api/v1/admin/jobs/reporting.refresh_views/run",
            json={"run_key": explicit_key},
            headers={"Idempotency-Key": uuid4().hex, **_auth()},
        )
        assert explicit.status_code == 202, explicit.text
        assert explicit.json()["run"]["run_key"] == explicit_key


async def test_demand_plan_calculate_and_supply_plan_run_accept_empty_object(
    db_session: Any, admin_scopes: frozenset[str]
) -> None:
    world = await _seed_planning_world(db_session)
    tenant = world["tenant"]
    app = _app_for(db_session, _principal(tenant, admin_scopes))
    scope = {"items": [str(world["item"])], "locations": [str(world["location"])]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        demand = await client.post(
            "/api/v1/demand-plans",
            json={
                "method": "MOVING_AVERAGE",
                "horizon_start": "2026-10-01",
                "horizon_end": "2026-12-31",
                "bucket_granularity": "WEEK",
                "scope": scope,
            },
            headers=_idem(),
        )
        assert demand.status_code == 201, demand.text
        plan_id = demand.json()["id"]
        calculated = await client.post(
            f"/api/v1/demand-plans/{plan_id}/calculate", json={}, headers=_idem()
        )
        assert calculated.status_code == 200, calculated.text
        assert calculated.json()["status"] == "CALCULATED"

        rule = await client.post(
            "/api/v1/planning-rules",
            json={
                "code": f"MRP-{uuid4().hex[:6]}",
                "name": "Guard rule",
                "engine": "MRP",
                "allowed_supply_types": ["PURCHASE"],
                "lot_sizing": "LOT_FOR_LOT",
                "time_fence_days": 0,
                "scopes": [
                    {"scope_type": "LOCATION", "scope_id": str(world["location"]), "include_descendants": False}
                ],
            },
            headers=_idem(),
        )
        assert rule.status_code == 201, rule.text
        supply = await client.post(
            "/api/v1/supply-plans",
            json={
                "planning_rule_id": rule.json()["id"],
                "horizon_start": "2026-10-01",
                "horizon_end": "2026-12-31",
                "scope": scope,
                "as_of": "2026-10-01",
                "bucket_granularity": "WEEK",
            },
            headers=_idem(),
        )
        assert supply.status_code == 201, supply.text
        supply_id = supply.json()["id"]
        ran = await client.post(f"/api/v1/supply-plans/{supply_id}/run", json={}, headers=_idem())
        assert ran.status_code == 200, ran.text
        assert ran.json()["status"] == "CALCULATED"


async def test_body_less_actions_and_bug033_optional_bodies_pass_guard(
    db_session: Any, admin_scopes: frozenset[str]
) -> None:
    tenant = await _seed_tenant(db_session)
    app = _app_for(db_session, _principal(tenant, admin_scopes))
    unknown = str(uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        # BUG-033 allow-listed optional-body actions still pass the guard and reach the handler
        # (domain-disabled 409 / unknown-resource 404, never the old guard 422).
        for method, path in [
            ("POST", f"/api/v1/shipments/{unknown}/ready"),
            ("PATCH", f"/api/v1/wms/device-sessions/{unknown}/heartbeat"),
            ("POST", f"/api/v1/wms/device-sessions/{unknown}/end"),
            ("POST", f"/api/v1/special-order-links/{unknown}/fulfil"),
        ]:
            response = await client.request(method, path, json={}, headers=_idem())
            assert not _is_guard_rejection(response), (method, path, response.status_code, response.text)
            assert response.status_code in {200, 404, 409}, (method, path, response.text)

        # No requestBody at all: body-less POST/PUT actions reach the handler instead of 422 guard.
        body_less = [
            ("POST", f"/api/v1/work-orders/{unknown}/firm", 404),
            ("POST", f"/api/v1/ecos/{unknown}/implement", 404),
            ("POST", f"/api/v1/rfqs/{unknown}/open", 404),
            ("POST", f"/api/v1/manufacturing/compat/rule-sets/{unknown}/retire", 404),
            ("POST", f"/api/v1/imports/{unknown}/validate", 404),
            ("POST", f"/api/v1/imports/{unknown}/retry", 404),
            ("POST", f"/api/v1/inventory-statuses/{unknown}/set-default", 409),
            ("PUT", f"/api/v1/warehouses/{unknown}/system-rules/ABC", 409),
            ("POST", "/api/v1/consignment/guards/validate", 200),
            ("POST", "/api/v1/consignment/disable", 200),
            ("POST", "/api/v1/costs/reconcile", 200),
        ]
        for method, path, expected_status in body_less:
            response = await client.request(method, path, json={}, headers=_idem())
            assert not _is_guard_rejection(response), (method, path, response.status_code, response.text)
            assert response.status_code == expected_status, (method, path, response.text)


async def test_required_body_creates_and_actions_still_reject_empty_object(
    db_session: Any, admin_scopes: frozenset[str]
) -> None:
    tenant = await _seed_tenant(db_session)
    app = _app_for(db_session, _principal(tenant, admin_scopes))
    unknown = str(uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        for method, path in [
            ("POST", "/api/v1/locations"),
            ("POST", "/api/v1/inventory-adjustments"),
            ("POST", "/api/v1/cost-categories"),
            ("POST", "/api/v1/inventory-counts"),
            ("POST", f"/api/v1/quality/inspection-triggers/{unknown}/reset-counter"),
        ]:
            response = await client.request(method, path, json={}, headers=_idem())
            assert response.status_code == 422, (method, path, response.text)
            body = response.json()
            assert body["code"] == "HTTP_ERROR", (method, path, body)
            assert body["message"] == GUARD_MESSAGE, (method, path, body)


async def test_guard_ordering_live_invalid_token_401_and_scope_denied_403() -> None:
    """Ordering hardening (T95), real app without auth overrides: an invalid/missing token + ``{}``
    returns baseline 401, a valid token lacking the route's capability scope returns 403, and only an
    authenticated+authorised caller gets the guard's 422. No request is admitted without auth."""
    app = create_app()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for headers in (
            {"Authorization": "Bearer invalid-token", "Idempotency-Key": uuid4().hex},
            {"Authorization": "Bearer ", "Idempotency-Key": uuid4().hex},
            {"Idempotency-Key": uuid4().hex},
        ):
            denied = await client.post("/api/v1/inventory-adjustments", json={}, headers=headers)
            assert denied.status_code == 401, denied.text
            assert denied.json()["code"] == "TOKEN_INVALID", denied.text

        no_scope_token = _signed_token(frozenset())
        forbidden = await client.post(
            "/api/v1/inventory-adjustments",
            json={},
            headers={"Authorization": f"Bearer {no_scope_token}", "Idempotency-Key": uuid4().hex},
        )
        assert forbidden.status_code == 403, forbidden.text
        assert forbidden.json()["code"] == "FORBIDDEN_SCOPE", forbidden.text

        scoped_token = _signed_token(frozenset({"inventory.adjustment.create"}))
        guarded = await client.post(
            "/api/v1/inventory-adjustments",
            json={},
            headers={"Authorization": f"Bearer {scoped_token}", "Idempotency-Key": uuid4().hex},
        )
        assert guarded.status_code == 422, guarded.text
        assert guarded.json()["code"] == "HTTP_ERROR", guarded.text
        assert guarded.json()["message"] == GUARD_MESSAGE, guarded.text


async def test_platform_admin_ordering_live_403_and_guard_422(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: ``_platform_admin_principal`` is mirrored for ordering. Real app + signed JWTs + real DB
    lookup: non-SYSTEM tenant or non-admin SYSTEM tenant `{}` gets route auth's 403
    FORBIDDEN_PLATFORM_ADMIN (never guard 422); a SYSTEM-tenant platform admin still gets the guard's
    422. No request is admitted."""
    from app.api import deps

    system = await db_session.execute(select(p.tenant.c.id).where(p.tenant.c.id == SYSTEM_TENANT_ID))
    if system.scalar_one_or_none() is None:
        await db_session.execute(
            p.tenant.insert().values(
                id=SYSTEM_TENANT_ID,
                tenant_id=SYSTEM_TENANT_ID,
                code="SYSTEM",
                name="System",
                base_currency_code="USD",
                timezone="UTC",
                status="ACTIVE",
                negative_inventory_policy="BLOCK",
                rounding_mode="PER_MOVEMENT",
                retention_ledger_years=7,
                settings={},
                version=1,
            )
        )
    admin_identity, non_admin_identity = uuid4(), uuid4()
    for identity_id, is_admin in ((admin_identity, True), (non_admin_identity, False)):
        await db_session.execute(
            p.user_identity.insert().values(
                id=identity_id,
                email=f"guard-{identity_id}@example.test",
                display_name="Guard",
                mfa_enabled=False,
                is_platform_admin=is_admin,
                status="ACTIVE",
            )
        )
    await db_session.flush()

    # The guard's platform-admin lookup runs in its own lookup scope; point it at the rollback session.
    @asynccontextmanager
    async def _lookup_scope() -> AsyncIterator[Any]:
        yield db_session

    monkeypatch.setattr(deps, "session_scope", _lookup_scope)
    app = create_app()

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    all_scopes = frozenset(scope_registry().catalogue.scopes_by_name)
    non_system_token = _signed_token(all_scopes)
    non_admin_token = _signed_token(
        all_scopes, identity_id=str(non_admin_identity), tenant_id=SYSTEM_TENANT_ID_TEXT
    )
    admin_token = _signed_token(
        all_scopes, identity_id=str(admin_identity), tenant_id=SYSTEM_TENANT_ID_TEXT
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for token, method, path in (
            (non_system_token, "POST", "/api/v1/platform/tenants"),
            (non_admin_token, "POST", "/api/v1/platform/tenants"),
            (non_admin_token, "PATCH", f"/api/v1/platform/tenants/{uuid4()}"),
        ):
            forbidden = await client.request(
                method,
                path,
                json={},
                headers={"Authorization": f"Bearer {token}", "Idempotency-Key": uuid4().hex},
            )
            assert forbidden.status_code == 403, (method, path, forbidden.text)
            assert forbidden.json()["code"] == "FORBIDDEN_PLATFORM_ADMIN", forbidden.text

        guarded = await client.post(
            "/api/v1/platform/tenants",
            json={},
            headers={"Authorization": f"Bearer {admin_token}", "Idempotency-Key": uuid4().hex},
        )
        assert guarded.status_code == 422, guarded.text
        assert guarded.json()["code"] == "HTTP_ERROR", guarded.text
        assert guarded.json()["message"] == GUARD_MESSAGE, guarded.text


async def test_account_creation_authority_on_live_missing_super_token_401_and_guard_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordering hardening with ``ACCOUNT_CREATION_SUPER_ADMIN_ONLY=true``: a valid all-scope JWT on
    a guarded create route with ``{}`` gets route auth's 401 SUPER_ADMIN_TOKEN_INVALID when the
    super-admin token is missing, and the guard's 422 only when both credentials are supplied."""
    from app.api import deps

    token = "live-super-admin-token-" + uuid4().hex + uuid4().hex
    monkeypatch.setenv("SUPER_ADMIN_TOKEN", token)
    monkeypatch.setenv("ACCOUNT_CREATION_SUPER_ADMIN_ONLY", "true")
    get_settings.cache_clear()
    deps._settings.cache_clear()
    try:
        app = create_app()
        all_scopes = frozenset(scope_registry().catalogue.scopes_by_name)
        jwt_token = _signed_token(all_scopes)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            missing = await client.post(
                "/api/v1/admin/users",
                json={},
                headers={"Authorization": f"Bearer {jwt_token}", "Idempotency-Key": uuid4().hex},
            )
            assert missing.status_code == 401, missing.text
            assert missing.json()["code"] == "SUPER_ADMIN_TOKEN_INVALID", missing.text

            with_token = await client.post(
                "/api/v1/admin/users",
                json={},
                headers={
                    "Authorization": f"Bearer {jwt_token}",
                    "X-Super-Admin-Token": token,
                    "Idempotency-Key": uuid4().hex,
                },
            )
            assert with_token.status_code == 422, with_token.text
            assert with_token.json()["code"] == "HTTP_ERROR", with_token.text
            assert with_token.json()["message"] == GUARD_MESSAGE, with_token.text
    finally:
        get_settings.cache_clear()
        deps._settings.cache_clear()


async def test_api_key_guard_ordering_live_invalid_401_insufficient_403_and_scoped_422(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3.3 live API-key ordering: real DB key lookup (prefix/hash) + real app dependency chain."""
    from app.api import deps

    tenant = await _seed_tenant(db_session)
    hasher = ApiKeyHasher(derive_api_key_pepper(deps._settings().jwt_secret))
    keys: dict[str, str] = {}
    for name, scopes in (
        ("guard-read", ["items.read"]),
        ("guard-adjust", ["inventory.adjustment.create"]),
    ):
        material = hasher.generate()
        await db_session.execute(
            p.api_key.insert().values(
                id=uuid4(),
                tenant_id=tenant,
                name=name,
                key_prefix=material.key_prefix,
                secret_hash=material.secret_hash,
                scopes=scopes,
            )
        )
        keys[name] = material.full_key
    await db_session.flush()

    @asynccontextmanager
    async def _lookup_scope() -> AsyncIterator[Any]:
        yield db_session

    monkeypatch.setattr(deps, "session_scope", _lookup_scope)
    app = create_app()

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        invalid = await client.post(
            "/api/v1/inventory-adjustments",
            json={},
            headers={"X-API-Key": "invalid-key-value", "Idempotency-Key": uuid4().hex},
        )
        assert invalid.status_code == 401, invalid.text
        assert invalid.json()["code"] == "TOKEN_INVALID", invalid.text

        insufficient = await client.post(
            "/api/v1/inventory-adjustments",
            json={},
            headers={"X-API-Key": keys["guard-read"], "Idempotency-Key": uuid4().hex},
        )
        assert insufficient.status_code == 403, insufficient.text
        assert insufficient.json()["code"] == "FORBIDDEN_SCOPE", insufficient.text
        assert "inventory.adjustment.create" in insufficient.json()["message"], insufficient.text

        guarded = await client.post(
            "/api/v1/inventory-adjustments",
            json={},
            headers={"X-API-Key": keys["guard-adjust"], "Idempotency-Key": uuid4().hex},
        )
        assert guarded.status_code == 422, guarded.text
        assert guarded.json()["code"] == "HTTP_ERROR", guarded.text
        assert guarded.json()["message"] == GUARD_MESSAGE, guarded.text
