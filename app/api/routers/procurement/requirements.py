"""Opt-in receiving requirements and evidence for local purchase orders."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.deps import DbDep, PrincipalDep, require_scope
from app.api.routers.procurement.access import require_session
from app.api.schemas import receiving as views
from app.api.schemas.procurement import ReceiptOut
from app.modules.procurement import receiving_policy as rules
from app.modules.procurement.evidence_models import EvidenceInput
from app.modules.procurement.service import ProcurementService

MANAGE = "procurement.receiving.manage"
TECH = "manufacturing.compat.manage"
ITEM = "/items/{item_id}/receiving-requirements"
RECEIPT = "/item-receipts/{receipt_id}"


async def _enabled(db: DbDep, principal: PrincipalDep) -> None:
    await ProcurementService(db, principal.tenant_id)._require_enabled()


async def _evidence_access(principal: PrincipalDep, body: EvidenceInput) -> EvidenceInput:
    # This must run before an idempotent replay, including when an inspector lost their grant.
    if body.certificates or body.reinspect:
        await require_scope("quality.inspect")(principal)
    return body


def register(router: APIRouter, scopes: dict[tuple[str, str], str]) -> None:
    def endpoint(method: str, path: str, model: type[BaseModel], scope: str, *additional: str):
        scopes[method, "/api/v1" + path] = scope
        required = [scope, *additional]
        return router.api_route(
            path,
            methods=[method],
            response_model=model,
            response_model_exclude_unset=True,
            openapi_extra={"x-required-scopes": required},
            dependencies=[
                Depends(require_session),
                Depends(require_scope(scope, related=additional)),
                *([Depends(_enabled)] if method != "GET" else []),
            ],
        )

    @endpoint("GET", ITEM, views.CurrentRequirements, MANAGE, TECH)
    async def receiving_requirements(db: DbDep, principal: PrincipalDep, item_id: UUID):
        return await rules.current_policy(ProcurementService(db, principal.tenant_id), item_id)

    @endpoint("POST", ITEM + "/preview", views.RequirementsPreview, MANAGE, TECH)
    async def preview_receiving_requirements(
        db: DbDep, principal: PrincipalDep, item_id: UUID, body: rules.PolicyDraft
    ):
        return await rules.preview_or_publish(
            ProcurementService(db, principal.tenant_id), item_id, principal.app_user_id, body
        )

    @endpoint("POST", ITEM + "/publish", views.RequirementsPublished, MANAGE, TECH)
    async def publish_receiving_requirements(
        db: DbDep, principal: PrincipalDep, item_id: UUID, body: rules.PolicyPublish
    ):
        return await rules.preview_or_publish(
            ProcurementService(db, principal.tenant_id), item_id, principal.app_user_id, body
        )

    @endpoint("GET", "/purchase-orders/{po_id}/receiving-requirements", views.OrderRequirements, "procurement.po.read")
    async def purchase_receiving_requirements(db: DbDep, principal: PrincipalDep, po_id: UUID):
        service = ProcurementService(db, principal.tenant_id)
        po = await service._require_row("purchase_order", po_id, "purchase order")
        draft = po["status"] in {"DRAFT", "PENDING_APPROVAL"}
        if draft and po["po_type"] != "BLANKET":
            lines = {
                r["line_id"]: {**r["policy"], "revision": r["revision"]}
                for r in await rules.proposed_lines(service, po_id)
            }
        else:
            lines = await rules.controlled_lines(db, principal.tenant_id, po_id)
        return {"purchase_order_id": po_id, "preview": draft, "lines": lines}

    @endpoint("GET", RECEIPT + "/checks", views.ReceiptChecks, "procurement.receipt.read")
    async def read_receiving_checks(db: DbDep, principal: PrincipalDep, receipt_id: UUID):
        from app.modules.procurement.receiving_evidence import read_checks

        return await read_checks(db, principal.tenant_id, receipt_id)

    @endpoint("POST", RECEIPT + "/checks", views.ReceiptChecks, "procurement.receipt.write")
    async def save_receiving_checks(
        db: DbDep, principal: PrincipalDep, receipt_id: UUID, body: Annotated[EvidenceInput, Depends(_evidence_access)]
    ):
        """Recording certificate reviews and requesting reinspection additionally require quality.inspect."""
        from app.modules.procurement.receiving_evidence import record_checks

        return await record_checks(db, principal.tenant_id, receipt_id, principal.app_user_id, body)

    @endpoint("POST", RECEIPT + "/void", ReceiptOut, "procurement.receipt.reverse")
    async def void_pending_count(db: DbDep, principal: PrincipalDep, receipt_id: UUID, body: views.VoidCount):
        from app.modules.procurement.receipt_controls import void_receipt

        return await void_receipt(
            ProcurementService(db, principal.tenant_id), receipt_id, principal.app_user_id, body.reason
        )
