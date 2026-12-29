"""BUG-021 regression: warehouse_operator template can create locations/zones/bins via FS-03 routes."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from app.api.deps import Principal, get_current_principal
from app.tests.integration.traceability.registry.conftest import (
    TENANT_ID,
    create_bin,
    create_location,
    create_zone,
)
from app.tests.utils.factories import scopes_for_role

pytestmark = pytest.mark.integration


async def test_warehouse_operator_can_create_location_zone_and_bin(traceability_app, seeded) -> None:
    principal = Principal(
        identity_id=str(uuid4()), app_user_id=str(uuid4()), tenant_id=str(TENANT_ID),
        token_version=0, scopes=scopes_for_role("warehouse_operator"),
    )
    traceability_app.dependency_overrides[get_current_principal] = lambda: principal
    transport = httpx.ASGITransport(app=traceability_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        location = await create_location(client, code="OPS-WH", bins=True, statuses=True)
        assert location["code"] == "OPS-WH"
        zone = await create_zone(client, location_id=location["id"], code="OPS-Z1")
        assert zone["location_id"] == location["id"]
        bin_row = await create_bin(client, location_id=location["id"], zone_id=zone["id"], code="OPS-B1")
        assert bin_row["code"] == "OPS-B1"
        assert bin_row["location_id"] == location["id"]

        # Read-back through the API confirms the registry rows exist.
        listed = await client.get("/api/v1/bins", params={"location_id": location["id"]})
        assert listed.status_code == 200, listed.text
        assert [row["id"] for row in listed.json()["items"]] == [bin_row["id"]]


async def test_traceability_audit_event_persists_request_and_trace_correlation(
    traceability_app, seeded, db_session
) -> None:
    """BUG-035 / m1: traceability audit writer persists request_id + trace_id from the request context."""
    from app.core.context import RequestContext, reset_request_context, set_request_context

    principal = Principal(
        identity_id=str(uuid4()), app_user_id=str(uuid4()), tenant_id=str(TENANT_ID),
        token_version=0, scopes=scopes_for_role("warehouse_operator"),
    )
    traceability_app.dependency_overrides[get_current_principal] = lambda: principal
    request_id = f"req-trace-{uuid4().hex[:10]}"
    trace_id = uuid4().hex
    token = set_request_context(RequestContext(correlation_id=request_id, trace_id=trace_id))
    try:
        transport = httpx.ASGITransport(app=traceability_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            location = await create_location(client, code="CORR-WH", bins=True, statuses=True)
    finally:
        reset_request_context(token)
    rows = (
        await db_session.execute(
            text(
                "SELECT request_id, trace_id FROM platform.audit_event "
                "WHERE tenant_id = :t AND action = 'traceability.location.created' AND resource_id = :rid"
            ),
            {"t": TENANT_ID, "rid": location["id"]},
        )
    ).mappings().all()
    assert len(rows) == 1
    assert rows[0]["request_id"] == request_id
    assert rows[0]["trace_id"] == trace_id
