"""Read item specifications from the manufacturing compatibility value store."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class LibraryItems:
    def __init__(self, session: AsyncSession, tenant_id: UUID | str) -> None:
        self.session = session
        self.tenant_id = UUID(str(tenant_id))

    async def saved(self, item_ids: Sequence[UUID]) -> dict[UUID, dict[str, Any]]:
        """Return persisted values with the existing decimal-as-string API representation."""
        result: dict[UUID, dict[str, Any]] = {item_id: {} for item_id in item_ids}
        rows = await self.session.execute(
            text("""
                SELECT v.item_id, d.code, d.data_type, v.value_text, v.value_number, v.value_bool, v.value_json
                FROM manufacturing.compat_attribute_value v
                JOIN manufacturing.compat_attribute_def d ON d.tenant_id = v.tenant_id AND d.id = v.attribute_def_id
                WHERE v.tenant_id = :tenant AND v.item_id = ANY(:ids)
            """),
            {"tenant": self.tenant_id, "ids": list(result)},
        )
        for row in rows.mappings():
            item = result[row["item_id"]]
            code = row["code"]
            if row["data_type"] == "TEXT":
                item[code] = row["value_text"]
            elif row["data_type"] == "NUMERIC":
                item[code] = str(row["value_number"]) if row["value_number"] is not None else None
            elif row["data_type"] == "BOOL":
                item[code] = row["value_bool"]
            else:
                item[code] = row["value_json"]
        return result
