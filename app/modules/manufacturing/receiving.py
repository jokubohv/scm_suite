"""Public manufacturing receipt ownership query for procurement and the warehouse."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def operation_order(db: AsyncSession, tenant_id: UUID | str, po_id: UUID | str) -> bool:
    return bool(
        await db.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM manufacturing.outsourced_operation o "
                "JOIN manufacturing.operation_charge_line l ON l.tenant_id=o.tenant_id AND l.operation_id=o.id "
                "WHERE o.tenant_id=:tenant AND o.purchase_order_id=:po)"
            ),
            {"tenant": tenant_id, "po": po_id},
        )
    )
