"""Resolve engineering once at policy publication. Receiving evaluates only that frozen configuration."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_settings import get_tenant_setting
from app.modules.manufacturing import compat
from app.modules.manufacturing.library_items import LibraryItems
from app.modules.manufacturing.service import ManufacturingService, serialize
from app.modules.procurement.errors import ValidationFailed
from app.modules.procurement.evidence_models import RequirementChecks


def _resolve_criteria(policy: dict, fields: dict, saved: dict) -> None:
    for code in policy["attribute_codes"]:
        if code not in fields or code not in saved:
            raise ValidationFailed("select an effective attribute with a recorded value", details={"key": code})
        field = fields[code]
        expected = str(saved[code])
        criterion = {
            "key": code,
            "scope": "LINE",
            "unit": field["unit"],
            "minimum": None,
            "maximum": None,
            "expected": expected,
        }
        if field["data_type"] == "NUMERIC":
            criterion.update(minimum=expected, maximum=expected, expected=None)
        elif field["data_type"] == "BOOL":
            criterion["expected"] = expected.lower()
        policy["checks"].append(criterion)
    for criterion in policy["checks"]:
        field = fields.get(criterion["key"])
        if field is None:
            continue
        expected = criterion["expected"]
        if criterion["unit"] != field["unit"] or (field["data_type"] == "NUMERIC") != (expected is None):
            raise ValidationFailed("use the effective attribute type and unit", details={"key": field["code"]})
        if expected is not None:
            if (field["data_type"] == "SELECT" and expected not in field["choices"]) or (
                field["data_type"] == "BOOL" and expected not in ("true", "false")
            ):
                raise ValidationFailed("incompatible attribute value", details={"key": field["code"]})
        else:
            for bound, strengthen in (("minimum", max), ("maximum", min)):
                if field[bound] is not None:
                    value = Decimal(criterion[bound]) if criterion[bound] is not None else field[bound]
                    criterion[bound] = str(strengthen(value, field[bound]))
            if (
                criterion["minimum"] is not None
                and criterion["maximum"] is not None
                and Decimal(criterion["minimum"]) > Decimal(criterion["maximum"])
            ):
                raise ValidationFailed(
                    "receiving limits conflict with the effective library", details={"key": field["code"]}
                )


async def freeze_engineering(
    db: AsyncSession, tenant_id: UUID, item_id: UUID, data: RequirementChecks
) -> dict[str, Any]:
    policy = data.model_dump(mode="json", include=set(RequirementChecks.model_fields))
    library = LibraryItems(db, tenant_id)
    item_ids = [item_id, *(p.item_id for p in data.components)]
    attributes = await library.component_values(item_ids)
    schema = await library.effective(item_id=item_id)
    _resolve_criteria(policy, {field["code"]: field for field in schema["fields"]}, attributes[item_id])
    policy["specifications"] = serialize({**schema, "values": attributes[item_id]})
    if not data.components:
        return policy
    if not await db.scalar(
        text("""SELECT is_enabled FROM platform.feature_flag
        WHERE tenant_id=:t AND flag_key='manufacturing.enabled'"""),
        {"t": tenant_id},
    ):
        raise ValidationFailed("manufacturing must be enabled for installed positions")
    params = {"t": tenant_id, "item": item_id, "rev": data.bom_revision_id}
    header = (
        (
            await db.execute(
                text("""
        SELECT a.id AS assembly_id, i.item_number, b.id AS bom_id, r.revision_code, r.version
        FROM manufacturing.assembly_item a
        JOIN item_master.item i ON i.tenant_id=a.tenant_id AND i.id=a.item_id
        JOIN manufacturing.bom b ON b.tenant_id=a.tenant_id AND b.assembly_item_id=a.id
        JOIN manufacturing.bom_revision r ON r.tenant_id=b.tenant_id AND r.bom_id=b.id
        WHERE a.tenant_id=:t AND a.item_id=:item AND r.id=:rev AND NOT a.is_outsourced
        AND b.status='ACTIVE' AND r.status='ACTIVE'
        AND (b.effective_from IS NULL OR b.effective_from <= CURRENT_DATE)
        AND (b.effective_to IS NULL OR b.effective_to >= CURRENT_DATE)
        AND r.effective_from <= CURRENT_DATE AND (r.effective_to IS NULL OR r.effective_to >= CURRENT_DATE)
        FOR SHARE OF a,b,r
    """),
                params,
            )
        )
        .mappings()
        .first()
    )
    if not header:
        raise ValidationFailed("select an effective active revision for this purchased assembly")
    params["assembly"] = header["assembly_id"]
    parts = await ManufacturingService(db, tenant_id).list_bom_components(data.bom_revision_id, as_of=date.today())
    required: defaultdict[str, Decimal] = defaultdict(Decimal)
    selected: defaultdict[str, Decimal] = defaultdict(Decimal)
    for part in parts:
        if part["is_phantom"] or part["component_item_id"] == str(item_id):
            raise ValidationFailed("installed positions require direct non-phantom components")
        required[part["component_item_id"]] += Decimal(part["qty_per"])
    for position in data.components:
        selected[str(position.item_id)] += position.quantity
    if selected != required:
        raise ValidationFailed("installed positions must account for the full effective BOM")
    rows = await db.execute(
        text("""
        SELECT s.id,s.code,s.scope_type,s.priority,s.enforcement_mode,s.version FROM manufacturing.compat_rule_set s
        WHERE tenant_id=:t AND status='ACTIVE' AND effective_from <= CURRENT_DATE
        AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)
        AND ((scope_type='ASSEMBLY' AND COALESCE(scope_ref_id::text,scope_ref_text,'') IN ('',:assembly_id,:item_id,:number))
          OR (scope_type='BOM_REVISION' AND COALESCE(scope_ref_id::text,scope_ref_text,'') IN ('',:revision))
          OR (scope_type='CONFIGURATION' AND COALESCE(scope_ref_id::text,scope_ref_text,'') IN ('','RECEIPT')))
        ORDER BY s.code FOR SHARE
    """),
        {
            **params,
            "assembly_id": str(header["assembly_id"]),
            "item_id": str(item_id),
            "number": header["item_number"],
            "revision": str(data.bom_revision_id),
        },
    )
    rules = []
    for row in rows.mappings():
        active = await db.execute(
            text("""
            SELECT code,rule_type,subject_type,subject_expr,constraint_expr,severity,message_code,priority
            FROM manufacturing.compat_rule WHERE tenant_id=:t AND rule_set_id=:s AND is_active
            AND effective_from <= CURRENT_DATE AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)
            ORDER BY priority,code FOR SHARE
        """),
            {"t": tenant_id, "s": row["id"]},
        )
        rules.append({**serialize(dict(row)), "rules": [dict(r) for r in active.mappings()]})
    slots = await db.execute(
        text("""
        SELECT slot_code,capacity,units_per_component,is_required,component_attribute_constraints
        FROM manufacturing.compat_slot_def
        WHERE tenant_id=:t AND is_active AND (bom_revision_id=:rev OR (bom_revision_id IS NULL AND assembly_item_id=:assembly))
        ORDER BY slot_code FOR SHARE
    """),
        params,
    )
    policy["engineering"] = {
        **serialize(dict(header)),
        "context": "RECEIPT",
        "parts": parts,
        "rules": rules,
        "slots": [serialize(dict(s)) for s in slots.mappings()],
        "attributes": {str(k): v for k, v in attributes.items() if k != item_id},
        "enforcement": await get_tenant_setting(db, tenant_id, "manufacturing", "compat.enforcement_default", "HARD")
        or "HARD",
    }
    if not compatible(policy["engineering"], policy["components"]):
        raise ValidationFailed("selected positions fail the assembly compatibility rules")
    return policy


def compatible(engineering: dict, installed: list[dict]) -> bool:
    rule_sets = [
        compat.RuleSetView(
            code=s["code"],
            scope_type=s["scope_type"],
            priority=s["priority"],
            enforcement_mode=s["enforcement_mode"],
            rules=tuple(compat.RuleView(**r) for r in s["rules"]),
        )
        for s in engineering["rules"]
    ]
    numbers = {part["component_item_id"]: part["item_number"] for part in engineering["parts"]}
    actual = [
        {
            **part,
            "item_number": numbers.get(part["item_id"]),
            "slot_code": part["slot"],
            "attributes": engineering["attributes"].get(part["item_id"], {}),
        }
        for part in installed
    ]
    by_slot = {p["slot"]: p for p in actual}
    for slot in engineering["slots"]:
        part = by_slot.get(slot["slot_code"])
        if (part is None and slot["is_required"]) or (
            part
            and (
                Decimal(part["quantity"]) * Decimal(slot["units_per_component"]) > Decimal(slot["capacity"])
                or any(part["attributes"].get(k) != v for k, v in slot["component_attribute_constraints"].items())
            )
        ):
            return False
    return not compat.evaluate(
        rule_sets, components=actual, slots=engineering["slots"], tenant_default=engineering["enforcement"]
    ).blocked
