"""BUG-047 live regression: the global empty-body guard is route/schema-aware.

Uses the real ``create_app()`` (so the app-level ``reject_empty_create_body`` dependency runs) with
DB/principal overrides and rollback-isolated tenancy. Covers: job run ``{}`` -> 202 QUEUED with
run_key=Idempotency-Key, demand-plan calculate ``{}`` -> 200, supply-plan run ``{}`` -> 200, prior
BUG-033 optional-body actions, body-less POST/PUT actions, and required-body create/action 422s.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text

from app.api.deps import Principal, get_current_principal, get_db
from app.api.main import create_app
from app.core.models import platform as p
from app.modules.item_master import tables as it

pytestmark = pytest.mark.integration

GUARD_MESSAGE = "request body must contain the required fields"


def _idem() -> dict[str, str]:
    return {
        "Idempotency-Key": uuid4().hex,
        "Authorization": "Bearer test-token",
        "X-Test-Tenant-Id": "test",
    }


def _auth() -> dict[str, str]:
    return {"Authorization": "Bearer test-token", "X-Test-Tenant-Id": "test"}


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
