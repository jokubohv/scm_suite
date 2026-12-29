"""FS-04 ↔ FS-00 declarative approvals bridge for inventory worksheets.

No schema change: the worksheet→approval-request link is stored in ``platform.document_link``
(``link_type=WORKSHEET_APPROVAL_REQUEST``, ``from=INVENTORY_WORKSHEET``, ``to=APPROVAL_REQUEST``).
Requests are created/completed through the existing FS-00
:class:`app.core.approvals.ApprovalService` in the caller's transaction; worksheet approve/reject
only proceed once the linked request reaches the expected decision (approve only when APPROVED).
This mirrors ``app/modules/counts/approvals.py`` for FS-07 counts.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import approvals as fs00
from app.core.document_links import create_document_link, require_source_document_type
from app.core.models import platform as p
from app.modules.inventory_ledger.errors import (
    ApprovalActorRequired,
    ApprovalDefinitionMissing,
    ApprovalRequestMissing,
    ApprovalTerminal,
    LedgerError,
    ledger_error,
)

DOCUMENT_TYPE = "INVENTORY_WORKSHEET"
LINK_TYPE = "WORKSHEET_APPROVAL_REQUEST"


def _tenant_uuid(tenant_id: uuid.UUID | str) -> uuid.UUID:
    return tenant_id if isinstance(tenant_id, uuid.UUID) else uuid.UUID(str(tenant_id))


def _id_uuid(value: uuid.UUID | str) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _definition_matches(definitions: list[dict[str, Any]], context: dict[str, Any]) -> bool:
    for definition in definitions:
        if fs00.match_condition(definition.get("condition"), context):
            return True
    return False


async def find_linked_request(
    session: AsyncSession, tenant_id: uuid.UUID | str, worksheet_id: uuid.UUID | str
) -> str | None:
    table = p.metadata.tables["platform.document_link"]
    requests = p.metadata.tables["platform.approval_request"]
    result = await session.execute(
        select(table.c.to_id)
        .select_from(
            table.join(
                requests,
                and_(requests.c.tenant_id == table.c.tenant_id, requests.c.id == table.c.to_id),
            )
        )
        .where(
            table.c.tenant_id == _tenant_uuid(tenant_id),
            table.c.link_type == LINK_TYPE,
            table.c.from_type == DOCUMENT_TYPE,
            table.c.from_id == _id_uuid(worksheet_id),
            table.c.to_type == "APPROVAL_REQUEST",
        )
        .order_by(requests.c.requested_at.desc(), table.c.created_at.desc(), table.c.id.desc())
        .limit(1)
    )
    value = result.scalar_one_or_none()
    return str(value) if value is not None else None


async def link_request(
    session: AsyncSession,
    tenant_id: uuid.UUID | str,
    worksheet_id: uuid.UUID | str,
    request_id: str,
) -> None:
    if await find_linked_request(session, tenant_id, worksheet_id) == str(request_id):
        return
    # Registry-validated, idempotent link via the shared provenance helper; the pre-check keeps the
    # one-request-per-worksheet semantics unchanged.
    await require_source_document_type(session, DOCUMENT_TYPE)
    await create_document_link(
        session,
        tenant_id=tenant_id,
        link_type=LINK_TYPE,
        from_type=DOCUMENT_TYPE,
        from_id=worksheet_id,
        to_type="APPROVAL_REQUEST",
        to_id=request_id,
    )


async def request_status(
    session: AsyncSession, tenant_id: uuid.UUID | str, request_id: str
) -> str | None:
    table = p.metadata.tables["platform.approval_request"]
    result = await session.execute(
        select(table.c.status).where(
            table.c.tenant_id == _tenant_uuid(tenant_id),
            table.c.id == _id_uuid(request_id),
        )
    )
    value = result.scalar_one_or_none()
    return str(value) if value is not None else None


async def submit_worksheet_request(
    session: AsyncSession,
    tenant_id: uuid.UUID | str,
    *,
    worksheet: Mapping[str, Any],
    requested_by: str,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create (or reuse) the FS-00 approval request for a worksheet; requires a matching definition.

    ``ApprovalService.submit`` reuses an existing request for the same document. A previously
    rejected/cancelled (terminal) request cannot be reopened; resubmitting such a worksheet raises
    ``409 APPROVAL_TERMINAL`` (void and recreate the worksheet to request approval again).
    """

    tenant = _tenant_uuid(tenant_id)
    worksheet_id = str(worksheet["id"])
    context = {
        "document_type": DOCUMENT_TYPE,
        "worksheet_type": worksheet.get("worksheet_type"),
        **(context or {}),
    }
    definitions_table = p.metadata.tables["platform.approval_definition"]
    result = await session.execute(
        select(definitions_table)
        .where(
            definitions_table.c.tenant_id == tenant,
            definitions_table.c.document_type == DOCUMENT_TYPE,
            definitions_table.c.is_enabled.is_(True),
        )
        .order_by(definitions_table.c.priority.desc(), definitions_table.c.created_at)
    )
    rows = [dict(row._mapping) for row in result]
    if not rows:
        raise ApprovalDefinitionMissing(
            "no enabled declarative approval definition exists for inventory worksheets",
            details={"document_type": DOCUMENT_TYPE},
        )
    if not _definition_matches(rows, context):
        raise ApprovalDefinitionMissing(
            "no declarative approval definition matches this worksheet",
            details={"document_type": DOCUMENT_TYPE, "context": context},
        )
    service = fs00.ApprovalService(session)
    try:
        outcome = await service.submit(
            str(tenant),
            document_type=DOCUMENT_TYPE,
            document_id=worksheet_id,
            requested_by=requested_by,
            amount_base=worksheet.get("amount_base"),
            context=context,
        )
    except Exception as exc:  # noqa: BLE001 - FS-00 raises HTTPExceptions/SecurityErrors with codes
        raise _map_approval_error(exc) from exc
    request = outcome["request"]
    if bool(outcome.get("auto_approved")):
        # A definition was required for declarative approval: auto-approval here would be silent.
        raise ApprovalDefinitionMissing(
            "worksheet approval definition resolved to auto-approval; configure an enabled definition",
            details={"request_id": str(request.get("id"))},
        )
    status = str(request.get("status") or "")
    if outcome.get("reused") and status in {"REJECTED", "CANCELLED", "APPROVED"}:
        raise ApprovalTerminal(
            f"worksheet approval request is already {status}; void and recreate the worksheet to "
            "request approval again",
            details={"approval_request_id": str(request.get("id")), "status": status},
        )
    if status != "PENDING":
        raise ApprovalDefinitionMissing(
            "worksheet approval request did not enter PENDING state; configure an enabled definition",
            details={"approval_request_id": str(request.get("id")), "status": status},
        )
    await link_request(session, tenant, worksheet_id, str(request["id"]))
    return {
        "approval_request_id": str(request["id"]),
        "status": status,
        "reused": bool(outcome.get("reused")),
        "definition_id": str(request["definition_id"]) if request.get("definition_id") else None,
    }


