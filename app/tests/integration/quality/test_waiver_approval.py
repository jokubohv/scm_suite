"""F10/m4: bind ``waive_inspection`` to the FS-00 approval engine + external-ref compat mode.

Strict mode (``quality.waiver_external_ref_enabled = false``; provisioned default for new tenants):
a waiver is bound to an APPROVED ``WAIVE_INSPECTION`` request for this exact inspection (SoD and
fail-closed definition resolution come from ``ensure_document_approval``). Compatibility mode
(setting ``true``, or row absent for legacy/existing tenants) preserves the legacy non-empty external
``approval_ref`` contract without creating/consulting an FS-00 request.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text

from app.core.models import platform as platform_models
from app.core.tenant_provisioning import WAIVE_INSPECTION_APPROVAL_DEFINITION
from app.tests.integration.quality.conftest import (
    create_active_spec,
    create_inspection,
    create_plan,
    idem,
    record_and_complete,
)

pytestmark = pytest.mark.integration

SETTING_KEY = "quality.waiver_external_ref_enabled"
_OMITTED = object()


# --------------------------------------------------------------------------------- helpers ----
def _assert_problem(response: Any, status: int, code: str, context: str) -> None:
    assert response.status_code == status, (context, response.status_code, response.text)
    assert response.json()["code"] == code, (context, response.text)


async def _put_setting(db_session: Any, tenant_id: Any, value: Any, *, value_type: str = "boolean") -> None:
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting "
            "(id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (gen_random_uuid(), :t, 'inventory', :k, CAST(:v AS jsonb), :vt, false) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE "
            "SET value = CAST(:v AS jsonb), value_type = :vt"
        ),
        {"t": tenant_id, "k": SETTING_KEY, "v": json.dumps(value), "vt": value_type},
    )


async def _delete_setting(db_session: Any, tenant_id: Any) -> None:
    await db_session.execute(
        text(
            "DELETE FROM platform.tenant_setting "
            "WHERE tenant_id = :t AND namespace = 'inventory' AND key = :k"
        ),
        {"t": tenant_id, "k": SETTING_KEY},
    )


async def _pending_plan(client: Any, seeded: dict[str, Any]) -> dict[str, Any]:
    spec = await create_active_spec(client, seeded["item_id"], code="SPEC-WAIVE")
    return await create_plan(client, spec["id"], seeded["item_id"], code="PLAN-WAIVE")


async def _failed_inspection(
    client: Any, seeded: dict[str, Any], plan_id: str, *, disposition: str = "HOLD"
) -> dict[str, Any]:
    inspection = await create_inspection(client, seeded, plan_id)
    return await record_and_complete(client, seeded, inspection["id"], fail=True, disposition=disposition)


async def _waive(
    client: Any,
    inspection_id: str,
    *,
    reason: str = "customer concession",
    approval_ref: Any = _OMITTED,
) -> Any:
    body: dict[str, Any] = {"reason": reason}
    if approval_ref is not _OMITTED:
        body["approval_ref"] = approval_ref
    return await client.post(
        f"/api/v1/quality/inspections/{inspection_id}/waive", json=body, headers=idem()
    )


async def _decide(client: Any, request_id: str, decision: str, *, approver: bool = True) -> Any:
    headers = idem()
    if approver:
        headers["X-Test-Principal"] = "approver"
    return await client.post(
        f"/api/v1/approvals/{request_id}/actions",
        json={"decision": decision},
        headers=headers,
    )


async def _get_inspection(client: Any, inspection_id: str) -> dict[str, Any]:
    response = await client.get(f"/api/v1/quality/inspections/{inspection_id}")
    assert response.status_code == 200, response.text
    return response.json()["inspection"]


async def _request_rows(db_session: Any, tenant_id: Any, inspection_id: str) -> list[dict[str, Any]]:
    table = platform_models.metadata.tables["platform.approval_request"]
    rows = (
        await db_session.execute(
            select(table)
            .where(
                table.c.tenant_id == UUID(str(tenant_id)),
                table.c.document_type == "WAIVE_INSPECTION",
                table.c.document_id == UUID(str(inspection_id)),
            )
            .order_by(table.c.requested_at, table.c.id)
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def _waive_request_count(db_session: Any, tenant_id: Any) -> int:
    table = platform_models.metadata.tables["platform.approval_request"]
    return int(
        await db_session.scalar(
            select(func.count())
            .select_from(table)
            .where(
                table.c.tenant_id == UUID(str(tenant_id)),
                table.c.document_type == "WAIVE_INSPECTION",
            )
        )
        or 0
    )


async def _waived_audits(db_session: Any, tenant_id: Any, inspection_id: str) -> list[dict[str, Any]]:
    table = platform_models.metadata.tables["platform.audit_event"]
    rows = (
        await db_session.execute(
            select(table).where(
                table.c.tenant_id == UUID(str(tenant_id)),
                table.c.action == "quality.inspection.waived",
                table.c.resource_type == "quality.inspection",
                table.c.resource_id == str(inspection_id),
            )
        )
    ).mappings().all()
    result = []
    for row in rows:
        item = dict(row)
        if isinstance(item.get("diff"), str):
            item["diff"] = json.loads(item["diff"])
        result.append(item)
    return result


async def _waived_events(db_session: Any, tenant_id: Any, inspection_id: str) -> list[dict[str, Any]]:
    table = platform_models.metadata.tables["platform.outbox_event"]
    rows = (
        await db_session.execute(
            select(table).where(
                table.c.tenant_id == UUID(str(tenant_id)),
                table.c.event_type == "quality.inspection.waived",
                table.c.aggregate_id == UUID(str(inspection_id)),
            )
        )
    ).mappings().all()
    result = []
    for row in rows:
        item = dict(row)
        if isinstance(item.get("payload"), str):
            item["payload"] = json.loads(item["payload"])
        result.append(item)
    return result


async def _set_waive_definition(
    db_session: Any,
    tenant_id: Any,
    *,
    steps: list[dict[str, Any]] | None,
    condition: dict[str, Any] | None = None,
    enabled: bool = True,
) -> None:
    table = platform_models.approval_definition
    await db_session.execute(
        text(
            "DELETE FROM platform.approval_definition "
            "WHERE tenant_id = :t AND document_type = 'WAIVE_INSPECTION'"
        ),
        {"t": tenant_id},
    )
    await db_session.execute(
        table.insert().values(
            id=uuid4(),
            tenant_id=tenant_id,
            document_type="WAIVE_INSPECTION",
            name="Test inspection waiver approval",
            condition=condition if condition is not None else {},
            steps=steps if steps is not None else WAIVE_INSPECTION_APPROVAL_DEFINITION["steps"],
            is_enabled=enabled,
            priority=100,
        )
    )


# --------------------------------------------------------------------------- tests -----------
async def test_waiver_compat_mode_missing_row_and_explicit_true(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """Legacy/existing tenants (missing row) and explicit compat=true accept external refs verbatim."""
    tenant_id = seeded["tenant_id"]
    # Missing setting row resolves compat-on and is reported as effective true by GET settings.
    settings = await client.get("/api/v1/quality/settings")
    assert settings.status_code == 200, settings.text
    assert settings.json()["settings"]["waiver_external_ref_enabled"] is True

    plan = await _pending_plan(client, seeded)
    # Compat mode preserves the legacy "non-empty approval_ref" validation.
    for missing in (_OMITTED, None, "", "   "):
        inspection = await _failed_inspection(client, seeded, plan["id"])
        rejected = await _waive(client, inspection["id"], approval_ref=missing)
        _assert_problem(rejected, 422, "VALIDATION_FAILED", f"compat missing approval_ref={missing!r}")
        current = await _get_inspection(client, inspection["id"])
        assert current["status"] == "FAILED" and current["disposition"] == "HOLD"
        assert not await _waived_audits(db_session, tenant_id, inspection["id"])
        assert not await _request_rows(db_session, tenant_id, inspection["id"])

    # Arbitrary external ref is accepted verbatim, with audit + event and no FS-00 request.
    inspection = await _failed_inspection(client, seeded, plan["id"])
    waived = await _waive(client, inspection["id"], approval_ref="APPROVAL-EXT-1")
    assert waived.status_code == 200, waived.text
    body = waived.json()["inspection"]
    assert body["status"] == "WAIVED" and body["disposition"] == "ACCEPT"
    assert body["approval_ref"] == "APPROVAL-EXT-1"
    assert body["waiver_reason"] == "customer concession"
    assert await _request_rows(db_session, tenant_id, inspection["id"]) == []
    audits = await _waived_audits(db_session, tenant_id, inspection["id"])
    assert len(audits) == 1
    assert audits[0]["diff"]["approval_ref"] == "APPROVAL-EXT-1"
    assert "approval_request_id" not in audits[0]["diff"]
    events = await _waived_events(db_session, tenant_id, inspection["id"])
    assert len(events) == 1
    assert events[0]["payload"]["data"]["approval_ref"] == "APPROVAL-EXT-1"
    assert "approval_request_id" not in events[0]["payload"]["data"]

    # Explicit compat=true behaves identically (even a real internal APPROVED request id would be
    # accepted verbatim: compat mode is an explicit opt-out from FS-00 binding, not a hybrid).
    await _put_setting(db_session, tenant_id, True, value_type="BOOLEAN")
    settings = await client.get("/api/v1/quality/settings")
    assert settings.json()["settings"]["waiver_external_ref_enabled"] is True
    inspection2 = await _failed_inspection(client, seeded, plan["id"])
    waived2 = await _waive(client, inspection2["id"], approval_ref="EXT-2")
    assert waived2.status_code == 200, waived2.text
    assert waived2.json()["inspection"]["approval_ref"] == "EXT-2"
    assert await _request_rows(db_session, tenant_id, inspection2["id"]) == []

    # Explicit false switches the tenant to strict mode: an arbitrary external ref is rejected.
    await _put_setting(db_session, tenant_id, False, value_type="BOOLEAN")
    settings = await client.get("/api/v1/quality/settings")
    assert settings.json()["settings"]["waiver_external_ref_enabled"] is False
    inspection3 = await _failed_inspection(client, seeded, plan["id"])
    strict = await _waive(client, inspection3["id"], approval_ref="EXT-3")
    _assert_problem(strict, 409, "APPROVAL_REF_INVALID", "explicit false rejects external ref")
    current = await _get_inspection(client, inspection3["id"])
    assert current["status"] == "FAILED" and current["disposition"] == "HOLD"
    assert current.get("approval_ref") is None and current.get("waiver_reason") is None
    assert not await _waived_audits(db_session, tenant_id, inspection3["id"])


async def test_waiver_strict_pending_approve_sod_refs_and_audit(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """Strict mode: pending → SoD → approve → retry WAIVED; invalid/cross-refs 409; audit/event once."""
    tenant_id = seeded["tenant_id"]
    await _put_setting(db_session, tenant_id, False, value_type="boolean")
    plan = await _pending_plan(client, seeded)
    inspection = await _failed_inspection(client, seeded, plan["id"])
    inspection_id = inspection["id"]
    before = await _get_inspection(client, inspection_id)

    # Missing ref opens a PENDING WAIVE_INSPECTION request and does not mutate the inspection.
    pending = await _waive(client, inspection_id, reason="strict waiver")
    assert pending.status_code == 200, pending.text
    pending_body = pending.json()["inspection"]
    assert pending_body["status"] == "FAILED" and pending_body["disposition"] == "HOLD"
    assert pending_body["approval_status"] == "PENDING"
    assert pending_body["applied"] is False
    request_id = pending_body["approval_request_id"]
    assert request_id
    current = await _get_inspection(client, inspection_id)
    assert current["status"] == before["status"] and current["disposition"] == before["disposition"]
    assert current.get("approval_ref") is None and current.get("waiver_reason") is None
    assert current["version"] == before["version"]
    requests = await _request_rows(db_session, tenant_id, inspection_id)
    assert len(requests) == 1
    request = requests[0]
    assert str(request["id"]) == request_id
    assert request["status"] == "PENDING"
    assert request["document_type"] == "WAIVE_INSPECTION"
    assert str(request["document_id"]) == inspection_id
    # requested_by must be the app_user id (not identity_id) so SoD matches holds/approval actions.
    assert str(request["requested_by"]) == str(seeded["requester_id"])
    assert not await _waived_audits(db_session, tenant_id, inspection_id)
    assert not await _waived_events(db_session, tenant_id, inspection_id)

    # Reusing the pending request: a second no-ref call returns the same request, no new row.
    again = await _waive(client, inspection_id, reason="strict waiver")
    assert again.status_code == 200, again.text
    assert again.json()["inspection"]["approval_request_id"] == request_id
    assert again.json()["inspection"]["status"] == "FAILED"
    assert len(await _request_rows(db_session, tenant_id, inspection_id)) == 1

    # Arbitrary (non-request) ref → APPROVAL_REF_INVALID; PENDING request ref → APPROVAL_NOT_APPROVED.
    arbitrary = await _waive(client, inspection_id, approval_ref="APPROVAL-ARBITRARY")
    _assert_problem(arbitrary, 409, "APPROVAL_REF_INVALID", "arbitrary ref")
    pending_ref = await _waive(client, inspection_id, approval_ref=request_id)
    _assert_problem(pending_ref, 409, "APPROVAL_NOT_APPROVED", "pending ref")

    # Cross-inspection and other-document-type request refs are rejected as invalid references.
    other_inspection = await _failed_inspection(client, seeded, plan["id"])
    other_pending = await _waive(client, other_inspection["id"])
    assert other_pending.status_code == 200, other_pending.text
    other_request_id = other_pending.json()["inspection"]["approval_request_id"]
    cross = await _waive(client, inspection_id, approval_ref=other_request_id)
    _assert_problem(cross, 409, "APPROVAL_REF_INVALID", "cross-inspection ref")
    wrong_type_id = uuid4()
    await db_session.execute(
        platform_models.approval_request.insert().values(
            id=wrong_type_id,
            tenant_id=tenant_id,
            document_type="QUALITY_HOLD",
            document_id=UUID(inspection_id),
            status="APPROVED",
            current_step=1,
            requested_by=seeded["requester_id"],
        )
    )
    wrong_type = await _waive(client, inspection_id, approval_ref=str(wrong_type_id))
    _assert_problem(wrong_type, 409, "APPROVAL_REF_INVALID", "wrong document_type ref")

    # Requester self-approval is blocked by SoD; request stays PENDING and inspection FAILED.
    self_approve = await _decide(client, request_id, "APPROVE", approver=False)
    _assert_problem(self_approve, 409, "SOD_CONFLICT", "requester self-approve")
    assert (await _request_rows(db_session, tenant_id, inspection_id))[0]["status"] == "PENDING"
    assert (await _get_inspection(client, inspection_id))["status"] == "FAILED"

    # Independent approver approves; retry with explicit ref yields WAIVED/ACCEPT + audit/event.
    approved = await _decide(client, request_id, "APPROVE", approver=True)
    assert approved.status_code == 200, approved.text
    assert approved.json()["request"]["status"] == "APPROVED"
    waived = await _waive(client, inspection_id, reason="strict waiver", approval_ref=request_id)
    assert waived.status_code == 200, waived.text
    waived_body = waived.json()["inspection"]
    assert waived_body["status"] == "WAIVED" and waived_body["disposition"] == "ACCEPT"
    assert waived_body["approval_ref"] == request_id
    assert waived_body["waiver_reason"] == "strict waiver"
    audits = await _waived_audits(db_session, tenant_id, inspection_id)
    assert len(audits) == 1
    assert audits[0]["diff"]["approval_ref"] == request_id
    assert audits[0]["diff"]["approval_request_id"] == request_id
    assert audits[0]["diff"]["reason"] == "strict waiver"
    events = await _waived_events(db_session, tenant_id, inspection_id)
    assert len(events) == 1
    assert events[0]["payload"]["data"]["approval_ref"] == request_id
    assert events[0]["payload"]["data"]["approval_request_id"] == request_id

    # Retry without ref after approval also applies (latest APPROVED request is reused).
    inspection2 = await _failed_inspection(client, seeded, plan["id"])
    pending2 = await _waive(client, inspection2["id"], reason="no-ref retry")
    assert pending2.status_code == 200
    request2 = pending2.json()["inspection"]["approval_request_id"]
    approved2 = await _decide(client, request2, "APPROVE", approver=True)
    assert approved2.status_code == 200, approved2.text
    waived2 = await _waive(client, inspection2["id"], reason="no-ref retry")
    assert waived2.status_code == 200, waived2.text
    body2 = waived2.json()["inspection"]
    assert body2["status"] == "WAIVED" and body2["disposition"] == "ACCEPT"
    assert body2["approval_ref"] == request2
    assert len(await _waived_audits(db_session, tenant_id, inspection2["id"])) == 1

    # A second terminal waiver attempt is rejected as an invalid state transition (no new request).
    twice = await _waive(client, inspection2["id"], approval_ref=request2)
    _assert_problem(twice, 409, "INVALID_STATE_TRANSITION", "already waived")
    assert len(await _request_rows(db_session, tenant_id, inspection2["id"])) == 1


async def test_waiver_strict_reject_recall_no_side_effects_and_fresh_rounds(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """REJECT/RECALL leave inspection untouched; retry opens a fresh PENDING round; terminal refs 409."""
    tenant_id = seeded["tenant_id"]
    await _put_setting(db_session, tenant_id, False, value_type="boolean")
    plan = await _pending_plan(client, seeded)
    inspection = await _failed_inspection(client, seeded, plan["id"])
    inspection_id = inspection["id"]
    before = await _get_inspection(client, inspection_id)

    first = await _waive(client, inspection_id)
    assert first.status_code == 200, first.text
    request1 = first.json()["inspection"]["approval_request_id"]

    rejected = await _decide(client, request1, "REJECT", approver=True)
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["request"]["status"] == "REJECTED"
    current = await _get_inspection(client, inspection_id)
    assert current["status"] == "FAILED" and current["disposition"] == "HOLD"
    assert current.get("approval_ref") is None and current.get("waiver_reason") is None
    assert current["version"] == before["version"]
    assert not await _waived_audits(db_session, tenant_id, inspection_id)
    assert not await _waived_events(db_session, tenant_id, inspection_id)

    # Explicit rejected ref is not approved; a no-ref retry opens a fresh round (BUG-019).
    old_ref = await _waive(client, inspection_id, approval_ref=request1)
    _assert_problem(old_ref, 409, "APPROVAL_NOT_APPROVED", "rejected ref")
    second = await _waive(client, inspection_id)
    assert second.status_code == 200, second.text
    request2 = second.json()["inspection"]["approval_request_id"]
    assert request2 != request1
    rows = await _request_rows(db_session, tenant_id, inspection_id)
    assert [str(row["id"]) for row in rows] == [request1, request2]
    assert [row["status"] for row in rows] == ["REJECTED", "PENDING"]
    assert (await _get_inspection(client, inspection_id))["status"] == "FAILED"

    # Requester RECALL cancels the pending request (no inspection side effects).
    recalled = await _decide(client, request2, "RECALL", approver=False)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["request"]["status"] == "CANCELLED"
    current = await _get_inspection(client, inspection_id)
    assert current["status"] == "FAILED" and current["disposition"] == "HOLD"
    assert current["version"] == before["version"]
    assert not await _waived_audits(db_session, tenant_id, inspection_id)
    cancelled_ref = await _waive(client, inspection_id, approval_ref=request2)
    _assert_problem(cancelled_ref, 409, "APPROVAL_NOT_APPROVED", "cancelled ref")

    # Retry after CANCELLED opens another fresh round; approve it and apply without a ref.
    third = await _waive(client, inspection_id)
    assert third.status_code == 200, third.text
    request3 = third.json()["inspection"]["approval_request_id"]
    assert request3 not in {request1, request2}
    rows = await _request_rows(db_session, tenant_id, inspection_id)
    assert [row["status"] for row in rows] == ["REJECTED", "CANCELLED", "PENDING"]
    approved = await _decide(client, request3, "APPROVE", approver=True)
    assert approved.status_code == 200, approved.text
    waived = await _waive(client, inspection_id, reason="after recall")
    assert waived.status_code == 200, waived.text
    body = waived.json()["inspection"]
    assert body["status"] == "WAIVED" and body["disposition"] == "ACCEPT"
    assert body["approval_ref"] == request3
    audits = await _waived_audits(db_session, tenant_id, inspection_id)
    assert len(audits) == 1 and audits[0]["diff"]["approval_request_id"] == request3
    # Terminal rows/actions are retained (append-only).
    rows = await _request_rows(db_session, tenant_id, inspection_id)
    assert len(rows) == 3
    action_table = platform_models.metadata.tables["platform.approval_action"]
    action_count = int(
        await db_session.scalar(
            select(func.count())
            .select_from(action_table)
            .where(action_table.c.approval_request_id == UUID(request3))
        )
        or 0
    )
    assert action_count == 1


async def test_waiver_strict_fail_closed_definition_missing_disabled_condition_empty_steps(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """Missing/disabled/condition-mismatched/empty-step definitions fail closed (409, no side effects)."""
    tenant_id = seeded["tenant_id"]
    await _put_setting(db_session, tenant_id, False, value_type="boolean")
    plan = await _pending_plan(client, seeded)
    inspection = await _failed_inspection(client, seeded, plan["id"])
    inspection_id = inspection["id"]
    before = await _get_inspection(client, inspection_id)

    async def _assert_no_side_effects() -> None:
        current = await _get_inspection(client, inspection_id)
        assert current["status"] == "FAILED" and current["disposition"] == "HOLD"
        assert current.get("approval_ref") is None and current.get("waiver_reason") is None
        assert current["version"] == before["version"]
        assert await _request_rows(db_session, tenant_id, inspection_id) == []
        assert not await _waived_audits(db_session, tenant_id, inspection_id)
        assert not await _waived_events(db_session, tenant_id, inspection_id)

    # 1. Disabled definition.
    await db_session.execute(
        text(
            "UPDATE platform.approval_definition SET is_enabled = false "
            "WHERE tenant_id = :t AND document_type = 'WAIVE_INSPECTION'"
        ),
        {"t": tenant_id},
    )
    disabled = await _waive(client, inspection_id)
    _assert_problem(disabled, 409, "APPROVAL_DEFINITION_MISSING", "disabled definition")
    await _assert_no_side_effects()

    # 2. Missing definition.
    await db_session.execute(
        text(
            "DELETE FROM platform.approval_definition "
            "WHERE tenant_id = :t AND document_type = 'WAIVE_INSPECTION'"
        ),
        {"t": tenant_id},
    )
    missing = await _waive(client, inspection_id)
    _assert_problem(missing, 409, "APPROVAL_DEFINITION_MISSING", "missing definition")
    await _assert_no_side_effects()

    # 3. Condition mismatch (failed HOLD inspection does not match condition disposition=ACCEPT).
    await _set_waive_definition(
        db_session, tenant_id, steps=None, condition={"disposition": "ACCEPT"}, enabled=True
    )
    mismatch = await _waive(client, inspection_id)
    _assert_problem(mismatch, 409, "APPROVAL_DEFINITION_MISSING", "condition mismatch")
    await _assert_no_side_effects()

    # 4. Enabled matching definition with empty steps -> fail closed (generic gate guard).
    await _set_waive_definition(db_session, tenant_id, steps=[], condition={}, enabled=True)
    empty_steps = await _waive(client, inspection_id)
    _assert_problem(empty_steps, 409, "APPROVAL_DEFINITION_MISSING", "empty steps definition")
    await _assert_no_side_effects()

    # 4b. The same generic guard makes holds fail closed on an empty-step QUALITY_HOLD definition.
    await db_session.execute(
        text(
            "UPDATE platform.approval_definition SET steps = '[]'::jsonb "
            "WHERE tenant_id = :t AND document_type = 'QUALITY_HOLD'"
        ),
        {"t": tenant_id},
    )
    hold_position = [
        {
            "item_id": str(seeded["item_id"]),
            "location_id": str(seeded["location_id"]),
            "inventory_status_id": str(seeded["available_status"]),
            "qty": "1",
        }
    ]
    hold_resp = await client.post(
        f"/api/v1/quality/inspections/{inspection_id}/hold",
        json={"positions": hold_position},
        headers=idem(),
    )
    _assert_problem(hold_resp, 409, "APPROVAL_DEFINITION_MISSING", "hold empty steps")
    hold_requests = (
        await db_session.execute(
            select(platform_models.metadata.tables["platform.approval_request"]).where(
                platform_models.metadata.tables["platform.approval_request"].c.tenant_id == tenant_id,
                platform_models.metadata.tables["platform.approval_request"].c.document_type == "QUALITY_HOLD",
            )
        )
    ).mappings().all()
    assert hold_requests == []

    # 4c. And other gate callers (claim override) fail closed on an empty-step definition too.
    from app.core.approval_gate import ensure_document_approval

    await _set_waive_definition(
        db_session, tenant_id, steps=None, condition={}, enabled=True
    )  # restore valid WAIVE definition for the final step
    await db_session.execute(
        platform_models.approval_definition.insert().values(
            id=uuid4(),
            tenant_id=tenant_id,
            document_type="WARRANTY_CLAIM_OVERRIDE",
            name="Empty claim override definition",
            condition={},
            steps=[],
            is_enabled=True,
            priority=100,
        )
    )
    with pytest.raises(HTTPException) as claim_exc:
        await ensure_document_approval(
            db_session,
            tenant_id,
            document_type="WARRANTY_CLAIM_OVERRIDE",
            document_id=str(uuid4()),
            requested_by=str(seeded["requester_id"]),
            context={},
        )
    assert claim_exc.value.status_code == 409
    assert claim_exc.value.detail["code"] == "APPROVAL_DEFINITION_MISSING"

    # 5. A valid single-step admin definition still yields PENDING -> approve -> WAIVED (no regression).
    pending = await _waive(client, inspection_id)
    assert pending.status_code == 200, pending.text
    request_id = pending.json()["inspection"]["approval_request_id"]
    approved = await _decide(client, request_id, "APPROVE", approver=True)
    assert approved.status_code == 200, approved.text
    waived = await _waive(client, inspection_id, approval_ref=request_id)
    assert waived.status_code == 200, waived.text
    assert waived.json()["inspection"]["status"] == "WAIVED"
    assert waived.json()["inspection"]["approval_ref"] == request_id


async def test_waiver_operator_toggle_quality_settings_and_admin_setting_path(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """Operators can inspect/flip the effective compat flag via quality settings and admin settings."""
    tenant_id = seeded["tenant_id"]
    initial = await client.get("/api/v1/quality/settings")
    assert initial.status_code == 200, initial.text
    assert initial.json()["settings"]["waiver_external_ref_enabled"] is True  # missing row -> compat

    # PATCH /quality/settings false -> strict mode effective immediately.
    patched = await client.patch(
        "/api/v1/quality/settings",
        json={"waiver_external_ref_enabled": False},
        headers=idem(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["settings"]["waiver_external_ref_enabled"] is False
    assert (await client.get("/api/v1/quality/settings")).json()["settings"]["waiver_external_ref_enabled"] is False

    plan = await _pending_plan(client, seeded)
    strict_inspection = await _failed_inspection(client, seeded, plan["id"])
    arbitrary = await _waive(client, strict_inspection["id"], approval_ref="APPROVAL-EXT")
    _assert_problem(arbitrary, 409, "APPROVAL_REF_INVALID", "strict after settings PATCH")
    pending = await _waive(client, strict_inspection["id"])
    assert pending.status_code == 200 and pending.json()["inspection"]["approval_status"] == "PENDING"

    # PATCH back to true -> compat mode effective immediately (external ref accepted verbatim).
    patched_true = await client.patch(
        "/api/v1/quality/settings",
        json={"waiver_external_ref_enabled": True},
        headers=idem(),
    )
    assert patched_true.status_code == 200, patched_true.text
    assert patched_true.json()["settings"]["waiver_external_ref_enabled"] is True
    compat_inspection = await _failed_inspection(client, seeded, plan["id"])
    waived = await _waive(client, compat_inspection["id"], approval_ref="EXTERNAL-OK")
    assert waived.status_code == 200, waived.text
    assert waived.json()["inspection"]["approval_ref"] == "EXTERNAL-OK"

    # Legacy string-encoded rows still coerce correctly ("false" -> strict, "true" -> compat).
    await _put_setting(db_session, tenant_id, "false", value_type="BOOLEAN")
    assert (await client.get("/api/v1/quality/settings")).json()["settings"]["waiver_external_ref_enabled"] is False
    await _put_setting(db_session, tenant_id, " true ", value_type="boolean")
    assert (await client.get("/api/v1/quality/settings")).json()["settings"]["waiver_external_ref_enabled"] is True

    # Malformed explicit rows fail closed (strict) instead of falling back to compat-on.
    await _put_setting(db_session, tenant_id, "maybe", value_type="boolean")
    assert (await client.get("/api/v1/quality/settings")).json()["settings"]["waiver_external_ref_enabled"] is False
    malformed_inspection = await _failed_inspection(client, seeded, plan["id"])
    malformed = await _waive(client, malformed_inspection["id"], approval_ref="EXTERNAL-MALFORMED")
    _assert_problem(malformed, 409, "APPROVAL_REF_INVALID", "malformed setting fails closed strict")
