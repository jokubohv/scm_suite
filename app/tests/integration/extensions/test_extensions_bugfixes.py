"""Regression tests for production E2E bug fixes (BUG-001, BUG-026, BUG-027, BUG-042)."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def _out_of_warranty_claim(client, world) -> str:
    registration = await client.post(
        "/api/v1/warranty/registrations",
        json={
            "item_id": str(world["item_id"]),
            "external_customer_ref": f"CUST-{uuid4().hex[:8]}",
            "registered_at": "2026-01-01T00:00:00Z",
            "duration_months": 1,
        },
        headers=world["headers"],
    )
    assert registration.status_code == 201, registration.text
    claim = await client.post(
        "/api/v1/warranty/claims",
        json={
            "warranty_registration_id": registration.json()["id"],
            "item_id": str(world["item_id"]),
            "claim_type": "REFUND",
            "received_at": "2027-01-01T00:00:00Z",
        },
        headers=world["headers"],
    )
    assert claim.status_code == 201, claim.text
    assert claim.json()["validation_result"]["pass"] is False
    return claim.json()["id"]


async def test_serialized_warranty_registration_claim_and_repair(client, world) -> None:
    """BUG-001: serialized registration/claim/repair must succeed (traceability.serial_number)."""
    registration = await client.post(
        "/api/v1/warranty/registrations",
        json={
            "item_id": str(world["serialized_item_id"]),
            "serial_id": str(world["serial_id"]),
            "external_customer_ref": "SER-CUST-1",
            "registered_at": "2026-01-15T00:00:00Z",
        },
        headers=world["headers"],
    )
    assert registration.status_code == 201, registration.text
    reg = registration.json()
    assert reg["status"] == "ACTIVE"
    assert reg["serial_id"] == str(world["serial_id"])
    reg_id = reg["id"]

    read_back = await client.get(
        "/api/v1/warranty/registrations",
        params={"serial_id": str(world["serial_id"])},
        headers=world["headers"],
    )
    assert read_back.status_code == 200, read_back.text
    assert [row["id"] for row in read_back.json()["items"]] == [reg_id]

    claim = await client.post(
        "/api/v1/warranty/claims",
        json={
            "warranty_registration_id": reg_id,
            "item_id": str(world["serialized_item_id"]),
            "serial_id": str(world["serial_id"]),
            "claim_type": "REPAIR",
            "received_at": "2027-02-01T00:00:00Z",
            "description": "serialized defect",
        },
        headers=world["headers"],
    )
    assert claim.status_code == 201, claim.text
    assert claim.json()["status"] == "UNDER_REVIEW"
    assert claim.json()["serial_id"] == str(world["serial_id"])

    repair = await client.post(
        "/api/v1/warranty/repair-orders",
        json={
            "item_id": str(world["serialized_item_id"]),
            "serial_id": str(world["serial_id"]),
            "warranty_claim_id": claim.json()["id"],
        },
        headers=world["headers"],
    )
    assert repair.status_code == 201, repair.text
    assert repair.json()["status"] == "OPEN"

    # Invalid claim_type with a serial_id is a 422 validation error (serial lookup must not fail first).
    bad_type = await client.post(
        "/api/v1/warranty/claims",
        json={
            "item_id": str(world["serialized_item_id"]),
            "serial_id": str(world["serial_id"]),
            "claim_type": "BOGUS",
            "received_at": "2027-02-01T00:00:00Z",
        },
        headers=world["headers"],
    )
    assert bad_type.status_code == 422, bad_type.text
    assert bad_type.json()["code"] == "VALIDATION_FAILED"

    # Unknown serial is rejected with the domain serial error (not 500).
    unknown_serial = await client.post(
        "/api/v1/warranty/registrations",
        json={
            "item_id": str(world["serialized_item_id"]),
            "serial_id": str(uuid4()),
            "external_customer_ref": "SER-CUST-2",
        },
        headers=world["headers"],
    )
    assert unknown_serial.status_code == 422, unknown_serial.text
    assert unknown_serial.json()["code"] == "SERIAL_NOT_FOUND"


async def test_repair_order_negative_cost_is_422_and_costs_unchanged(client, world) -> None:
    """BUG-036: negative repair cost on create/patch -> 422 VALIDATION_FAILED (no 500)."""
    negative_create = await client.post(
        "/api/v1/warranty/repair-orders",
        json={"item_id": str(world["item_id"]), "labor_cost": "-5", "parts_cost": "1"},
        headers=world["headers"],
    )
    assert negative_create.status_code == 422, negative_create.text
    assert negative_create.json()["code"] == "VALIDATION_FAILED"
    negative_parts = await client.post(
        "/api/v1/warranty/repair-orders",
        json={"item_id": str(world["item_id"]), "labor_cost": "1", "parts_cost": "-1"},
        headers=world["headers"],
    )
    assert negative_parts.status_code == 422, negative_parts.text
    assert negative_parts.json()["code"] == "VALIDATION_FAILED"

    created = await client.post(
        "/api/v1/warranty/repair-orders",
        json={"item_id": str(world["item_id"]), "labor_cost": "10", "parts_cost": "5"},
        headers=world["headers"],
    )
    assert created.status_code == 201, created.text
    repair_id = created.json()["id"]
    bad_patch = await client.patch(
        f"/api/v1/warranty/repair-orders/{repair_id}",
        json={"labor_cost": "-1"},
        headers=world["headers"],
    )
    assert bad_patch.status_code == 422, bad_patch.text
    assert bad_patch.json()["code"] == "VALIDATION_FAILED"
    listed = await client.get("/api/v1/warranty/repair-orders", headers=world["headers"])
    assert listed.status_code == 200, listed.text
    repaired = next(row for row in listed.json()["items"] if row["id"] == repair_id)
    assert repaired["labor_cost"].startswith("10")


async def test_upc_assign_batch_negative_limit_is_422_no_rows_changed(client, world) -> None:
    """BUG-036: negative batch limit is 422 VALIDATION_FAILED, not a SQL LIMIT 500."""
    before = await client.get("/api/v1/upc-registry/monitoring", headers=world["headers"])
    assert before.status_code == 200, before.text
    bad = await client.post(
        "/api/v1/upc-registry/assign-batch", json={"limit": -5}, headers=world["headers"]
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "VALIDATION_FAILED"
    after = await client.get("/api/v1/upc-registry/monitoring", headers=world["headers"])
    assert after.status_code == 200
    assert after.json()["assigned"] == before.json()["assigned"]


async def test_warranty_override_approval_reject_not_approved_and_fail_closed(
    client, world, db_session
) -> None:
    """BUG-026 / m7: pending/old refs are rejected, a rejected round reopens, missing definition fails closed."""
    claim_id = await _out_of_warranty_claim(client, world)
    pending = await client.post(
        f"/api/v1/warranty/claims/{claim_id}/approve",
        json={"override_reason": "goodwill"},
        headers=world["headers"],
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "UNDER_REVIEW"
    assert pending.json()["approval_pending"] is True
    request_id = pending.json()["approval_request_id"]
    assert request_id

    not_approved = await client.post(
        f"/api/v1/warranty/claims/{claim_id}/approve",
        json={"override_reason": "goodwill", "approval_ref": request_id},
        headers=world["headers"],
    )
    assert not_approved.status_code == 409, not_approved.text
    assert not_approved.json()["code"] == "APPROVAL_NOT_APPROVED"

    rejected = await client.post(
        f"/api/v1/approvals/{request_id}/actions",
        json={"decision": "REJECT"},
        headers=world["approver_headers"],
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["request"]["status"] == "REJECTED"

    # Retry opens a new approval round; the prior REJECTED request is retained.
    second = await client.post(
        f"/api/v1/warranty/claims/{claim_id}/approve",
        json={"override_reason": "goodwill"},
        headers=world["headers"],
    )
    assert second.status_code == 200, second.text
    request2 = second.json()["approval_request_id"]
    assert request2 and request2 != request_id
    old_status = (
        await db_session.execute(
            text("SELECT status FROM platform.approval_request WHERE tenant_id = :t AND id = :id"),
            {"t": world["tenant_id"], "id": UUID(request_id)},
        )
    ).scalar_one()
    assert old_status == "REJECTED"
    old_ref = await client.post(
        f"/api/v1/warranty/claims/{claim_id}/approve",
        json={"override_reason": "goodwill", "approval_ref": request_id},
        headers=world["headers"],
    )
    assert old_ref.status_code == 409, old_ref.text
    assert old_ref.json()["code"] == "APPROVAL_NOT_APPROVED"

    approved = await client.post(
        f"/api/v1/approvals/{request2}/actions",
        json={"decision": "APPROVE"},
        headers=world["approver_headers"],
    )
    assert approved.status_code == 200, approved.text
    applied = await client.post(
        f"/api/v1/warranty/claims/{claim_id}/approve",
        json={"override_reason": "goodwill"},
        headers=world["headers"],
    )
    assert applied.status_code == 200 and applied.json()["status"] == "APPROVED", applied.text

    # Fail closed when no enabled WARRANTY_CLAIM_OVERRIDE definition exists.
    claim2 = await _out_of_warranty_claim(client, world)
    await db_session.execute(
        text(
            "UPDATE platform.approval_definition SET is_enabled = false "
            "WHERE tenant_id = :t AND document_type = 'WARRANTY_CLAIM_OVERRIDE'"
        ),
        {"t": world["tenant_id"]},
    )
    missing = await client.post(
        f"/api/v1/warranty/claims/{claim2}/approve",
        json={"override_reason": "goodwill"},
        headers=world["headers"],
    )
    assert missing.status_code == 409, missing.text
    assert missing.json()["code"] == "APPROVAL_DEFINITION_MISSING"
    unchanged = await client.get(f"/api/v1/warranty/claims/{claim2}", headers=world["headers"])
    assert unchanged.json()["status"] == "UNDER_REVIEW"
