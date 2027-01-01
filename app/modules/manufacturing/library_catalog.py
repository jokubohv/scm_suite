"""Validated, portable library manifests. None of the templates write tenant data on startup."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.item_master.taxonomy import ITEM_TYPE_CODES

Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f]+$")
]


def _exact_number(value: Decimal) -> Decimal:
    """Reject silent rounding in NUMERIC(38,12), including beyond the Decimal context."""
    if not value.is_finite() or value.adjusted() >= 26:
        raise ValueError("Number exceeds NUMERIC(38,12)")
    if not value:
        return Decimal(0)
    parts = value.as_tuple()
    exponent = int(parts.exponent)
    if exponent < -12 and any(parts.digits[exponent + 12 :]):
        raise ValueError("Use at most twelve decimal places")
    return value


Bound = Annotated[Decimal, AfterValidator(_exact_number)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AttributeSpec(StrictModel):
    code: Code
    name: Label
    data_type: Literal["TEXT", "NUMERIC", "BOOL", "SELECT"]
    is_required: bool = False
    unit: Label | None = None
    minimum: Bound | None = None
    maximum: Bound | None = None
    choices: list[Label] = Field(default_factory=list, max_length=100)
    applicable_item_types: list[Label] = Field(default_factory=list, max_length=len(ITEM_TYPE_CODES))

    @model_validator(mode="after")
    def check_constraints(self) -> Self:
        if bool(self.choices) != (self.data_type == "SELECT") or len(set(self.choices)) != len(self.choices):
            raise ValueError("Provide distinct choices for SELECT fields only")
        if self.data_type != "NUMERIC" and any(v is not None for v in (self.unit, self.minimum, self.maximum)):
            raise ValueError("Units and bounds require NUMERIC")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Minimum exceeds maximum")
        if set(self.applicable_item_types).difference(ITEM_TYPE_CODES):
            raise ValueError("Unknown item type")
        return self


class AttributeGroup(StrictModel):
    code: Code
    name: Label
    fields: list[AttributeSpec] = Field(min_length=1, max_length=50)


class LibraryTemplate(StrictModel):
    name: Label
    version: int = Field(ge=1, le=2147483647, strict=True)
    groups: list[AttributeGroup] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def distinct_codes(self) -> Self:
        codes = [f.code for g in self.groups for f in g.fields]
        if len(codes) > 250 or len(codes) != len(set(codes)) or len({g.code for g in self.groups}) != len(self.groups):
            raise ValueError("Use unique group and field codes and up to 250 fields per library")
        return self


class FieldOverride(StrictModel):
    label: Label | None = None
    is_required: bool | None = None


class GroupSelection(StrictModel):
    group_code: Code
    category_id: UUID
    overrides: dict[Code, FieldOverride] = Field(default_factory=dict, max_length=50)


class LibrarySelection(StrictModel):
    code: Code
    custom: LibraryTemplate | None = None
    selections: list[GroupSelection] = Field(default_factory=list, max_length=30)


class ApplyLibrary(LibrarySelection):
    preview_token: str = Field(pattern="^[a-f0-9]{64}$")


def _field(
    code: str,
    name: str,
    kind: str = "TEXT",
    *,
    unit: str | None = None,
    minimum: int | None = None,
    choices: tuple[str, ...] = (),
    required: bool = False,
) -> AttributeSpec:
    return AttributeSpec.model_validate(
        dict(code=code, name=name, data_type=kind, unit=unit, minimum=minimum, choices=choices, is_required=required)
    )


def _group(code: str, name: str, *fields: AttributeSpec) -> AttributeGroup:
    return AttributeGroup(code=code, name=name, fields=list(fields))


def _library(name: str, *groups: AttributeGroup) -> LibraryTemplate:
    return LibraryTemplate(name=name, version=1, groups=list(groups))


# These are optional item descriptions. A regulated operation needs its own workflow and approvals.
TEMPLATES = {
    "computing": _library(
        "Data center & computing",
        _group(
            "cpu",
            "Processors",
            _field("server_socket", "CPU socket", required=True),
            _field("server_cores", "Cores", "NUMERIC", minimum=1),
            _field("server_threads", "Threads", "NUMERIC", minimum=1),
            _field("server_clock", "Base frequency", "NUMERIC", unit="GHz", minimum=0),
            _field("server_tdp", "Thermal design power", "NUMERIC", unit="W", minimum=0),
        ),
        _group(
            "board",
            "Motherboards",
            _field("board_socket", "Socket", required=True),
            _field("server_chipset", "Chipset"),
            _field("board_form_factor", "Form factor"),
            _field("server_dimm_slots", "DIMM slots", "NUMERIC", minimum=0),
            _field("server_pcie_slots", "PCIe slots", "NUMERIC", minimum=0),
        ),
        _group(
            "memory",
            "Memory",
            _field("ram_generation", "Generation", "SELECT", choices=("DDR3", "DDR4", "DDR5")),
            _field("ram_capacity", "Module capacity", "NUMERIC", unit="GiB", minimum=1),
            _field("ram_ecc", "ECC", "BOOL"),
            _field("ram_speed", "Transfer rate", "NUMERIC", unit="MT/s", minimum=0),
        ),
        _group(
            "gpu",
            "Accelerators",
            _field("gpu_vram", "Video memory", "NUMERIC", unit="GiB", minimum=0),
            _field("gpu_length", "Card length", "NUMERIC", unit="mm", minimum=0),
            _field("gpu_power", "Board power", "NUMERIC", unit="W", minimum=0),
        ),
        _group(
            "drive",
            "Storage",
            _field("drive_interface", "Interface"),
            _field("drive_capacity", "Capacity", "NUMERIC", unit="GB", minimum=0),
            _field("drive_form", "Form factor"),
        ),
        _group(
            "psu",
            "Power supplies",
            _field("psu_watts", "Rated output", "NUMERIC", unit="W", minimum=0),
            _field("psu_efficiency", "Efficiency class"),
            _field("psu_connector", "Connector"),
        ),
        _group(
            "chassis",
            "Chassis",
            _field("rack_u", "Rack height", "NUMERIC", unit="U", minimum=1),
            _field("max_gpu_length_mm", "Card clearance", "NUMERIC", unit="mm", minimum=0),
            _field("drive_bays", "Drive bays", "NUMERIC", minimum=0),
        ),
        _group(
            "network",
            "Network adapters",
            _field("nic_ports", "Ports", "NUMERIC", minimum=1),
            _field("nic_speed", "Link speed", "NUMERIC", unit="Gb/s", minimum=0),
            _field("nic_connector", "Connector"),
        ),
    ),
    "pharmacy": _library(
        "Pharmacy",
        _group(
            "medicine",
            "Medicines",
            _field("active_ingredient", "Active ingredient"),
            _field("medicine_strength", "Strength"),
            _field("dosage_form", "Dosage form"),
            _field("storage_class", "Storage class"),
        ),
        _group(
            "injectable",
            "Injectables",
            _field("vial_volume", "Container volume", "NUMERIC", unit="mL", minimum=0),
            _field("medicine_concentration", "Concentration"),
        ),
        _group(
            "vaccine",
            "Vaccines",
            _field("vaccine_presentation", "Presentation"),
            _field("vaccine_storage", "Storage specification"),
        ),
        _group(
            "controlled",
            "Controlled stock",
            _field("medicine_class", "Local classification"),
            _field("authorization_ref", "Authorization reference"),
        ),
    ),
    "medical": _library(
        "Hospital & medical equipment",
        _group(
            "equipment",
            "Medical equipment",
            _field("equipment_model", "Model"),
            _field("calibration_interval", "Calibration interval", "NUMERIC", unit="months", minimum=1),
            _field("equipment_voltage", "Rated voltage", "NUMERIC", unit="V", minimum=0),
        ),
        _group(
            "instruments",
            "Surgical instruments",
            _field("instrument_material", "Material"),
            _field("sterilization_method", "Sterilization method"),
            _field("instrument_reusable", "Reusable", "BOOL"),
        ),
        _group("implants", "Implants", _field("implant_material", "Material"), _field("implant_size", "Size")),
        _group(
            "supplies",
            "Medical supplies",
            _field("supply_sterile", "Sterile", "BOOL"),
            _field("supply_size", "Size"),
            _field("supply_pack", "Units per pack", "NUMERIC", minimum=1),
        ),
        _group(
            "diagnostics",
            "Diagnostics",
            _field("diagnostic_range", "Measurement range"),
            _field("diagnostic_accuracy", "Accuracy"),
        ),
    ),
    "industrial": _library(
        "Industrial manufacturing",
        _group(
            "motor",
            "Electric motors",
            _field("motor_voltage", "Rated voltage", "NUMERIC", unit="V", minimum=0),
            _field("motor_rpm", "Speed", "NUMERIC", unit="rpm", minimum=0),
            _field("motor_phase", "Phase"),
        ),
        _group(
            "bearing",
            "Bearings",
            _field("bearing_bore", "Bore", "NUMERIC", unit="mm", minimum=0),
            _field("bearing_outer", "Outside diameter", "NUMERIC", unit="mm", minimum=0),
        ),
        _group(
            "fastener",
            "Fasteners",
            _field("fastener_thread", "Thread"),
            _field("fastener_grade", "Grade"),
            _field("fastener_length", "Length", "NUMERIC", unit="mm", minimum=0),
        ),
        _group(
            "hydraulic",
            "Hydraulics",
            _field("rated_pressure", "Rated pressure", "NUMERIC", unit="bar", minimum=0),
            _field("hydraulic_connector", "Connection type"),
        ),
        _group(
            "stock",
            "Raw materials",
            _field("stock_grade", "Grade"),
            _field("stock_thickness", "Thickness", "NUMERIC", unit="mm", minimum=0),
        ),
    ),
    "additive": _library(
        "3D printing",
        _group(
            "filament",
            "Filament",
            _field("filament_material", "Material"),
            _field("filament_diameter", "Diameter", "NUMERIC", unit="mm", minimum=0),
            _field("spool_mass", "Net mass", "NUMERIC", unit="g", minimum=0),
        ),
        _group("printer", "Printers", _field("printer_volume", "Build volume"), _field("printer_process", "Process")),
        _group(
            "nozzle",
            "Nozzles",
            _field("nozzle_material", "Material"),
            _field("nozzle_diameter", "Diameter", "NUMERIC", unit="mm", minimum=0),
        ),
        _group(
            "resin",
            "Resins",
            _field("resin_type", "Type"),
            _field("resin_wavelength", "Wavelength", "NUMERIC", unit="nm", minimum=0),
        ),
        _group(
            "part",
            "Printed parts",
            _field("part_infill", "Infill pattern"),
            _field("part_layer", "Layer height", "NUMERIC", unit="mm", minimum=0),
        ),
    ),
    "agriculture": _library(
        "Agriculture & veterinary",
        _group(
            "feed",
            "Feed",
            _field("feed_protein", "Protein", "NUMERIC", unit="g/kg", minimum=0),
            _field("feed_fiber", "Fiber", "NUMERIC", unit="g/kg", minimum=0),
        ),
        _group(
            "veterinary",
            "Veterinary products",
            _field("target_species", "Target species"),
            _field("vet_ingredient", "Active ingredient"),
        ),
        _group(
            "fertilizer", "Fertilizers", _field("fertilizer_npk", "NPK grade"), _field("fertilizer_form", "Formulation")
        ),
        _group("seed", "Seeds", _field("seed_variety", "Variety"), _field("seed_treatment", "Treatment")),
        _group(
            "parts",
            "Equipment parts",
            _field("equipment_models", "Compatible models"),
            _field("equipment_part_ref", "Manufacturer reference"),
        ),
    ),
}
