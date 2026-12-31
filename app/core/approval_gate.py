"""Domain approval gate for non-document approval types (BUG-024 quality hold, BUG-026 claim override).

Enforces the FS-00 declarative approval engine for domain controls whose setting requires approval:

* ``QUALITY_HOLD`` (FS-12 DM-QA-01 / C-11; ``inventory.quality.hold_requires_approval``)
* ``WAIVE_INSPECTION`` (FS-12 DM-QA-01 / C-11, F10/m4; bind-time waiver approval, strict mode)
* ``WARRANTY_CLAIM_OVERRIDE`` (FS-14 DM-EXT-02 / C-8; ``extensions.claims.override_requires_approval``)

Flow (one consistent contract for callers):

1. An explicit ``approval_ref`` must reference an **APPROVED** request of the expected
   ``document_type`` for this exact document in this tenant; otherwise 409 ``APPROVAL_REF_INVALID`` /
   ``APPROVAL_NOT_APPROVED``. Arbitrary self-asserted references are rejected.
2. Without a reference, the latest request for the document is inspected:
   * ``APPROVED`` -> the gate returns approved (retry after ``/approvals/{id}/actions`` applies);
   * ``PENDING`` -> the gate returns pending (caller must not mutate state);
   * missing / ``REJECTED`` / ``CANCELLED`` -> a fresh request round is submitted (requires an enabled
   matching definition; **fail closed** with 409 ``APPROVAL_DEFINITION_MISSING`` when none exists,
   when the only matching definitions have no usable approval steps, or when the definition resolves
   to auto-approval). The prior terminal request/actions are retained unchanged (append-only; see
   BUG-019 round semantics).

SoD (requester != approver) and step authorization are enforced by
:class:`app.core.approvals.ApprovalService.decide` when the request is approved through
``POST /api/v1/approvals/{id}/actions``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import approvals as fs00
from app.core.models import platform as p


def _gate_error(code: str, message: str, *, details: Mapping[str, Any] | None = None, status: int = 409) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, "details": dict(details or {})})


async def _latest_request(
    session: AsyncSession, tenant_id: UUID | str, document_type: str, document_id: str
) -> dict[str, Any] | None:
    result = await session.execute(
        select(p.approval_request)
        .where(
            p.approval_request.c.tenant_id == tenant_id,
            p.approval_request.c.document_type == document_type,
            p.approval_request.c.document_id == document_id,
        )
        .order_by(desc(p.approval_request.c.requested_at), desc(p.approval_request.c.id))
        .limit(1)
    )
    row = result.mappings().first()
    return dict(row) if row is not None else None


async def _get_request(
    session: AsyncSession, tenant_id: UUID | str, request_id: str
) -> dict[str, Any] | None:
    try:
        parsed = UUID(str(request_id))
    except (TypeError, ValueError):
        return None
    result = await session.execute(
        select(p.approval_request).where(
            p.approval_request.c.tenant_id == tenant_id,
            p.approval_request.c.id == parsed,
        )
    )
    row = result.mappings().first()
    return dict(row) if row is not None else None


async def _matching_definition_exists(
    session: AsyncSession, tenant_id: UUID | str, document_type: str, context: Mapping[str, Any]
) -> bool:
    result = await session.execute(
        select(p.approval_definition)
        .where(
            p.approval_definition.c.tenant_id == tenant_id,
            p.approval_definition.c.document_type == document_type,
            p.approval_definition.c.is_enabled.is_(True),
        )
        .order_by(p.approval_definition.c.priority.desc(), p.approval_definition.c.created_at)
    )
    for row in result.mappings().all():
        if not fs00.match_condition(row["condition"], context):
            continue
        # Fail closed on a degenerate definition: an enabled matching definition with no usable
        # approval steps (e.g. ``steps: []`` or malformed) must not resolve to auto-approval or to
        # an implicit default step. Treat it as no matching definition -> APPROVAL_DEFINITION_MISSING.
        try:
            steps = fs00.normalize_steps(row["steps"])
        except (TypeError, ValueError):
            continue
        if steps:
            return True
    return False


async def ensure_document_approval(
    session: AsyncSession,
    tenant_id: UUID | str,
    *,
    document_type: str,
    document_id: str,
    requested_by: str | None,
    approval_ref: str | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return ``{"status": "APPROVED"|"PENDING", "request_id": ..., "request": ...}``.

    Raises 409 ``APPROVAL_*`` :class:`HTTPException` when a supplied reference is invalid/not
    approved, when approval is required but no enabled definition matches (fail closed), or when the
    requester is not an active member.
    """
    if approval_ref:
        request = await _get_request(session, tenant_id, str(approval_ref))
        if request is None or str(request["document_type"]) != document_type or str(request["document_id"]) != str(document_id):
            raise _gate_error(
                "APPROVAL_REF_INVALID",
                "approval_ref does not reference a request for this document",
                details={"document_type": document_type, "document_id": str(document_id)},
            )
        status = str(request["status"])
        if status != "APPROVED":
            raise _gate_error(
                "APPROVAL_NOT_APPROVED",
                f"approval request is {status}; approve it before applying the action",
                details={"approval_request_id": str(request["id"]), "status": status},
            )
        return {"status": "APPROVED", "request_id": str(request["id"]), "request": request, "reused": True}

    latest = await _latest_request(session, tenant_id, document_type, document_id)
    if latest is not None:
        latest_status = str(latest["status"])
        if latest_status == "APPROVED":
            return {"status": "APPROVED", "request_id": str(latest["id"]), "request": latest, "reused": True}
        if latest_status == "PENDING":
            return {"status": "PENDING", "request_id": str(latest["id"]), "request": latest, "reused": True}

    actor = requested_by if requested_by else None
    if not actor:
        raise _gate_error(
            "APPROVAL_REQUESTER_REQUIRED",
            "approval is required but no authenticated requester is available",
            details={"document_type": document_type, "document_id": str(document_id)},
        )
    ctx = {"document_type": document_type, "document_id": str(document_id), **(context or {})}
    if not await _matching_definition_exists(session, tenant_id, document_type, ctx):
        raise _gate_error(
            "APPROVAL_DEFINITION_MISSING",
            "approval is required but no enabled matching approval definition exists",
            details={"document_type": document_type},
        )
    service = fs00.ApprovalService(session)
    outcome = await service.submit(
        str(tenant_id),
        document_type=document_type,
        document_id=str(document_id),
        requested_by=str(actor),
        context=ctx,
        allow_new_round=True,
    )
    request = outcome["request"]
    status = str(request.get("status") or "")
    if bool(outcome.get("auto_approved")) or status not in {"PENDING", "APPROVED"}:
        # Fail closed: a configured approval requirement must never silently auto-approve.
        raise _gate_error(
            "APPROVAL_DEFINITION_MISSING",
            "approval definition resolved without a pending approval step",
            details={"document_type": document_type, "request_id": str(request.get("id"))},
        )
    return {
        "status": status,
        "request_id": str(request["id"]),
        "request": request,
        "reused": bool(outcome.get("reused")),
    }


__all__ = ["ensure_document_approval"]
