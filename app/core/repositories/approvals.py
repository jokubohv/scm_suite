"""Approval definitions and request read/write queries (FS-00)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import audit_correlation
from app.core.models import platform as models


def _row(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in dict(row._mapping).items():
        if hasattr(value, "isoformat"):
            out[key] = value.isoformat()
        elif hasattr(value, "hex") and not isinstance(value, str):
            out[key] = str(value)
        else:
            out[key] = value
    return out


async def list_definitions(session: AsyncSession, tenant_id: str, document_type: str | None = None) -> list[dict[str, Any]]:
    table = models.metadata.tables["platform.approval_definition"]
    query = select(table).where(table.c.tenant_id == tenant_id)
    if document_type:
        query = query.where(table.c.document_type == document_type)
    result = await session.execute(query.order_by(desc(table.c.priority), table.c.name))
    return [_row(r) for r in result]


async def create_definition(session: AsyncSession, tenant_id: str, payload: dict[str, Any], created_by: str) -> dict[str, Any]:
    """Insert an approval definition (BUG-004).

    ``platform.approval_definition`` has an application-generated UUID primary key, no
    ``created_by``/``updated_by`` columns and a NOT NULL ``condition`` (default ``{}``). ``created_by``
    is kept in the signature for callers but is not persisted (audit records the actor).
    """
    table = models.metadata.tables["platform.approval_definition"]
    stmt = table.insert().values(
        id=uuid4(),
        tenant_id=tenant_id,
        document_type=payload["document_type"],
        name=payload["name"],
        condition=dict(payload.get("condition") or {}),
        steps=list(payload.get("steps") or []),
        priority=payload.get("priority", 100),
        is_enabled=payload.get("is_enabled", True),
    ).returning(table)
    result = await session.execute(stmt)
    created = _row(result.one())
    # RULE-PLAT-01 / m9: creating an approval definition is a configuration write and must leave an
    # audit trail (resource_type ``approval_definition``), in the same transaction as the insert.
    audit_table = models.metadata.tables["platform.audit_event"]
    event_id = uuid4()
    actor_id = None
    if created_by:
        try:
            actor_id = created_by if isinstance(created_by, UUID) else UUID(str(created_by))
        except (TypeError, ValueError):
            actor_id = None
    await session.execute(
        audit_table.insert().values(
            id=event_id,
            tenant_id=tenant_id,
            event_id=event_id,
            actor_type="USER" if actor_id else "SYSTEM",
            actor_id=actor_id,
            action="approval_definition.created",
            resource_type="approval_definition",
            resource_id=str(created["id"]),
            diff={
                "document_type": created["document_type"],
                "name": created["name"],
                "priority": created["priority"],
                "is_enabled": created["is_enabled"],
                "step_count": len(created.get("steps") or []),
            },
            source="API",
            **audit_correlation(),
        )
    )
    return created


async def list_requests(
    session: AsyncSession,
    tenant_id: str,
    *,
    status: str | None = None,
    document_type: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    table = models.metadata.tables["platform.approval_request"]
    query = select(table).where(table.c.tenant_id == tenant_id)
    if status:
        query = query.where(table.c.status == status)
    if document_type:
        query = query.where(table.c.document_type == document_type)
    result = await session.execute(query.order_by(desc(table.c.requested_at)).limit(limit))
    return [_row(r) for r in result]


async def get_request(session: AsyncSession, tenant_id: str, request_id: str) -> dict[str, Any] | None:
    requests = models.metadata.tables["platform.approval_request"]
    actions = models.metadata.tables["platform.approval_action"]
    result = await session.execute(select(requests).where(requests.c.tenant_id == tenant_id, requests.c.id == request_id))
    row = result.one_or_none()
    if row is None:
        return None
    payload: dict[str, Any] = {"request": _row(row), "steps": [], "actions": []}
    action_rows = await session.execute(select(actions).where(actions.c.tenant_id == tenant_id, actions.c.approval_request_id == request_id).order_by(actions.c.decided_at))
    payload["actions"] = [_row(r) for r in action_rows]
    return payload
