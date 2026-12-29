"""FS-04 inventory worksheet approval/SoD, ``/refresh`` and line DTO integration tests (live DB).

Mirrors the FS-07 count approvals bridge: ``inventory.worksheet.require_approval`` defaults to true;
submitting creates/links an FS-00 approval request (``INVENTORY_WORKSHEET`` /
``WORKSHEET_APPROVAL_REQUEST``), approving completes it and enforces requester≠approver SoD, and
only an APPROVED worksheet with an APPROVED linked request may post. Also covers reject→DRAFT,
multi-step ``approval_pending``, R-11 replay for the approval/refresh routes, DRAFT ``/refresh``
snapshot re-basing (and non-DRAFT rejection), and ``WorksheetLineOut.ownership``/``uom_id``.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text

from app.api.deps import token_service
from app.core.models import platform as p
from app.core.tenant_provisioning import provision_tenant_defaults
from app.modules.inventory_ledger.facade import PostingPort
from app.tests.integration.inventory_ledger.conftest import LEDGER_SCOPES
from app.tests.utils.factories import scopes_for_role

DAY = "2026-10-23"
OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


def _idem() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


def _headers(world: dict[str, Any], key: str | None = None, **extra: str) -> dict[str, str]:
    headers = dict(world["headers"])
    headers.update(extra)
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


async def _receipt(
    port: PostingPort, world: dict[str, Any], *, qty: str = "10", unit_cost: str = "4"
) -> dict[str, Any]:
    return await port.post_receipt(
        transaction_date=DAY,
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"ws-appr-rcpt-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": qty,
                "unit_cost": unit_cost,
                "movement_type": "RECEIPT",
                "value_base": str(Decimal(qty) * Decimal(unit_cost)),
            }
        ],
    )


async def _owned_on_hand(session: Any, world: dict[str, Any]) -> Decimal:
    value = await session.execute(
        text(
            "SELECT coalesce(sum(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
            "WHERE tenant_id = :t AND item_id = :i AND location_id = :l AND ownership = 'OWNED' "
            "AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
        ),
        {"t": world["tenant_id"], "i": world["item_id"], "l": world["location_id"]},
    )
    return Decimal(str(value.scalar_one()))


async def _t08_rows(session: Any, world: dict[str, Any], worksheet_id: str) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT t.id AS transaction_id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
            "       l.movement_type, l.ownership, l.qty_base "
            "  FROM inventory_ledger.inventory_transaction t "
            "  JOIN inventory_ledger.inventory_transaction_line l "
            "    ON l.tenant_id = t.tenant_id AND l.inventory_transaction_id = t.id "
            " WHERE t.tenant_id = :t AND t.source_doc_id = :d "
            " ORDER BY t.ledger_sequence, l.line_number"
        ),
        {"t": world["tenant_id"], "d": worksheet_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _seed_definition(
    session: Any,
    tenant_id: uuid.UUID,
    *,
    name: str | None = None,
    steps: list[dict[str, Any]] | None = None,
    condition: dict[str, Any] | None = None,
    priority: int = 100,
    is_enabled: bool = True,
) -> uuid.UUID:
    definition_id = uuid.uuid4()
    await session.execute(
        p.approval_definition.insert().values(
            id=definition_id,
            tenant_id=tenant_id,
            document_type="INVENTORY_WORKSHEET",
            name=name or f"Worksheet approval {uuid.uuid4().hex[:8]}",
            condition=condition or {},
            steps=steps or [{"step": 1, "name": "Worksheet approval", "mode": "SEQUENTIAL"}],
            is_enabled=is_enabled,
            priority=priority,
        )
    )
    await session.flush()
    return definition_id


async def _seed_member(
    session: Any,
    tenant_id: uuid.UUID,
    *,
    label: str = "approver",
    role_code: str | None = None,
) -> dict[str, Any]:
    identity_id, app_user_id = uuid.uuid4(), uuid.uuid4()
    email = f"ws-{label}-{uuid.uuid4().hex[:8]}@test.local"
    await session.execute(
        text(
            "INSERT INTO platform.user_identity (id, email, display_name, status, created_at, updated_at, version) "
            "VALUES (:id, :email, :label, 'ACTIVE', now(), now(), 1)"
        ),
        {"id": identity_id, "email": email, "label": label},
    )
    await session.execute(
        text(
            "INSERT INTO platform.app_user "
            "  (id, tenant_id, identity_id, email, display_name, status, membership_status, token_version, "
            "   is_service_account, created_at, updated_at, version) "
            "VALUES (:id, :t, :identity, :email, :label, 'ACTIVE', 'ACTIVE', 0, false, now(), now(), 1)"
        ),
        {"id": app_user_id, "t": tenant_id, "identity": identity_id, "email": email, "label": label},
    )
    if role_code is not None:
        role_id = uuid.uuid4()
        await session.execute(
            p.role.insert().values(
                id=role_id,
                tenant_id=tenant_id,
                code=role_code,
                name=role_code,
                is_system=False,
                is_template=False,
                is_editable=True,
            )
        )
        await session.execute(
            p.user_role.insert().values(
                tenant_id=tenant_id,
                user_id=app_user_id,
                role_id=role_id,
            )
        )
    await session.flush()
    return {"app_user_id": app_user_id, "identity_id": identity_id}


def _auth_headers(
    member: dict[str, Any], world: dict[str, Any], *, scopes: frozenset[str] | None = None
) -> dict[str, str]:
    """Issue a real bearer token for a seeded member (role template scopes or the ledger set)."""
    token, _claims = token_service().issue_access_token(
        identity_id=str(member["identity_id"]),
        app_user_id=str(member["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=scopes if scopes is not None else LEDGER_SCOPES,
    )
    return {"Authorization": f"Bearer {token}"}


async def _set_require_approval(session: Any, world: dict[str, Any], enabled: bool) -> None:
    await session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (:id, :t, 'inventory', 'worksheet.require_approval', CAST(:value AS jsonb), 'boolean', false) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = EXCLUDED.value, "
            "value_type = EXCLUDED.value_type"
        ),
        {"id": uuid.uuid4(), "t": world["tenant_id"], "value": "true" if enabled else "false"},
    )
    await session.flush()


async def _create_worksheet(
    client: Any,
    world: dict[str, Any],
    *,
    new_qty: str = "15",
    key: str | None = None,
    line_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    line = {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "new_qty": new_qty,
        "unit_cost": "4",
        **(line_extra or {}),
    }
    response = await client.post(
        "/api/v1/inventory-worksheets",
        json={"transaction_date": DAY, "memo": "worksheet approval test", "lines": [line]},
        headers=_headers(world, key or uuid.uuid4().hex),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _submit(client: Any, world: dict[str, Any], worksheet_id: str, *, key: str | None = None) -> Any:
    return await client.post(
        f"/api/v1/inventory-worksheets/{worksheet_id}/submit",
        headers=_headers(world, key or uuid.uuid4().hex),
    )


async def _approve(
    client: Any,
    world: dict[str, Any],
    worksheet_id: str,
    *,
    key: str | None = None,
    headers: dict[str, str] | None = None,
    **body: Any,
) -> Any:
    base = dict(headers if headers is not None else world["headers"])
    if key is not None:
        base["Idempotency-Key"] = key
    return await client.post(
        f"/api/v1/inventory-worksheets/{worksheet_id}/approve",
        json=body,
        headers=base,
    )


async def _reject(
    client: Any,
    world: dict[str, Any],
    worksheet_id: str,
    *,
    reason: str = "miscount",
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    base = dict(headers if headers is not None else world["headers"])
    if key is not None:
        base["Idempotency-Key"] = key
    return await client.post(
        f"/api/v1/inventory-worksheets/{worksheet_id}/reject",
        json={"reason": reason},
        headers=base,
    )


async def _post(client: Any, world: dict[str, Any], worksheet_id: str, *, key: str | None = None) -> Any:
    return await client.post(
        f"/api/v1/inventory-worksheets/{worksheet_id}/post",
        headers=_headers(world, key or uuid.uuid4().hex),
    )


async def _refresh(
    client: Any,
    world: dict[str, Any],
    worksheet_id: str,
    *,
    version: int | None = None,
    if_match: str | None = None,
    key: str | None = None,
) -> Any:
    headers = _headers(world, key or uuid.uuid4().hex)
    if if_match is not None:
        headers["If-Match"] = if_match
    elif version is not None:
        headers["If-Match"] = str(version)
    return await client.post(f"/api/v1/inventory-worksheets/{worksheet_id}/refresh", headers=headers)


async def _request_for(session: Any, tenant_id: uuid.UUID, worksheet_id: str) -> dict[str, Any] | None:
    row = (
        await session.execute(
            select(p.approval_request).where(
                p.approval_request.c.tenant_id == tenant_id,
                p.approval_request.c.document_type == "INVENTORY_WORKSHEET",
                p.approval_request.c.document_id == uuid.UUID(worksheet_id),
            )
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def _events(session: Any, tenant_id: uuid.UUID, event_type: str, aggregate_id: str) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(p.outbox_event).where(
            p.outbox_event.c.tenant_id == tenant_id,
            p.outbox_event.c.event_type == event_type,
            p.outbox_event.c.aggregate_id == uuid.UUID(aggregate_id),
        )
    )
    return [dict(row) for row in rows.mappings().all()]


# --------------------------------------------------------------------------- approval flow ----


async def test_default_require_approval_workflow_submit_approve_post(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _seed_definition(db_session, world["tenant_id"])
    approver = await _seed_member(db_session, world["tenant_id"])
    approver_headers = _auth_headers(approver, world)
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")

    worksheet = await _create_worksheet(ledger_client, world, new_qty="15")
    assert worksheet["status"] == "DRAFT"
    assert worksheet["approval_request_id"] is None
    worksheet_id = worksheet["id"]

    submitted = await _submit(ledger_client, world, worksheet_id)
    assert submitted.status_code == 200, submitted.text
    submitted_body = submitted.json()
    assert submitted_body["status"] == "PENDING_APPROVAL"
    request_id = submitted_body["approval_request_id"]
    assert request_id is not None
    assert submitted_body["version"] == worksheet["version"] + 1

    request = await _request_for(db_session, world["tenant_id"], worksheet_id)
    assert request is not None
    assert str(request["id"]) == request_id
    assert request["status"] == "PENDING"
    assert request["document_type"] == "INVENTORY_WORKSHEET"
    assert str(request["requested_by"]) == str(world["app_user_id"])
    link = (
        await db_session.execute(
            select(p.document_link.c.link_type, p.document_link.c.from_type, p.document_link.c.from_id,
                   p.document_link.c.to_type, p.document_link.c.to_id).where(
                p.document_link.c.tenant_id == world["tenant_id"],
                p.document_link.c.to_id == uuid.UUID(request_id),
            )
        )
    ).mappings().one()
    assert link["link_type"] == "WORKSHEET_APPROVAL_REQUEST"
    assert link["from_type"] == "INVENTORY_WORKSHEET"
    assert link["from_id"] == uuid.UUID(worksheet_id)
    assert link["to_type"] == "APPROVAL_REQUEST"

    detail = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet_id}", headers=world["headers"])).json()
    assert detail["status"] == "PENDING_APPROVAL"
    assert detail["approval_request_id"] == request_id
    assert len(await _events(db_session, world["tenant_id"], "worksheet.submitted", worksheet_id)) == 1

    # PENDING_APPROVAL cannot post; no T-08 is written.
    premature = await _post(ledger_client, world, worksheet_id)
    assert premature.status_code == 409, premature.text
    assert premature.json()["code"] == "INVALID_STATE_TRANSITION"
    assert await _t08_rows(db_session, world, worksheet_id) == []
    assert await _owned_on_hand(db_session, world) == Decimal("10")

    approved = await _approve(
        ledger_client, world, worksheet_id, headers=approver_headers, comment="counted ok"
    )
    assert approved.status_code == 200, approved.text
    approved_body = approved.json()
    assert approved_body["status"] == "APPROVED"
    assert approved_body["approval_request_id"] == request_id
    assert approved_body["approval_status"] == "APPROVED"
    assert approved_body["approval_pending"] is False
    assert approved_body["auto_posted"] is False

    request_after = await _request_for(db_session, world["tenant_id"], worksheet_id)
    assert request_after is not None and request_after["status"] == "APPROVED"
    actions = (
        await db_session.execute(
            select(p.approval_action.c.decision, p.approval_action.c.actor_id, p.approval_action.c.comment).where(
                p.approval_action.c.approval_request_id == uuid.UUID(request_id)
            )
        )
    ).mappings().all()
    assert [(row["decision"], str(row["actor_id"]), row["comment"]) for row in actions] == [
        ("APPROVE", str(approver["app_user_id"]), "counted ok")
    ]
    detail = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet_id}", headers=world["headers"])).json()
    assert detail["status"] == "APPROVED"
    assert detail["version"] == submitted_body["version"] + 1
    assert len(await _events(db_session, world["tenant_id"], "worksheet.approved", worksheet_id)) == 1

    posted = await _post(ledger_client, world, worksheet_id)
    assert posted.status_code == 200, posted.text
    assert posted.json()["transaction_id"]
    assert await _owned_on_hand(db_session, world) == Decimal("15")
    rows = await _t08_rows(db_session, world, worksheet_id)
    assert len(rows) == 1
    assert rows[0]["transaction_type"] == "T-08"
    assert rows[0]["movement_type"] == "WORKSHEET"
    assert rows[0]["ownership"] == "OWNED"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("5")
    final = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet_id}", headers=world["headers"])).json()
    assert final["status"] == "POSTED"
    assert final["posted_transaction_id"] == posted.json()["transaction_id"]


async def test_direct_post_rejected_when_approval_required(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(ledger_client, world, new_qty="15")

    posted = await _post(ledger_client, world, worksheet["id"])
    assert posted.status_code == 409, posted.text
    assert posted.json()["code"] == "INVALID_STATE_TRANSITION"
    assert await _t08_rows(db_session, world, worksheet["id"]) == []
    assert await _owned_on_hand(db_session, world) == Decimal("10")
    current = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()
    assert current["status"] == "DRAFT"


async def test_approved_worksheet_requires_approved_request_to_post(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """A stale/direct-SQL APPROVED status without an APPROVED linked request cannot post."""
    await _seed_definition(db_session, world["tenant_id"])
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")

    # APPROVED row with no linked approval request at all.
    no_request = await _create_worksheet(ledger_client, world, new_qty="15")
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_worksheet SET status = 'APPROVED' "
            "WHERE tenant_id = :t AND id = :id"
        ),
        {"t": world["tenant_id"], "id": uuid.UUID(no_request["id"])},
    )
    blocked = await _post(ledger_client, world, no_request["id"])
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["code"] == "APPROVAL_REQUIRED"
    assert await _t08_rows(db_session, world, no_request["id"]) == []

    # APPROVED row whose linked request is still PENDING (approval bypassed).
    pending_request = await _create_worksheet(ledger_client, world, new_qty="15")
    submitted = await _submit(ledger_client, world, pending_request["id"])
    assert submitted.status_code == 200, submitted.text
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_worksheet SET status = 'APPROVED' "
            "WHERE tenant_id = :t AND id = :id"
        ),
        {"t": world["tenant_id"], "id": uuid.UUID(pending_request["id"])},
    )
    blocked_pending = await _post(ledger_client, world, pending_request["id"])
    assert blocked_pending.status_code == 409, blocked_pending.text
    assert blocked_pending.json()["code"] == "APPROVAL_REQUIRED"
    assert await _t08_rows(db_session, world, pending_request["id"]) == []
    assert await _owned_on_hand(db_session, world) == Decimal("10")


async def test_missing_approval_definition_returns_409(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    worksheet = await _create_worksheet(ledger_client, world)
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 409, submitted.text
    assert submitted.json()["code"] == "APPROVAL_DEFINITION_MISSING"
    current = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()
    assert current["status"] == "DRAFT"
    assert current["approval_request_id"] is None
    assert await _request_for(db_session, world["tenant_id"], worksheet["id"]) is None
    links = (
        await db_session.execute(
            select(p.document_link.c.id).where(
                p.document_link.c.tenant_id == world["tenant_id"],
                p.document_link.c.link_type == "WORKSHEET_APPROVAL_REQUEST",
            )
        )
    ).all()
    assert links == []

    # A definition whose condition does not match the ABSOLUTE worksheet also fails closed.
    await _seed_definition(
        db_session,
        world["tenant_id"],
        condition={"worksheet_type": "INCREMENTAL"},
        name="Non-matching worksheet approval",
    )
    still_missing = await _submit(ledger_client, world, worksheet["id"])
    assert still_missing.status_code == 409, still_missing.text
    assert still_missing.json()["code"] == "APPROVAL_DEFINITION_MISSING"
    assert (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()["status"] == "DRAFT"


async def test_self_approval_rejected_sod_and_state_unchanged(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _seed_definition(db_session, world["tenant_id"])
    other = await _seed_member(db_session, world["tenant_id"], label="other")
    other_headers = _auth_headers(other, world)
    worksheet = await _create_worksheet(ledger_client, world)
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 200, submitted.text
    pending_version = submitted.json()["version"]
    request_id = submitted.json()["approval_request_id"]

    # Actor is always the authenticated principal (the requester) -> HARD SoD conflict.
    self_approval = await _approve(ledger_client, world, worksheet["id"], comment="self approval")
    assert self_approval.status_code == 409, self_approval.text
    assert self_approval.json()["code"] == "SOD_CONFLICT"

    # An unbound approved_by override is not part of the API and is rejected (422) rather than
    # letting the requester name another member as the approver.
    spoofed = await _approve(
        ledger_client,
        world,
        worksheet["id"],
        approved_by=str(other["app_user_id"]),
        comment="spoofed approver",
    )
    assert spoofed.status_code == 422, spoofed.text
    assert spoofed.json()["code"] == "VALIDATION_ERROR"

    current = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()
    assert current["status"] == "PENDING_APPROVAL"
    assert current["version"] == pending_version
    request = await _request_for(db_session, world["tenant_id"], worksheet["id"])
    assert request is not None and request["status"] == "PENDING"
    actions = (
        await db_session.execute(
            select(p.approval_action.c.id).where(
                p.approval_action.c.approval_request_id == uuid.UUID(request_id)
            )
        )
    ).all()
    assert actions == []

    # The same request can still be approved by a genuinely different authenticated member.
    approved = await _approve(
        ledger_client, world, worksheet["id"], headers=other_headers, comment="ok"
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"
    actions = (
        await db_session.execute(
            select(p.approval_action.c.decision, p.approval_action.c.actor_id).where(
                p.approval_action.c.approval_request_id == uuid.UUID(request_id)
            )
        )
    ).mappings().all()
    assert [(row["decision"], str(row["actor_id"])) for row in actions] == [
        ("APPROVE", str(other["app_user_id"]))
    ]


async def test_reject_completes_request_and_returns_worksheet_to_draft(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _seed_definition(db_session, world["tenant_id"])
    approver = await _seed_member(db_session, world["tenant_id"])
    approver_headers = _auth_headers(approver, world)
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(ledger_client, world)
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 200, submitted.text
    request_id = submitted.json()["approval_request_id"]

    # The requester cannot reject their own request either (same FS-00 SoD).
    self_reject = await _reject(ledger_client, world, worksheet["id"], reason="self reject")
    assert self_reject.status_code == 409, self_reject.text
    assert self_reject.json()["code"] == "SOD_CONFLICT"
    assert (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()["status"] == "PENDING_APPROVAL"

    rejected = await _reject(
        ledger_client,
        world,
        worksheet["id"],
        reason="miscount",
        headers=approver_headers,
    )
    assert rejected.status_code == 200, rejected.text
    rejected_body = rejected.json()
    assert rejected_body["status"] == "DRAFT"
    assert rejected_body["approval_request_id"] == request_id
    assert rejected_body["approval_status"] == "REJECTED"
    assert rejected_body["reason"] == "miscount"

    request = await _request_for(db_session, world["tenant_id"], worksheet["id"])
    assert request is not None and request["status"] == "REJECTED"
    actions = (
        await db_session.execute(
            select(p.approval_action.c.decision, p.approval_action.c.comment).where(
                p.approval_action.c.approval_request_id == uuid.UUID(request_id)
            )
        )
    ).mappings().all()
    assert [(row["decision"], row["comment"]) for row in actions] == [("REJECT", "miscount")]
    detail = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()
    assert detail["status"] == "DRAFT"
    assert len(await _events(db_session, world["tenant_id"], "worksheet.rejected", worksheet["id"])) == 1

    # The rejected DRAFT cannot post and cannot be resubmitted against the terminal request.
    blocked = await _post(ledger_client, world, worksheet["id"])
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["code"] == "INVALID_STATE_TRANSITION"
    resubmitted = await _submit(ledger_client, world, worksheet["id"])
    assert resubmitted.status_code == 409, resubmitted.text
    assert resubmitted.json()["code"] == "APPROVAL_TERMINAL"
    assert (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()["status"] == "DRAFT"

    # Documented recovery: void the rejected worksheet and create a fresh one (new approval request).
    voided = await ledger_client.post(
        f"/api/v1/inventory-worksheets/{worksheet['id']}/void",
        json={"reason": "rejected; recreate"},
        headers=_headers(world, uuid.uuid4().hex),
    )
    assert voided.status_code == 200, voided.text
    replacement = await _create_worksheet(ledger_client, world, new_qty="15")
    replacement_submit = await _submit(ledger_client, world, replacement["id"])
    assert replacement_submit.status_code == 200, replacement_submit.text
    replacement_request = replacement_submit.json()["approval_request_id"]
    assert replacement_request is not None and replacement_request != request_id
    replacement_approve = await _approve(
        ledger_client, world, replacement["id"], headers=approver_headers
    )
    assert replacement_approve.status_code == 200, replacement_approve.text
    assert replacement_approve.json()["status"] == "APPROVED"
    replacement_post = await _post(ledger_client, world, replacement["id"])
    assert replacement_post.status_code == 200, replacement_post.text
    assert await _owned_on_hand(db_session, world) == Decimal("15")


async def test_setting_false_allows_direct_post_and_informational_submit(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _set_require_approval(db_session, world, False)
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")

    # Direct DRAFT post remains allowed when the tenant opts out.
    draft = await _create_worksheet(ledger_client, world, new_qty="15")
    posted = await _post(ledger_client, world, draft["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, world) == Decimal("15")

    # Submit stays informational (no approval request) and PENDING_APPROVAL may still post.
    second = await _create_worksheet(ledger_client, world, new_qty="20")
    submitted = await _submit(ledger_client, world, second["id"])
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "PENDING_APPROVAL"
    assert submitted.json()["approval_request_id"] is None
    requests = (
        await db_session.execute(
            select(p.approval_request.c.id).where(
                p.approval_request.c.tenant_id == world["tenant_id"],
                p.approval_request.c.document_type == "INVENTORY_WORKSHEET",
            )
        )
    ).all()
    assert requests == []
    posted_second = await _post(ledger_client, world, second["id"])
    assert posted_second.status_code == 200, posted_second.text
    assert await _owned_on_hand(db_session, world) == Decimal("20")
    assert len(await _t08_rows(db_session, world, second["id"])) == 1


async def test_multistep_approval_returns_approval_pending_until_final_step(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _seed_definition(
        db_session,
        world["tenant_id"],
        name="Two-step worksheet approval",
        steps=[
            {"step": 1, "name": "Step 1", "mode": "SEQUENTIAL"},
            {"step": 2, "name": "Step 2", "mode": "SEQUENTIAL"},
        ],
    )
    approver = await _seed_member(db_session, world["tenant_id"])
    approver_headers = _auth_headers(approver, world)
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(ledger_client, world, new_qty="15")
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 200, submitted.text
    pending_version = submitted.json()["version"]
    request_id = submitted.json()["approval_request_id"]

    first = await _approve(ledger_client, world, worksheet["id"], headers=approver_headers)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["status"] == "PENDING_APPROVAL"
    assert first_body["approval_pending"] is True
    assert first_body["approval_status"] == "PENDING"
    assert first_body["approval_request_id"] == request_id
    current = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()
    assert current["status"] == "PENDING_APPROVAL"
    assert current["version"] == pending_version
    request = await _request_for(db_session, world["tenant_id"], worksheet["id"])
    assert request is not None and request["status"] == "PENDING"
    assert int(request["current_step"]) == 2
    premature = await _post(ledger_client, world, worksheet["id"])
    assert premature.status_code == 409, premature.text
    assert premature.json()["code"] == "INVALID_STATE_TRANSITION"

    final = await _approve(ledger_client, world, worksheet["id"], headers=approver_headers)
    assert final.status_code == 200, final.text
    assert final.json()["status"] == "APPROVED"
    assert final.json()["approval_pending"] is False
    request_after = await _request_for(db_session, world["tenant_id"], worksheet["id"])
    assert request_after is not None and request_after["status"] == "APPROVED"
    posted = await _post(ledger_client, world, worksheet["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, world) == Decimal("15")


async def test_approve_replay_idempotency_and_missing_key(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _seed_definition(db_session, world["tenant_id"])
    approver = await _seed_member(db_session, world["tenant_id"])
    approver_headers = _auth_headers(approver, world)
    worksheet = await _create_worksheet(ledger_client, world)
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 200, submitted.text
    request_id = submitted.json()["approval_request_id"]

    missing = await ledger_client.post(
        f"/api/v1/inventory-worksheets/{worksheet['id']}/approve",
        json={},
        headers=approver_headers | OMIT,
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()["status"] == "PENDING_APPROVAL"

    key = uuid.uuid4().hex
    first = await _approve(ledger_client, world, worksheet["id"], key=key, headers=approver_headers)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "APPROVED"
    replay = await _approve(ledger_client, world, worksheet["id"], key=key, headers=approver_headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    actions = (
        await db_session.execute(
            select(p.approval_action.c.id).where(
                p.approval_action.c.approval_request_id == uuid.UUID(request_id)
            )
        )
    ).all()
    assert len(actions) == 1
    detail = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()
    assert detail["version"] == submitted.json()["version"] + 1

    conflict = await _approve(
        ledger_client, world, worksheet["id"], key=key, headers=approver_headers, comment="different"
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()["status"] == "APPROVED"


async def test_approve_auto_post_posts_t08_in_same_request(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _seed_definition(db_session, world["tenant_id"])
    approver = await _seed_member(db_session, world["tenant_id"])
    approver_headers = _auth_headers(approver, world)
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(ledger_client, world, new_qty="15")
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 200, submitted.text

    key = uuid.uuid4().hex
    approved = await _approve(
        ledger_client,
        world,
        worksheet["id"],
        key=key,
        headers=approver_headers,
        auto_post=True,
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"
    assert body["auto_posted"] is True
    assert body["approval_status"] == "APPROVED"
    assert body["transaction_id"] and body["transaction_id"] == body["posted_transaction_id"]
    assert await _owned_on_hand(db_session, world) == Decimal("15")
    rows = await _t08_rows(db_session, world, worksheet["id"])
    assert len(rows) == 1 and Decimal(str(rows[0]["qty_base"])) == Decimal("5")
    detail = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}", headers=world["headers"])).json()
    assert detail["status"] == "POSTED"
    assert detail["posted_transaction_id"] == body["transaction_id"]

    replay = await _approve(
        ledger_client,
        world,
        worksheet["id"],
        key=key,
        headers=approver_headers,
        auto_post=True,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    assert len(await _t08_rows(db_session, world, worksheet["id"])) == 1


async def test_provisioned_default_worksheet_approval_is_usable_by_real_admin_role(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """MAJOR-1: the default provisioned definition authorizes a role that actually holds
    ``inventory.worksheet.approve`` (admin); real admin token approves, warehouse_operator is
    denied by scope. Also pins the pre-existing FS-07 count default role residual (unchanged)."""
    await provision_tenant_defaults(db_session, world["tenant_id"])

    admin = await _seed_member(db_session, world["tenant_id"], label="admin", role_code="admin")
    admin_headers = _auth_headers(admin, world, scopes=scopes_for_role("admin"))
    operator = await _seed_member(
        db_session, world["tenant_id"], label="operator", role_code="warehouse_operator"
    )
    operator_headers = _auth_headers(operator, world, scopes=scopes_for_role("warehouse_operator"))
    assert "inventory.worksheet.approve" in scopes_for_role("admin")
    assert "inventory.worksheet.approve" not in scopes_for_role("warehouse_operator")

    # Pre-existing counts default intentionally left unchanged (pre-existing FS-07 residual): its
    # step names warehouse_operator, which cannot hold inventory.count.approve.
    count_definition = (
        await db_session.execute(
            select(p.approval_definition.c.steps).where(
                p.approval_definition.c.tenant_id == world["tenant_id"],
                p.approval_definition.c.document_type == "INVENTORY_COUNT",
            )
        )
    ).scalar_one()
    assert count_definition[0]["roles"] == ["warehouse_operator"]

    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(ledger_client, world)
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "PENDING_APPROVAL"
    request = await _request_for(db_session, world["tenant_id"], worksheet["id"])
    assert request is not None and request["definition_id"] is not None
    definition = (
        await db_session.execute(
            select(
                p.approval_definition.c.document_type,
                p.approval_definition.c.name,
                p.approval_definition.c.steps,
            ).where(
                p.approval_definition.c.tenant_id == world["tenant_id"],
                p.approval_definition.c.id == request["definition_id"],
            )
        )
    ).mappings().one()
    assert definition["document_type"] == "INVENTORY_WORKSHEET"
    assert definition["name"] == "Default inventory worksheet approval"
    assert definition["steps"][0]["roles"] == ["admin"]

    # A real warehouse_operator token fails at the route scope before step authorization.
    denied = await _approve(ledger_client, world, worksheet["id"], headers=operator_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["code"] == "FORBIDDEN_SCOPE"

    # A real admin token (role=admin, admin template scopes) satisfies both the route scope and the
    # default definition's step role authorization.
    approved = await _approve(
        ledger_client, world, worksheet["id"], headers=admin_headers, comment="admin approval"
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"
    request_after = await _request_for(db_session, world["tenant_id"], worksheet["id"])
    assert request_after is not None and request_after["status"] == "APPROVED"
    actions = (
        await db_session.execute(
            select(p.approval_action.c.decision, p.approval_action.c.actor_id).where(
                p.approval_action.c.approval_request_id == uuid.UUID(str(request["id"]))
            )
        )
    ).mappings().all()
    assert [(row["decision"], str(row["actor_id"])) for row in actions] == [
        ("APPROVE", str(admin["app_user_id"]))
    ]
    posted = await _post(ledger_client, world, worksheet["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, world) == Decimal("15")


# --------------------------------------------------------------------------- /refresh ----------


async def test_refresh_resnapshots_draft_and_rejects_non_draft(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await _seed_definition(db_session, world["tenant_id"])
    approver = await _seed_member(db_session, world["tenant_id"])
    approver_headers = _auth_headers(approver, world)
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(ledger_client, world, new_qty="15")
    worksheet_id = worksheet["id"]
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("10")
    await _receipt(port, world, qty="3", unit_cost="4")  # live on-hand becomes 13

    # Malformed/zero/negative/star If-Match values -> 422 PRECONDITION_INVALID, no refresh.
    for bad in ("abc", "0", "-1", "*", 'W/"', '"3'):
        malformed = await _refresh(ledger_client, world, worksheet_id, if_match=bad)
        assert malformed.status_code == 422, (bad, malformed.text)
        assert malformed.json()["code"] == "PRECONDITION_INVALID"
    still_draft = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet_id}", headers=world["headers"])).json()
    assert still_draft["version"] == worksheet["version"]
    assert Decimal(str(still_draft["lines"][0]["system_qty"])) == Decimal("10")

    # Weak ETag is accepted; same Idempotency-Key + same request replays the stored response.
    key = uuid.uuid4().hex
    refreshed = await _refresh(ledger_client, world, worksheet_id, if_match='W/"1"', key=key)
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["status"] == "DRAFT"
    assert body["version"] == worksheet["version"] + 1
    assert Decimal(str(body["lines"][0]["system_qty"])) == Decimal("13")
    assert Decimal(str(body["lines"][0]["variance_qty"])) == Decimal("2")
    line_version = (
        await db_session.execute(
            text(
                "SELECT version FROM inventory_ledger.inventory_worksheet_line "
                "WHERE tenant_id = :t AND inventory_worksheet_id = :w"
            ),
            {"t": world["tenant_id"], "w": uuid.UUID(worksheet_id)},
        )
    ).scalar_one()
    assert int(line_version) >= 2
    assert len(await _events(db_session, world["tenant_id"], "worksheet.refreshed", worksheet_id)) == 1

    replay = await _refresh(ledger_client, world, worksheet_id, if_match='W/"1"', key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    unchanged = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet_id}", headers=world["headers"])).json()
    assert unchanged["version"] == body["version"]

    # A fresh key with the stale ETag is rejected 412; the optional header is enforced when supplied.
    stale = await _refresh(ledger_client, world, worksheet_id, if_match='"1"')
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    after_stale = (await ledger_client.get(f"/api/v1/inventory-worksheets/{worksheet_id}", headers=world["headers"])).json()
    assert after_stale["version"] == body["version"]

    # Quoted ETag is accepted; absent header still works and bumps the version again.
    quoted = await _refresh(ledger_client, world, worksheet_id, if_match='"2"')
    assert quoted.status_code == 200, quoted.text
    assert quoted.json()["version"] == body["version"] + 1
    again = await _refresh(ledger_client, world, worksheet_id)
    assert again.status_code == 200, again.text
    assert again.json()["version"] == quoted.json()["version"] + 1
    assert Decimal(str(again.json()["lines"][0]["system_qty"])) == Decimal("13")
    assert Decimal(str(again.json()["lines"][0]["variance_qty"])) == Decimal("2")

    # Non-DRAFT states cannot refresh: PENDING_APPROVAL, APPROVED, POSTED.
    submitted = await _submit(ledger_client, world, worksheet_id)
    assert submitted.status_code == 200, submitted.text
    blocked_pending = await _refresh(ledger_client, world, worksheet_id, version=submitted.json()["version"])
    assert blocked_pending.status_code == 409, blocked_pending.text
    assert blocked_pending.json()["code"] == "INVALID_STATE_TRANSITION"

    approved = await _approve(ledger_client, world, worksheet_id, headers=approver_headers)
    assert approved.status_code == 200, approved.text
    blocked_approved = await _refresh(ledger_client, world, worksheet_id)
    assert blocked_approved.status_code == 409, blocked_approved.text
    assert blocked_approved.json()["code"] == "INVALID_STATE_TRANSITION"

    posted = await _post(ledger_client, world, worksheet_id)
    assert posted.status_code == 200, posted.text
    blocked_posted = await _refresh(ledger_client, world, worksheet_id)
    assert blocked_posted.status_code == 409, blocked_posted.text
    assert blocked_posted.json()["code"] == "INVALID_STATE_TRANSITION"
    assert await _owned_on_hand(db_session, world) == Decimal("15")


async def test_refresh_after_reject_resnapshots_draft(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """Reject returns a worksheet to DRAFT, where /refresh is allowed again."""
    await _seed_definition(db_session, world["tenant_id"])
    approver = await _seed_member(db_session, world["tenant_id"])
    approver_headers = _auth_headers(approver, world)
    worksheet = await _create_worksheet(ledger_client, world, new_qty="15")
    submitted = await _submit(ledger_client, world, worksheet["id"])
    assert submitted.status_code == 200, submitted.text
    rejected = await _reject(ledger_client, world, worksheet["id"], reason="recount", headers=approver_headers)
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "DRAFT"
    refreshed = await _refresh(ledger_client, world, worksheet["id"])
    # /refresh on the DRAFT returned by reject re-snapshots the lines and bumps the version.
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["status"] == "DRAFT"


# --------------------------------------------------------------------------- line DTO ---------


async def test_worksheet_line_out_exposes_ownership_and_uom_id(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    base_uom_id = (
        await db_session.execute(
            text("SELECT base_uom_id FROM item_master.item WHERE tenant_id = :t AND id = :i"),
            {"t": world["tenant_id"], "i": world["item_id"]},
        )
    ).scalar_one()
    assert base_uom_id is not None

    created = await _create_worksheet(ledger_client, world, new_qty="15")
    line = created["lines"][0]
    assert line["ownership"] == "OWNED"
    assert line["uom_id"] == str(base_uom_id)
    assert line["variance_qty"] is not None

    fetched = (await ledger_client.get(f"/api/v1/inventory-worksheets/{created['id']}", headers=world["headers"])).json()
    assert fetched["lines"][0]["ownership"] == "OWNED"
    assert fetched["lines"][0]["uom_id"] == str(base_uom_id)

    # PATCH replacement lines are repopulated identically.
    patched = await ledger_client.patch(
        f"/api/v1/inventory-worksheets/{created['id']}",
        json={
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]),
                    "new_qty": "12",
                    "unit_cost": "4",
                }
            ]
        },
        headers=_headers(world, uuid.uuid4().hex, **{"If-Match": str(created["version"])}),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["lines"][0]["ownership"] == "OWNED"
    assert patched.json()["lines"][0]["uom_id"] == str(base_uom_id)

    # Explicit hidden line uom_id is accepted and preserved.
    explicit = await _create_worksheet(
        ledger_client, world, new_qty="12", line_extra={"uom_id": str(base_uom_id)}
    )
    assert explicit["lines"][0]["uom_id"] == str(base_uom_id)

    # Legacy rows with NULL uom_id remain readable through the DTO (null, not an error).
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_worksheet_line SET uom_id = NULL "
            "WHERE tenant_id = :t AND inventory_worksheet_id = :w"
        ),
        {"t": world["tenant_id"], "w": uuid.UUID(created["id"])},
    )
    legacy = (await ledger_client.get(f"/api/v1/inventory-worksheets/{created['id']}", headers=world["headers"])).json()
    assert legacy["lines"][0]["uom_id"] is None
    assert legacy["lines"][0]["ownership"] == "OWNED"
    assert Decimal(str(legacy["lines"][0]["variance_qty"])) == Decimal(str(legacy["lines"][0]["new_qty"])) - Decimal(
        str(legacy["lines"][0]["system_qty"])
    )
