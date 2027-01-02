"""Published receiving rules are immutable. Approved PO lines reference the exact revision."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.item_master.tracking import tracking_mode
from app.modules.procurement.errors import InvalidStateTransition, NotFound, ValidationFailed
from app.modules.procurement.evidence_models import RequirementChecks

if TYPE_CHECKING:
    from app.modules.procurement.service import ProcurementService


class PolicyDraft(RequirementChecks):
    revision: int = Field(ge=0)


class PolicyPublish(PolicyDraft):
    preview: str = Field(pattern="^[a-f0-9]{64}$")


async def has_policy(db: AsyncSession, tenant_id: UUID | str, item_id: UUID | str) -> bool:
    return bool(
        await db.scalar(
            text(
                "SELECT 1 FROM procurement.receiving_requirement_revision WHERE tenant_id=:tenant AND item_id=:item LIMIT 1"
            ),
            {"tenant": tenant_id, "item": item_id},
        )
    )


async def current_policy(service: ProcurementService, item_id: UUID) -> dict[str, Any]:
    await service._item(item_id)
    row = await service._one(
        "SELECT revision,policy,created_at,created_by FROM procurement.receiving_requirement_revision "
        "WHERE tenant_id=:tenant_id AND item_id=:item ORDER BY revision DESC LIMIT 1",
        item=item_id,
    )
    return row or {"revision": 0, "policy": None}


async def _resolve(service: ProcurementService, item_id: UUID, rules: RequirementChecks) -> dict[str, Any]:
    from app.modules.procurement.receiving_evidence import freeze_checks

    item = await service._item(item_id)
    if not item["is_active"] or not item["can_stock"]:
        raise ValidationFailed("Receiving requirements need an active stock item")
    mode = await tracking_mode(service.session, service.tenant_id, item_id)
    if rules.components and mode not in {"SERIAL", "BOTH"}:
        raise ValidationFailed("Installed components require a serialized parent")
    if not (
        rules.components or rules.inspection_plan_id or rules.attribute_codes or rules.certificates or rules.checks
    ):
        raise ValidationFailed("Select at least one incoming requirement")
    if mode != "NONE" and not await service._flag("inventory.numbered.enabled"):
        raise InvalidStateTransition("Enable numbered inventory for tracked receipts")
    return {
        **await freeze_checks(service.session, service.tenant_id, item_id, rules),
        "item_id": str(item_id),
        "item_type": item["item_type_code"],
        "tracking": mode,
    }


async def preview_or_publish(
    service: ProcurementService,
    item_id: UUID,
    actor_id: str,
    data: PolicyDraft,
) -> dict[str, Any]:
    publish = isinstance(data, PolicyPublish)
    if publish:
        # Serialize first publication as well as concurrent upgrades, even with no policy row yet.
        await service._exec(
            "SELECT id FROM item_master.item WHERE tenant_id=:tenant_id AND id=:item FOR UPDATE", item=item_id
        )
    current = await current_policy(service, item_id)
    if current["revision"] != data.revision:
        raise InvalidStateTransition("Reload the current receiving revision", code="STALE_PREVIEW")
    rules = RequirementChecks.model_validate(data.model_dump(exclude={"revision", "preview"}))
    resolved = await _resolve(service, item_id, rules)
    selection = rules.model_dump(mode="json")
    revision = data.revision + 1
    payload = json.dumps([str(service.tenant_id), str(actor_id), revision, selection, resolved], sort_keys=True)
    preview = hashlib.sha256(payload.encode()).hexdigest()
    if not isinstance(data, PolicyPublish):
        return {"preview": preview, "revision": revision, "policy": resolved}
    if preview != data.preview:
        raise InvalidStateTransition("Requirements changed. Review before publishing", code="STALE_PREVIEW")
    row = await service._one(
        "INSERT INTO procurement.receiving_requirement_revision(id,tenant_id,item_id,revision,policy,created_by) "
        "VALUES(gen_random_uuid(),:tenant_id,:item,:revision,CAST(:policy AS jsonb),:actor) RETURNING id",
        item=item_id,
        revision=revision,
        policy=json.dumps({**resolved, "selection": selection}),
        actor=actor_id,
    )
    assert row
    await service._audit(
        "receiving_requirements.published",
        "procurement.receiving_requirement_revision",
        row["id"],
        {"item_id": str(item_id), "revision": revision},
        actor_id,
    )
    return {"id": row["id"], "revision": revision, "policy": resolved}


async def controlled_lines(
    db: AsyncSession,
    tenant_id: UUID | str,
    po_id: UUID | str | None,
) -> dict[str, dict[str, Any]]:
    if not po_id:
        return {}
    rows = await db.execute(
        text("""
        SELECT l.id, r.revision, r.policy FROM procurement.purchase_order_line l
        JOIN procurement.po_line_receiving_snapshot s ON s.tenant_id=l.tenant_id AND s.purchase_order_line_id=l.id
        JOIN procurement.receiving_requirement_revision r ON r.tenant_id=s.tenant_id AND r.id=s.requirement_id
        WHERE l.tenant_id=:tenant AND l.purchase_order_id=:po
    """),
        {"tenant": tenant_id, "po": po_id},
    )
    return {str(r.id): {**r.policy, "revision": r.revision} for r in rows}


async def lock_for_approval(service: ProcurementService, po_id: Any) -> dict[str, Any]:
    po = await service._one(
        "SELECT * FROM procurement.purchase_order WHERE tenant_id=:tenant_id AND id=:po FOR UPDATE", po=po_id
    )
    if not po:
        raise NotFound("purchase order not found")
    return po


async def proposed_lines(service: ProcurementService, po_id: Any) -> list[dict[str, Any]]:
    return await service._all(
        """
        SELECT l.id AS line_id, l.item_id, r.id AS requirement_id, r.revision,r.policy
        FROM procurement.purchase_order_line l
        JOIN LATERAL (
            SELECT id,revision,policy FROM procurement.receiving_requirement_revision
            WHERE tenant_id=l.tenant_id AND item_id=l.item_id ORDER BY revision DESC LIMIT 1
        ) r ON true
        WHERE l.tenant_id=:tenant_id AND l.purchase_order_id=:po
          AND NOT EXISTS (SELECT 1 FROM procurement.supplier_order o
                          WHERE o.tenant_id=l.tenant_id AND o.purchase_order_id=l.purchase_order_id)
        ORDER BY l.item_id,l.id
    """,
        po=po_id,
    )


async def pin_requirements(service: ProcurementService, po: dict[str, Any], actor_id: Any) -> None:
    if po["po_type"] == "BLANKET":
        return
    lines = await proposed_lines(service, po["id"])
    # Validate all lines first. The same immutable record supplies checks for each partial receipt.
    resolved_items: set[str] = set()
    for row in lines:
        item = row["item_id"]
        if item in resolved_items:
            continue
        resolved_items.add(item)
        selection = RequirementChecks.model_validate(row["policy"]["selection"])
        effective = await _resolve(service, UUID(item), selection)
        if {**effective, "selection": row["policy"]["selection"]} != row["policy"]:
            raise InvalidStateTransition("Review changed requirements before approval", code="STALE_RECEIVING_POLICY")
    for row in lines:
        await service._exec(
            "INSERT INTO procurement.po_line_receiving_snapshot"
            "(id,tenant_id,purchase_order_line_id,requirement_id,created_by) "
            "VALUES(gen_random_uuid(),:tenant_id,:line,:requirement,:actor)",
            line=row["line_id"],
            requirement=row["requirement_id"],
            actor=actor_id,
        )


async def guard_raw_receipt(db: AsyncSession, tenant_id: str, payload: dict[str, Any]) -> None:
    """Generic transaction authority cannot stand in for acceptance of a controlled purchase."""
    if target := payload.get("reversal_of_transaction_id"):
        await guard_raw_reversal(db, tenant_id, target)
    posting = str(payload.get("posting_type") or payload.get("transaction_type")).upper()
    source = (payload.get("source_doc_type") or "").strip()
    if posting not in ("T-01", "T-02") and source != "ITEM_RECEIPT":
        return
    # Check the source separately. A client can submit a movement for a different SKU.
    if source == "ITEM_RECEIPT" and payload.get("source_doc_id"):
        await _guard_reference(db, tenant_id, receipt_id=payload["source_doc_id"])
    items = {row["item_id"] for row in (payload.get("movements") or payload.get("lines") or []) if row.get("item_id")}
    if items and await db.scalar(
        text(
            "SELECT 1 FROM procurement.receiving_requirement_revision "
            "WHERE tenant_id=:tenant AND item_id=ANY(CAST(:items AS uuid[])) LIMIT 1"
        ),
        {"tenant": tenant_id, "items": list(items)},
    ):
        raise InvalidStateTransition("Use the purchase receipt and its checks", code="CONTROLLED_RECEIPT")


async def guard_raw_reversal(db: AsyncSession, tenant_id: str, transaction_id: str) -> None:
    try:
        target = UUID(transaction_id)
    except ValueError:
        # The ledger owns the existing validation error for malformed transaction IDs.
        return
    await _guard_reference(db, tenant_id, transaction_id=target)


async def _guard_reference(
    db: AsyncSession, tenant_id: str, *, receipt_id: str | None = None, transaction_id: UUID | None = None
) -> None:
    if await db.scalar(
        text("""
        SELECT 1 FROM procurement.item_receipt r
        JOIN procurement.item_receipt_line l ON l.tenant_id=r.tenant_id AND l.item_receipt_id=r.id
        JOIN procurement.po_line_receiving_snapshot s ON s.tenant_id=l.tenant_id
            AND s.purchase_order_line_id=l.purchase_order_line_id
        WHERE r.tenant_id=:tenant AND
            (r.id=:receipt OR r.posted_transaction_id=:txn OR r.reversal_transaction_id=:txn) LIMIT 1
    """),
        {"tenant": tenant_id, "receipt": receipt_id, "txn": transaction_id},
    ):
        raise InvalidStateTransition("Use procurement for controlled receipts and reversals", code="CONTROLLED_RECEIPT")
