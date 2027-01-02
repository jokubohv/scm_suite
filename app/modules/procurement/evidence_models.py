"""Explicit receiving selections. Clients can submit observations, never the verdict."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=38, decimal_places=12)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Check(_Input):
    key: Label
    scope: Literal["LINE", "DETAIL"] = "LINE"
    unit: Label | None = None
    expected: Label | None = None
    minimum: Decimal | None = None
    maximum: Decimal | None = None

    @model_validator(mode="after")
    def criteria(self) -> Self:
        if (self.expected is None) == (self.minimum is None and self.maximum is None):
            raise ValueError("specify one expected value or numeric limits")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum exceeds maximum")
        return self


class Position(_Input):
    slot: Label
    item_id: UUID
    quantity: Quantity = Decimal(1)
    require_serial: bool = False


class RequirementChecks(_Input):
    attribute_codes: list[Label] = Field(default_factory=list, max_length=100)
    checks: list[Check] = Field(default_factory=list, max_length=100)
    components: list[Position] = Field(default_factory=list, max_length=100)
    bom_revision_id: UUID | None = None
    certificates: list[Label] = Field(default_factory=list, max_length=50)
    inspection_plan_id: UUID | None = None

    @model_validator(mode="after")
    def structure(self) -> Self:
        if bool(self.components) != bool(self.bom_revision_id):
            raise ValueError("installed positions require a BOM revision and vice versa")
        if any(c.require_serial and c.quantity != 1 for c in self.components):
            raise ValueError("each serialized position must have quantity one")
        for names in (
            [c.key for c in self.checks] + self.attribute_codes,
            [p.slot for p in self.components],
            self.certificates,
        ):
            if len(names) != len(set(names)):
                raise ValueError("duplicate check, slot or certificate")
        return self


class Observation(_Input):
    key: Label
    value: Label
    unit: Label | None = None


class Installed(_Input):
    slot: Label
    item_id: UUID
    quantity: Quantity = Decimal(1)
    serial: Label | None = None
    lot: Label | None = None


class ReviewedCertificate(_Input):
    """External original reviewed by the authenticated quality user."""

    key: Label
    issuer: Label
    reference: Label
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    valid_until: date


class EvidenceInput(_Input):
    version: int = Field(gt=0)
    line_id: UUID
    detail_id: UUID | None = None
    observations: list[Observation] = Field(default_factory=list, max_length=100)
    installed: list[Installed] = Field(default_factory=list, max_length=100)
    certificates: list[ReviewedCertificate] = Field(default_factory=list, max_length=50)
    reinspect: bool = False

    @model_validator(mode="after")
    def scope(self) -> Self:
        if not (self.observations or self.certificates or self.installed or self.reinspect):
            raise ValueError("provide evidence or request reinspection")
        if any(c.serial and c.quantity != 1 for c in self.installed):
            raise ValueError("each installed serial must have quantity one")
        return self
