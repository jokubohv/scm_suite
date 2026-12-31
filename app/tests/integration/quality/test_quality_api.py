"""FS-12 quality-management API integration tests (live Postgres; graceful skip when unavailable)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text

from app.modules.inventory_ledger import tables as ledger
from app.tests.integration.quality.conftest import (
    create_active_spec,
    create_inspection,
    create_plan,
    idem,
    record_and_complete,
    spec_payload,
)

pytestmark = pytest.mark.integration


async def test_spec_and_plan_lifecycle(client: Any, seeded: dict[str, Any]) -> None:
    spec = await create_active_spec(client, seeded["item_id"])
    assert spec["status"] == "ACTIVE"
    assert spec["spec_version"] == 1
    assert len(spec["lines"]) == 3

    listed = await client.get("/api/v1/quality/specs", params={"item_id": str(seeded["item_id"])})
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()["items"]] == [spec["id"]]

    plan = await create_plan(client, spec["id"], seeded["item_id"])
    assert plan["quality_spec_id"] == spec["id"]
    assert len(plan["lines"]) == 3

    duplicate_code = await client.post(
        "/api/v1/quality/specs", json=spec_payload(seeded["item_id"], code="SPEC-1"), headers=idem()
    )
    assert duplicate_code.status_code == 201
    assert duplicate_code.json()["spec"]["spec_version"] == 2

    retire = await client.post(
        f"/api/v1/quality/specs/{spec['id']}/retire", json={"reason": "superseded"}, headers=idem()
    )
    assert retire.status_code == 422  # active plan references it (C-06 default)
    assert retire.json()["code"] == "VALIDATION_FAILED"

    limit = spec_payload(seeded["item_id"], code="SPEC-LIMIT")
    limit["lines"] = [{"characteristic": f"c{i}", "result_type": "TEXT"} for i in range(36)]
    too_many = await client.post("/api/v1/quality/specs", json=limit, headers=idem())
    assert too_many.status_code == 422
    assert too_many.json()["code"] == "SPEC_LINE_LIMIT"


async def test_quality_audit_event_persists_request_and_trace_correlation(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """BUG-035 / m1: quality audit writers persist request_id + trace_id from the request context."""
    from app.core.context import RequestContext, reset_request_context, set_request_context

    request_id = f"req-quality-{uuid4().hex[:10]}"
    trace_id = uuid4().hex
    token = set_request_context(RequestContext(correlation_id=request_id, trace_id=trace_id))
    try:
        spec = await create_active_spec(client, seeded["item_id"])
    finally:
        reset_request_context(token)
    assert spec["status"] == "ACTIVE"
    rows = (
        await db_session.execute(
            text(
                "SELECT action, request_id, trace_id FROM platform.audit_event "
                "WHERE tenant_id = :t AND action = 'quality.spec.created'"
            ),
            {"t": seeded["tenant_id"]},
        )
    ).mappings().all()
    assert rows, "expected at least one quality.spec.created audit row"
    assert all(row["request_id"] == request_id and row["trace_id"] == trace_id for row in rows)


async def test_quality_hold_approval_reject_not_approved_and_fail_closed(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """BUG-024 / m7: legacy string setting coerces true; explicit refs are verified; reject/reopen; fail closed."""
    await db_session.execute(
        insert(ledger.inventory_balance).values(
            id=uuid4(),
            tenant_id=seeded["tenant_id"],
            item_id=seeded["item_id"],
            location_id=seeded["location_id"],
            inventory_status_id=seeded["available_status"],
            lot_id=None,
            serial_id=None,
            ownership="OWNED",
            qty_on_hand=Decimal("5"),
            qty_committed=Decimal("0"),
            qty_on_order=Decimal("0"),
            value_base=Decimal("0"),
        )
    )
    # Legacy string-encoded boolean setting must still require approval (typed reader coercion).
    await db_session.execute(
        text(
            "UPDATE platform.tenant_setting SET value = '\"true\"'::jsonb, value_type = 'boolean' "
            "WHERE tenant_id = :t AND namespace = 'inventory' AND key = 'quality.hold_requires_approval'"
        ),
        {"t": seeded["tenant_id"]},
    )
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    inspection = await create_inspection(client, seeded, plan["id"])
    await record_and_complete(client, seeded, inspection["id"], fail=True, disposition="HOLD")
    positions = [
        {
            "item_id": str(seeded["item_id"]),
            "location_id": str(seeded["location_id"]),
            "inventory_status_id": str(seeded["available_status"]),
            "qty": "2",
        }
    ]

    first = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold", json={"positions": positions}, headers=idem()
    )
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "PENDING_APPROVAL"
    request_id = first.json()["approval_request_id"]
    assert request_id

    # A PENDING request supplied as approval_ref is rejected (not approved yet).
    not_approved = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold",
        json={"positions": positions, "approval_ref": request_id},
        headers=idem(),
    )
    assert not_approved.status_code == 409, not_approved.text
    assert not_approved.json()["code"] == "APPROVAL_NOT_APPROVED"
    arbitrary = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold",
        json={"positions": positions, "approval_ref": "APPROVAL-1"},
        headers=idem(),
    )
    assert arbitrary.status_code == 409, arbitrary.text
    assert arbitrary.json()["code"] == "APPROVAL_REF_INVALID"

    rejected = await client.post(
        f"/api/v1/approvals/{request_id}/actions",
        json={"decision": "REJECT"},
        headers={**idem(), "X-Test-Principal": "approver"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["request"]["status"] == "REJECTED"

    # Retry opens a fresh approval round; the prior REJECTED request stays intact.
    second = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold", json={"positions": positions}, headers=idem()
    )
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "PENDING_APPROVAL"
    request2 = second.json()["approval_request_id"]
    assert request2 and request2 != request_id
    old_row = (
        await db_session.execute(
            text("SELECT status FROM platform.approval_request WHERE tenant_id = :t AND id = :id"),
            {"t": seeded["tenant_id"], "id": UUID(request_id)},
        )
    ).mappings().one()
    assert old_row["status"] == "REJECTED"

    # Explicit old (REJECTED) request still cannot be used to apply the hold.
    old_ref = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold",
        json={"positions": positions, "approval_ref": request_id},
        headers=idem(),
    )
    assert old_ref.status_code == 409, old_ref.text
    assert old_ref.json()["code"] == "APPROVAL_NOT_APPROVED"

    approved2 = await client.post(
        f"/api/v1/approvals/{request2}/actions",
        json={"decision": "APPROVE"},
        headers={**idem(), "X-Test-Principal": "approver"},
    )
    assert approved2.status_code == 200, approved2.text
    applied = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold", json={"positions": positions}, headers=idem()
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"] is True
    assert applied.json()["approval_request_id"] == request2

    # Fail closed: no enabled matching definition -> 409 APPROVAL_DEFINITION_MISSING, no stock move.
    inspection2 = await create_inspection(client, seeded, plan["id"])
    await record_and_complete(client, seeded, inspection2["id"], fail=True, disposition="HOLD")
    await db_session.execute(
        text(
            "UPDATE platform.approval_definition SET is_enabled = false "
            "WHERE tenant_id = :t AND document_type = 'QUALITY_HOLD'"
        ),
        {"t": seeded["tenant_id"]},
    )
    missing = await client.post(
        f"/api/v1/quality/inspections/{inspection2['id']}/hold", json={"positions": positions}, headers=idem()
    )
    assert missing.status_code == 409, missing.text
    assert missing.json()["code"] == "APPROVAL_DEFINITION_MISSING"
    balance_rows = (
        await db_session.execute(
            ledger.inventory_balance.select().where(ledger.inventory_balance.c.tenant_id == seeded["tenant_id"])
        )
    ).mappings().all()
    by_status = {row["inventory_status_id"]: Decimal(row["qty_on_hand"]) for row in balance_rows}
    assert by_status[seeded["available_status"]] == Decimal("3")


async def test_trigger_once_and_inspection_flow(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    trigger = await client.post(
        "/api/v1/quality/inspection-triggers",
        json={
            "code": "RCV-1",
            "name": "Receipt inspection",
            "trigger_event": "ITEM_RECEIPT",
            "inspection_plan_id": plan["id"],
            "condition": {"frequency": 1},
        },
        headers=idem(),
    )
    assert trigger.status_code == 201, trigger.text
    trigger_id = trigger.json()["trigger"]["id"]
    trigger_patch = await client.patch(
        f"/api/v1/quality/inspection-triggers/{trigger_id}", json={"priority": 50}, headers=idem()
    )
    assert trigger_patch.status_code == 200, trigger_patch.text
    plan_patch = await client.patch(
        f"/api/v1/quality/inspection-plans/{plan['id']}", json={"name": "Updated plan"}, headers=idem()
    )
    assert plan_patch.status_code == 200, plan_patch.text
    source = str(uuid4())
    event = {
        "source_entity_type": "ITEM_RECEIPT",
        "source_entity_id": source,
        "item_id": str(seeded["item_id"]),
        "location_id": str(seeded["location_id"]),
    }
    first = await client.post(f"/api/v1/quality/inspection-triggers/{trigger_id}/evaluate", json=event, headers=idem())
    assert first.status_code == 200, first.text
    assert first.json()["created"] is True
    second = await client.post(f"/api/v1/quality/inspection-triggers/{trigger_id}/evaluate", json=event, headers=idem())
    assert second.status_code == 200
    assert second.json()["created"] is False and second.json()["deduplicated"] is True
    inspection = first.json()["inspection"]
    assert inspection["status"] == "PENDING"
    assert inspection["inspection_number"].startswith("INSP-")

    listed = await client.get("/api/v1/quality/inspections", params={"status": "PENDING"})
    assert listed.json()["items"][0]["id"] == inspection["id"]

    passed = await record_and_complete(client, seeded, inspection["id"])
    assert passed["status"] == "PASSED"
    assert passed["disposition"] == "ACCEPT"
    assert passed["result_summary"]["rows"] == 2
    # BUG-031: plan/trigger create/update and inspection start/results/completion write audit rows.
    trigger_actions = {
        row["action"]
        for row in (
            await db_session.execute(
                text(
                    "SELECT action FROM platform.audit_event "
                    "WHERE tenant_id = :t AND resource_type = 'quality.inspection_trigger' AND resource_id = :rid"
                ),
                {"t": seeded["tenant_id"], "rid": trigger_id},
            )
        ).mappings().all()
    }
    assert {"quality.trigger.created", "quality.trigger.changed"} <= trigger_actions
    plan_actions = {
        row["action"]
        for row in (
            await db_session.execute(
                text(
                    "SELECT action FROM platform.audit_event "
                    "WHERE tenant_id = :t AND resource_type = 'quality.inspection_plan' AND resource_id = :rid"
                ),
                {"t": seeded["tenant_id"], "rid": plan["id"]},
            )
        ).mappings().all()
    }
    assert {"quality.plan.created", "quality.plan.changed"} <= plan_actions
    inspection_actions = {
        row["action"]
        for row in (
            await db_session.execute(
                text(
                    "SELECT action FROM platform.audit_event "
                    "WHERE tenant_id = :t AND resource_type = 'quality.inspection' AND resource_id = :rid"
                ),
                {"t": seeded["tenant_id"], "rid": inspection["id"]},
            )
        ).mappings().all()
    }
    assert {
        "quality.inspection.created",
        "quality.inspection.started",
        "quality.inspection.results_recorded",
        "quality.inspection.completed",
    } <= inspection_actions


async def test_failed_inspection_hold_and_release(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    await db_session.execute(
        insert(ledger.inventory_balance).values(
            id=uuid4(),
            tenant_id=seeded["tenant_id"],
            item_id=seeded["item_id"],
            location_id=seeded["location_id"],
            inventory_status_id=seeded["available_status"],
            lot_id=None,
            serial_id=None,
            ownership="OWNED",
            qty_on_hand=Decimal("5"),
            qty_committed=Decimal("0"),
            qty_on_order=Decimal("0"),
            value_base=Decimal("0"),
        )
    )
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    inspection = await create_inspection(client, seeded, plan["id"])
    failed = await record_and_complete(client, seeded, inspection["id"], fail=True, disposition="HOLD")
    assert failed["status"] == "FAILED" and failed["disposition"] == "HOLD"

    positions = [
        {
            "item_id": str(seeded["item_id"]),
            "location_id": str(seeded["location_id"]),
            "inventory_status_id": str(seeded["available_status"]),
            "qty": "2",
        }
    ]
    # BUG-024: hold_requires_approval=true (native boolean seeded by conftest) -> the first call
    # opens a pending QUALITY_HOLD approval request and must NOT move stock. The legacy string
    # ``"true"`` representation is exercised in test_quality_hold_approval_reject_and_fail_closed.
    pending = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold", json={"positions": positions}, headers=idem()
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "PENDING_APPROVAL"
    assert pending.json()["applied"] is False
    request_id = pending.json()["approval_request_id"]
    assert request_id

    async def _status_balances() -> dict[Any, Decimal]:
        rows = (
            await db_session.execute(
                ledger.inventory_balance.select().where(ledger.inventory_balance.c.tenant_id == seeded["tenant_id"])
            )
        ).mappings().all()
        return {row["inventory_status_id"]: Decimal(row["qty_on_hand"]) for row in rows}

    assert await _status_balances() == {seeded["available_status"]: Decimal("5")}

    # Requester cannot approve their own request (SoD HARD).
    self_approve = await client.post(
        f"/api/v1/approvals/{request_id}/actions",
        json={"decision": "APPROVE"},
        headers={**idem(), "X-Test-Principal": "requester"},
    )
    assert self_approve.status_code == 409, self_approve.text
    assert self_approve.json()["code"] == "SOD_CONFLICT"
    # Still no side effect after the denied self-approval.
    assert await _status_balances() == {seeded["available_status"]: Decimal("5")}

    approved = await client.post(
        f"/api/v1/approvals/{request_id}/actions",
        json={"decision": "APPROVE"},
        headers={**idem(), "X-Test-Principal": "approver"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["request"]["status"] == "APPROVED"

    # Retry after approval applies the hold through the T-30 posting port.
    held = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/hold", json={"positions": positions}, headers=idem()
    )
    assert held.status_code == 200, held.text
    assert held.json()["inventory_transaction_id"]
    assert held.json()["applied"] is True
    assert held.json()["approval_request_id"] == request_id

    balances = (
        (
            await db_session.execute(
                ledger.inventory_balance.select().where(ledger.inventory_balance.c.tenant_id == seeded["tenant_id"])
            )
        )
        .mappings()
        .all()
    )
    by_status = {row["inventory_status_id"]: Decimal(row["qty_on_hand"]) for row in balances}
    assert by_status[seeded["available_status"]] == Decimal("3")
    assert by_status[seeded["hold_status"]] == Decimal("2")

    # F10/m4 compatibility mode: this seeded tenant has no ``quality.waiver_external_ref_enabled``
    # row, which resolves compat-on, so the legacy arbitrary external approval_ref path still works
    # (and creates no FS-00 request). Strict FS-00-bound mode is covered in
    # ``test_waiver_approval.py``.
    waived = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/waive",
        json={"reason": "customer concession", "approval_ref": "APPROVAL-1"},
        headers=idem(),
    )
    assert waived.status_code == 200, waived.text
    assert waived.json()["inspection"]["approval_ref"] == "APPROVAL-1"
    waive_requests = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.approval_request "
                "WHERE tenant_id = :t AND document_type = 'WAIVE_INSPECTION'"
            ),
            {"t": seeded["tenant_id"]},
        )
    ).scalar_one()
    assert waive_requests == 0
    release_positions = [
        {
            "item_id": str(seeded["item_id"]),
            "location_id": str(seeded["location_id"]),
            "inventory_status_id": str(seeded["hold_status"]),
            "qty": "2",
        }
    ]
    released = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/release-hold",
        json={"positions": release_positions},
        headers=idem(),
    )
    assert released.status_code == 200, released.text
    balances = (
        (
            await db_session.execute(
                ledger.inventory_balance.select().where(ledger.inventory_balance.c.tenant_id == seeded["tenant_id"])
            )
        )
        .mappings()
        .all()
    )
    by_status = {row["inventory_status_id"]: Decimal(row["qty_on_hand"]) for row in balances}
    assert by_status[seeded["available_status"]] == Decimal("5")
    # BUG-031: hold/waive/release lifecycle transitions write audit rows.
    actions = {
        row["action"]
        for row in (
            await db_session.execute(
                text(
                    "SELECT action FROM platform.audit_event "
                    "WHERE tenant_id = :t AND resource_type = 'quality.inspection' AND resource_id = :rid"
                ),
                {"t": seeded["tenant_id"], "rid": str(inspection["id"])},
            )
        ).mappings().all()
    }
    assert {"quality.inspection.held", "quality.inspection.waived", "quality.inspection.hold_released"} <= actions


async def test_coa_lifecycle_excludes_internal_lines(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    inspection = await create_inspection(client, seeded, plan["id"])
    await record_and_complete(client, seeded, inspection["id"])
    created = await client.post("/api/v1/quality/coas", json={"inspection_id": inspection["id"]}, headers=idem())
    assert created.status_code == 201, created.text
    coa = created.json()["coa"]
    assert coa["status"] == "DRAFT"
    assert [line["characteristic"] for line in coa["lines"]] == ["length", "visual"]
    issued = await client.post(f"/api/v1/quality/coas/{coa['id']}/issue", json={}, headers=idem())
    assert issued.status_code == 200 and issued.json()["coa"]["status"] == "ISSUED"
    revoked = await client.post(
        f"/api/v1/quality/coas/{coa['id']}/revoke", json={"reason": "data error"}, headers=idem()
    )
    assert revoked.status_code == 200 and revoked.json()["coa"]["status"] == "REVOKED"
    # BUG-031: COA create/issue/revoke lifecycle transitions write audit rows.
    audits = (
        await db_session.execute(
            text(
                "SELECT action FROM platform.audit_event "
                "WHERE tenant_id = :t AND resource_type = 'quality.coa' AND resource_id = :rid"
            ),
            {"t": seeded["tenant_id"], "rid": coa["id"]},
        )
    ).mappings().all()
    assert {"quality.coa.created", "quality.coa.issued", "quality.coa.revoked"} <= {
        row["action"] for row in audits
    }


async def test_settings_require_non_committable_hold_status(client: Any, seeded: dict[str, Any]) -> None:
    ok = await client.patch(
        "/api/v1/quality/settings", json={"default_queue_code": "DEFAULT", "hold_status_code": "HOLD"}
    )
    assert ok.status_code == 200, ok.text
    invalid = await client.patch("/api/v1/quality/settings", json={"hold_status_code": "AVAILABLE"})
    assert invalid.status_code == 409
    assert invalid.json()["code"] == "QUALITY_HOLD_STATUS_INVALID"
    settings = await client.get("/api/v1/quality/settings")
    assert settings.status_code == 200
    assert settings.json()["settings"]["hold_status_code"] == "HOLD"
