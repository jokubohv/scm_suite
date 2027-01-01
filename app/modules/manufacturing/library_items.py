"""Resolve current category specifications without rewriting historical item values."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.item_master.taxonomy import ITEM_TYPE_CODES
from app.modules.manufacturing.errors import CompatibilityViolation, NotFoundError, ValidationFailed
from app.modules.manufacturing.library_catalog import Bound

_NUMBER = TypeAdapter(Bound)


async def lock_libraries(session: AsyncSession, tenant_id: UUID | str, *, shared: bool = False) -> None:
    """Keep definitions stable for a transaction. Value writers share this lock and lock their item."""
    lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await session.execute(
        text(f"SELECT {lock}(hashtextextended(:key, 0))"),
        {"key": f"manufacturing.attribute-library:{UUID(str(tenant_id))}"},
    )


def _valid(field: Mapping[str, Any], value: Any) -> bool:
    match field["data_type"]:
        case "TEXT":
            return isinstance(value, str) and bool(value.strip()) and "\x00" not in value
        case "BOOL":
            return isinstance(value, bool)
        case "SELECT":
            return isinstance(value, str) and value in field["choices"]
        case "NUMERIC":
            if isinstance(value, bool):
                return False
            try:
                number = _NUMBER.validate_python(value)
            except ValidationError:
                return False
            return (field["minimum"] is None or number >= field["minimum"]) and (
                field["maximum"] is None or number <= field["maximum"]
            )
    return False


def _issues(fields: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, list[str]]:
    return {
        "missing": sorted(code for code, field in fields.items() if field["is_required"] and code not in values),
        "invalid": sorted(code for code, field in fields.items() if code in values and not _valid(field, values[code])),
    }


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

    async def _definitions(self, codes: set[str]) -> dict[str, dict[str, Any]]:
        """Ownership outlives a single revision or category assignment."""
        if not codes:
            return {}
        rows = await self.session.execute(
            text("""
                SELECT d.code, d.id, d.data_type, EXISTS (
                    SELECT FROM manufacturing.attribute_binding b
                    WHERE b.tenant_id = d.tenant_id AND b.attribute_def_id = d.id
                ) AS managed
                FROM manufacturing.compat_attribute_def d
                WHERE d.tenant_id = :tenant AND d.code = ANY(:codes)
            """),
            {"tenant": self.tenant_id, "codes": list(codes)},
        )
        return {row["code"]: dict(row) for row in rows.mappings()}

    async def _items(self, ids: Sequence[UUID], *, writing: bool = False) -> dict[UUID, tuple[UUID | None, str]]:
        # Serialize partial writes on the same item. A component read must not race a category change.
        lock = "FOR NO KEY UPDATE OF i" if writing else "FOR SHARE OF i"
        rows = await self.session.execute(
            text(f"""
                SELECT i.id, i.item_category_id, t.code
                FROM item_master.item i
                JOIN item_master.item_type_definition t ON t.tenant_id = i.tenant_id AND t.id = i.item_type_id
                WHERE i.tenant_id = :tenant AND i.id = ANY(:ids)
                ORDER BY i.id {lock}
            """),
            {"tenant": self.tenant_id, "ids": list(ids)},
        )
        items = {row.id: (row.item_category_id, row.code) for row in rows}
        if set(ids) - set(items):
            raise NotFoundError("item not found")
        return items

    async def _schemas(
        self, subjects: set[tuple[UUID | None, str | None]]
    ) -> dict[tuple[UUID | None, str | None], dict[str, Any]]:
        """Walk each distinct primary category once, nearest label first. Combine all constraints."""
        schemas: dict[tuple[UUID | None, str | None], dict[str, Any]] = {key: {} for key in subjects}
        categories = {category for category, _ in subjects if category}
        if not categories:
            return schemas
        rows = await self.session.execute(
            text("""
                WITH RECURSIVE ancestry AS (
                    SELECT id AS leaf, id, parent_id, ARRAY[id] AS path
                    FROM item_master.item_category WHERE tenant_id = :tenant AND id = ANY(:ids)
                    UNION ALL
                    SELECT a.leaf, c.id, c.parent_id, a.path || c.id
                    FROM ancestry a JOIN item_master.item_category c ON c.id = a.parent_id
                    WHERE c.tenant_id = :tenant AND NOT c.id = ANY(a.path)
                )
                SELECT a.leaf, b.category_id, b.label, b.is_required, b.minimum, b.maximum, b.group_code,
                       l.code AS library_code, l.revision,
                       d.code, d.name, d.unit, d.choices, d.data_type, d.applicable_item_types
                FROM ancestry a
                JOIN manufacturing.attribute_binding b ON b.tenant_id = :tenant AND b.category_id = a.id
                JOIN manufacturing.attribute_library l ON l.tenant_id = b.tenant_id AND l.id = b.library_id
                JOIN manufacturing.compat_attribute_def d ON d.tenant_id = b.tenant_id AND d.id = b.attribute_def_id
                WHERE l.is_current AND d.is_active
                ORDER BY d.code, cardinality(a.path), l.code, b.group_code
            """),
            {"tenant": self.tenant_id, "ids": list(categories)},
        )
        by_category: dict[UUID, list[Any]] = {}
        for row in rows:
            by_category.setdefault(row.leaf, []).append(row)
        for (category, item_type), fields in schemas.items():
            if not category:
                continue
            for row in by_category.get(category, []):
                if item_type and row.applicable_item_types and item_type not in row.applicable_item_types:
                    continue
                if row.code not in fields:
                    fields[row.code] = {
                        "code": row.code,
                        "name": row.name,
                        "label": row.label,
                        "data_type": row.data_type,
                        "choices": row.choices or [],
                        "applicable_item_types": row.applicable_item_types,
                        "unit": row.unit,
                        "is_required": False,
                        "minimum": None,
                        "maximum": None,
                        "sources": [],
                    }
                field = fields[row.code]
                field["is_required"] |= row.is_required
                if row.minimum is not None and (field["minimum"] is None or row.minimum > field["minimum"]):
                    field["minimum"] = row.minimum
                if row.maximum is not None and (field["maximum"] is None or row.maximum < field["maximum"]):
                    field["maximum"] = row.maximum
                field["sources"].append(
                    {
                        "library_code": row.library_code,
                        "revision": row.revision,
                        "group_code": row.group_code,
                        "category_id": str(row.category_id),
                        "inherited": category != row.category_id,
                    }
                )
        return schemas

    async def effective(
        self,
        *,
        item_id: UUID | str | None = None,
        category_id: UUID | str | None = None,
        item_type_code: str | None = None,
    ) -> dict[str, Any]:
        if (item_id is None) == (category_id is None) or (item_id is not None and item_type_code is not None):
            raise ValidationFailed("choose an item or a category with an optional item type")
        try:
            item = UUID(str(item_id)) if item_id is not None else None
            category = UUID(str(category_id)) if category_id is not None else None
        except ValueError as exc:
            raise ValidationFailed("expected a UUID for item or category") from exc
        values: dict[str, Any] = {}
        if item:
            category, item_type_code = (await self._items([item]))[item]
            values = (await self.saved([item]))[item]
        else:
            if item_type_code is not None and item_type_code not in ITEM_TYPE_CODES:
                raise ValidationFailed("unknown item type")
            active = await self.session.scalar(
                text("SELECT is_active FROM item_master.item_category WHERE tenant_id = :tenant AND id = :category"),
                {"tenant": self.tenant_id, "category": category},
            )
            if not active:
                raise NotFoundError("active category not found")
        key = (category, item_type_code)
        fields = (await self._schemas({key}))[key]
        return {
            "item_id": str(item) if item else None,
            "category_id": str(category) if category else None,
            "item_type_code": item_type_code,
            "fields": list(fields.values()),
            **_issues(fields, values),
        }

    async def prepare_write(
        self, item_id: UUID, values: Sequence[Mapping[str, Any]]
    ) -> list[tuple[dict[str, Any], Any]]:
        """Validate the entire batch before applying mixed legacy and managed updates."""
        if not isinstance(values, Sequence) or isinstance(values, str | bytes):
            raise ValidationFailed("expected a list of attribute values")
        updates: dict[str, Any] = {}
        for entry in values:
            if not isinstance(entry, Mapping):
                raise ValidationFailed("expected an attribute object")
            code = entry.get("attribute_code") or entry.get("code")
            if not isinstance(code, str) or not code.strip() or code in updates or "\x00" in code:
                raise ValidationFailed("provide distinct attribute codes")
            updates[code] = entry.get("value")
        await lock_libraries(self.session, self.tenant_id, shared=True)
        subject = (await self._items([item_id], writing=True))[item_id]
        definitions = await self._definitions(set(updates))
        if updates.keys() - definitions.keys():
            raise NotFoundError("compatibility attribute definition not found")
        prepared = [(definitions[code], raw) for code, raw in updates.items()]
        managed = {code for code, definition in definitions.items() if definition["managed"]}
        if not managed:
            return prepared
        fields = (await self._schemas({subject}))[subject]
        if outside := managed - fields.keys():
            raise ValidationFailed("attribute does not apply to this item", details={"invalid": sorted(outside)})
        saved = (await self.saved([item_id]))[item_id]
        issues = _issues(fields, {**saved, **updates})
        if any(issues.values()):
            raise ValidationFailed("item specifications are incomplete or invalid", details=issues)
        return prepared

    async def component_values(self, ids: Sequence[UUID]) -> dict[UUID, dict[str, Any]]:
        """Check required values even without an engineering rule set. Ignore historical bindings."""
        await lock_libraries(self.session, self.tenant_id, shared=True)
        items = await self._items(ids)
        schemas = await self._schemas(set(items.values()))
        saved = await self.saved(ids)
        definitions = await self._definitions({code for values in saved.values() for code in values})
        for item, subject in items.items():
            fields = schemas[subject]
            values = saved[item]
            issues = _issues(fields, values)
            if any(issues.values()):
                raise CompatibilityViolation(
                    "component specifications are incomplete or invalid", details={"item_id": str(item), **issues}
                )
            for code in values.keys() - fields.keys():
                if definitions[code]["managed"]:
                    del values[code]
        return saved
