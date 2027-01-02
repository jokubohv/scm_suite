"""Bridge the purchased receipt to the existing inspection workflow without exposing internal results."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.errors import ValidationFailed
from app.modules.quality.errors import QualityError
from app.modules.quality.service import QualityService, validate_result_row


async def freeze_plan(db: AsyncSession, tenant_id: UUID, item_id: UUID, plan_id: UUID) -> dict[str, Any]:
    quality = QualityService(db)
    try:
        await quality.require_enabled(tenant_id)
        plan = await quality.get_plan(tenant_id, plan_id)
        spec = await quality.get_spec(tenant_id, plan["quality_spec_id"])
    except QualityError as exc:
        raise ValidationFailed(exc.message, code=exc.code) from exc
    if not (
        plan["is_active"]
        and plan["inspection_type"] == "INCOMING"
        and spec["status"] == "ACTIVE"
        and plan["item_id"] == str(item_id) == spec["item_id"]
        and (not spec["effective_from"] or spec["effective_from"] <= date.today())
        and (not spec["effective_to"] or spec["effective_to"] >= date.today())
        and plan["sampling_method"] == "FULL"
        and plan["sample_size"] == 1
        and all(line["sample_size_override"] in (None, 1) for line in plan["lines"])
    ):
        raise ValidationFailed("choose an active incoming full inspection for this item with one result per check")
    required = {line["id"] for line in spec["lines"] if line["is_required"]}
    selected = {line["quality_spec_line_id"] for line in plan["lines"] if line["is_required"]}
    if not selected or not required.issubset(selected):
        raise ValidationFailed("inspection plan must cover all mandatory specification lines")
    return {
        "plan_id": plan["id"],
        "version": plan["version"],
        "spec_id": spec["id"],
        "spec_version": spec["spec_version"],
        "lines": [line for line in spec["lines"] if line["id"] in selected],
    }


async def start_incoming(
    db: AsyncSession, tenant_id: UUID, actor_id: UUID, receipt: dict, line: dict, detail: dict
) -> str:
    try:
        row = await QualityService(db).create_inspection_on_demand(
            tenant_id=tenant_id,
            actor_id=actor_id,
            controlled_receipt=True,
            values={
                "inspection_plan_id": line["policy"]["inspection_plan_id"],
                "source_entity_id": receipt["id"],
                "item_id": line["item_id"],
                "location_id": line.get("location_id") or receipt["location_id"],
                "lot_id": detail.get("lot_id"),
                "serial_id": detail.get("serial_id"),
            },
        )
    except QualityError as exc:
        raise ValidationFailed(exc.message, code=exc.code) from exc
    return str(row["id"])


async def inspection_status(
    db: AsyncSession, tenant_id: UUID, receipt: dict, line: dict, detail: dict, inspection_id: str, *, lock: bool
) -> str:
    """Require the actual linked decision plus complete passing coverage of the frozen plan."""
    quality = QualityService(db)
    plan = line["policy"]["inspection"]
    try:
        if receipt["status"] != "POSTED":
            await quality.require_enabled(tenant_id)
        inspection = await quality.get_inspection(tenant_id, inspection_id, lock=lock)
        if inspection["status"] in {"PENDING", "IN_PROGRESS"}:
            return "PENDING"
        if (
            inspection["status"] != "PASSED"
            or inspection["disposition"] != "ACCEPT"
            or inspection["spec_version"] != plan["spec_version"]
            or inspection["inspection_plan_id"] != plan["plan_id"]
            or inspection["source_entity_type"] != "CONTROLLED_RECEIPT"
            or inspection["source_entity_id"] != receipt["id"]
            or inspection["item_id"] != line["item_id"]
            or inspection["location_id"] != (line["location_id"] or receipt["location_id"])
            or inspection["serial_id"] != detail.get("serial_id")
            or inspection["lot_id"] != detail.get("lot_id")
        ):
            return "FAILED"
        results = {r["quality_spec_line_id"]: r for r in inspection["results"]}
        if len(results) != len(inspection["results"]):
            return "FAILED"
        for criterion in plan["lines"]:
            result = results.get(criterion["id"])
            if not result or not result["is_pass"] or not validate_result_row(result, criterion)["is_pass"]:
                return "FAILED"
            if criterion["target_value_text"] and result["measured_value_text"] != criterion["target_value_text"]:
                return "FAILED"
    except QualityError:
        return "FAILED"
    return "PASSED"


async def cancel_open_incoming(
    db: AsyncSession,
    tenant_id: UUID,
    actor_id: UUID | str | None,
    receipt_id: UUID,
    inspection_id: str,
) -> None:
    """Cancel only the linked pending work. A completed inspection remains part of the history."""
    quality = QualityService(db)
    try:
        row = await quality.get_inspection(tenant_id, inspection_id, lock=True)
        if row["source_entity_type"] != "CONTROLLED_RECEIPT" or row["source_entity_id"] != str(receipt_id):
            raise ValidationFailed("incoming inspection does not belong to the receipt")
        if row["status"] in {"PENDING", "IN_PROGRESS"}:
            await quality.cancel_inspection(
                tenant_id=tenant_id, inspection_id=inspection_id, actor_id=actor_id, reason="Receiving count voided"
            )
    except QualityError as exc:
        raise ValidationFailed(exc.message, code=exc.code) from exc
