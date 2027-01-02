"""Views for the published item controls, PO snapshot and receipt checklist."""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.modules.item_master.tracking import TrackingMode
from app.modules.procurement.evidence_models import Check, Position, RequirementChecks


class VoidCount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class ReceivingSummary(BaseModel):
    item_id: UUID
    tracking: TrackingMode
    checks: list[Check]
    components: list[Position]
    certificates: list[str]
    inspection_plan_id: UUID | None
    bom_revision_id: UUID | None


class LineRequirements(ReceivingSummary):
    revision: int


class OrderRequirements(BaseModel):
    purchase_order_id: UUID
    preview: bool
    lines: dict[UUID, LineRequirements]


class ResolvedRequirements(ReceivingSummary):
    item_type: str
    attribute_codes: list[str]
    specifications: dict[str, Any]
    engineering: dict[str, Any] | None = None
    inspection: dict[str, Any] | None = None
    selection: RequirementChecks | None = None


class CurrentRequirements(BaseModel):
    revision: int
    policy: ResolvedRequirements | None
    created_at: datetime | None = None
    created_by: UUID | None = None


class RequirementsPreview(BaseModel):
    revision: int
    policy: ResolvedRequirements
    preview: str


class RequirementsPublished(BaseModel):
    revision: int
    policy: ResolvedRequirements
    id: UUID


class ReceiptCheck(BaseModel):
    line_id: UUID
    detail_id: UUID | None
    serial_id: UUID | None
    lot_id: UUID | None
    kind: str
    key: str
    status: str
    expected: dict[str, Any] | None = None
    observed: dict[str, Any] | None = None
    evidence_id: UUID | None = None
    inspection_id: UUID | None = None


class ReceiptChecks(BaseModel):
    receipt_id: UUID
    version: int
    checks: list[ReceiptCheck]
    accepted: bool