async def complete_worksheet_request(
    session: AsyncSession,
    tenant_id: uuid.UUID | str,
    *,
    worksheet_id: uuid.UUID | str,
    actor_id: str,
    decision: str,
    comment: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Apply an APPROVE/REJECT decision to the linked FS-00 request in this transaction."""

    tenant = _tenant_uuid(tenant_id)
    request_id = await find_linked_request(session, tenant, worksheet_id)
    if request_id is None:
        raise ApprovalRequestMissing(
            "worksheet has no linked approval request",
            details={"worksheet_id": str(worksheet_id)},
        )
    service = fs00.ApprovalService(session)
    try:
        outcome = await service.decide(
            str(tenant),
            request_id,
            actor_id=actor_id,
            decision=decision,
            comment=comment,
            idempotency_key=idempotency_key,
        )
    except Exception as exc:  # noqa: BLE001
        raise _map_approval_error(exc) from exc
    request = outcome.get("request") or outcome
    status = request.get("status") if isinstance(request, dict) else None
    return {"approval_request_id": request_id, "status": status, "approval_ok": status == "APPROVED"}


async def approval_ok_for_worksheet(
    session: AsyncSession, tenant_id: uuid.UUID | str, worksheet_id: uuid.UUID | str
) -> bool:
    """Return whether the worksheet's linked FS-00 request is APPROVED."""

    request_id = await find_linked_request(session, tenant_id, worksheet_id)
    if request_id is None:
        return False
    return await request_status(session, tenant_id, request_id) == "APPROVED"


def require_actor(actor_id: str | None) -> str:
    """Return a non-empty approver actor id or raise ``409 APPROVAL_ACTOR_REQUIRED``."""

    if actor_id is None or not str(actor_id).strip():
        raise ApprovalActorRequired(
            "approving or rejecting a worksheet with a declarative approval request requires an approver"
        )
    return str(actor_id)


def _map_approval_error(exc: Exception) -> LedgerError:
    """Map FS-00 HTTPException/SecurityError failures onto ledger problem+json codes."""

    if isinstance(exc, LedgerError):
        return exc
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        details = detail.get("details")
        return ledger_error(
            str(detail.get("message", "approval operation failed")),
            code=str(detail.get("code", "APPROVAL_ERROR")),
            http_status=int(getattr(exc, "status_code", 409) or 409),
            details=dict(details) if isinstance(details, Mapping) else None,
        )
    message = getattr(exc, "message", None) or str(exc) or "approval operation failed"
    details = getattr(exc, "details", None)
    return ledger_error(
        str(message),
        code=str(getattr(exc, "code", "APPROVAL_ERROR")),
        http_status=int(getattr(exc, "http_status", 409) or 409),
        details=dict(details) if isinstance(details, Mapping) else None,
    )


__all__ = [
    "DOCUMENT_TYPE",
    "LINK_TYPE",
    "approval_ok_for_worksheet",
    "complete_worksheet_request",
    "find_linked_request",
    "link_request",
    "request_status",
    "require_actor",
    "submit_worksheet_request",
]
