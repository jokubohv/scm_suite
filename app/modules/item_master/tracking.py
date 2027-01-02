"""Effective tracking policy shared by item creation, registration, receiving and posting."""

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.item_master.errors import item_error

TrackingMode = Literal["NONE", "SERIAL", "LOT", "BOTH"]
ASSEMBLY_TYPES = frozenset({"ASSEMBLY", "OUTSOURCED"})


def effective_mode(code: str, assembly_mode: TrackingMode | None = None) -> TrackingMode:
    if code in ASSEMBLY_TYPES:
        return assembly_mode or "NONE"
    if code == "SERIALIZED":
        return "SERIAL"
    if code == "LOT_NUMBERED":
        return "LOT"
    return "NONE"


async def tracking_mode(db: AsyncSession, tenant_id: UUID | str, item_id: UUID | str) -> str:
    row = (
        await db.execute(
            text(
                "SELECT t.code, a.mode FROM item_master.item i "
                "JOIN item_master.item_type_definition t ON t.tenant_id=i.tenant_id AND t.id=i.item_type_id "
                "LEFT JOIN item_master.assembly_tracking a ON a.tenant_id=i.tenant_id AND a.item_id=i.id "
                "WHERE i.tenant_id=:tenant AND i.id=:item"
            ),
            {"tenant": tenant_id, "item": item_id},
        )
    ).first()
    return effective_mode(row.code, row.mode) if row else "NONE"


async def validate_tracking(db: AsyncSession, tenant_id: UUID, code: str, mode: str) -> None:
    if code not in ASSEMBLY_TYPES or mode not in ("NONE", "LOT", "SERIAL", "BOTH"):
        raise item_error("Invalid assembly tracking mode or item type", code="INVALID_ASSEMBLY_TRACKING")
    if mode != "NONE" and not await db.scalar(
        text(
            "SELECT is_enabled FROM platform.feature_flag "
            "WHERE tenant_id=:tenant AND flag_key='inventory.numbered.enabled'"
        ),
        {"tenant": tenant_id},
    ):
        raise item_error(
            "Enable numbered inventory before tracking assemblies", code="NUMBERING_DISABLED", http_status=409
        )
