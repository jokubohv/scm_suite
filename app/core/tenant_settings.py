"""Typed tenant-setting reader shared by domain services (BUG-011, BUG-024, BUG-027, BUG-028).

``platform.tenant_setting`` stores the value in a JSONB column plus a ``value_type`` discriminator.
Historically provisioning wrote Python string literals into JSONB (e.g. JSON string ``"false"``)
while migration seeds wrote native JSON booleans/numbers (``false``/``1000``). Consumers that did
``bool(value)`` therefore treated the string ``"false"`` as truthy.

This module coerces a stored value according to ``value_type`` so both representations produce the
same typed Python value. It is a tolerant reader (never raises on legacy rows); callers still pass a
``default`` and should fail closed where a setting guards a control (e.g. approval requirements).
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.models import platform as p

_TRUE = frozenset({"true", "1", "yes", "y", "on", "t"})
_FALSE = frozenset({"false", "0", "no", "n", "off", "f", ""})


def coerce_setting_value(value: Any, value_type: Any = None, default: Any = None) -> Any:
    """Return ``value`` coerced per ``value_type`` (case-insensitive), or ``default`` when invalid."""
    if value is None:
        return default
    vt = str(value_type or "").strip().lower()
    if vt in {"boolean", "bool"}:
        if isinstance(value, bool):
            return value
        if isinstance(value, int | float | Decimal):
            return bool(value)
        if isinstance(value, str):
            token = value.strip().lower()
            if token in _TRUE:
                return True
            if token in _FALSE:
                return False
        return default
    if vt in {"number", "numeric", "integer", "int", "decimal"}:
        if isinstance(value, bool):
            return default
        if isinstance(value, int | float | Decimal):
            return value
        if isinstance(value, str):
            raw = value.strip()
            try:
                parsed = Decimal(raw)
            except (InvalidOperation, ValueError):
                return default
            if not parsed.is_finite():
                return default
            if parsed == parsed.to_integral_value():
                return int(parsed)
            return parsed
        return default
    if vt in {"json", "object", "array"}:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return default
        return value
    if vt in {"string", "text", "str"}:
        if isinstance(value, str):
            return value
        return default if value is None else str(value)
    # Undeclared/unknown value_type: preserve legacy raw behaviour.
    return value


def normalise_stored_setting(value: Any, value_type: Any = None) -> Any:
    """Convert a provisioning seed value into the JSON-native representation for ``value_type``.

    Used when inserting defaults so new tenants do not repeat the legacy string-encoded rows. The
    tolerant reader above still handles rows written by older releases/backfills.
    """
    vt = str(value_type or "").strip().lower()
    if vt in {"boolean", "bool"}:
        parsed = coerce_setting_value(value, "boolean", default=None)
        return value if parsed is None else parsed
    if vt in {"number", "numeric", "integer", "int", "decimal"}:
        parsed = coerce_setting_value(value, "number", default=None)
        if parsed is None:
            return value
        if isinstance(parsed, Decimal):
            # JSONB stores numbers as int/float; Decimal is not JSON-serialisable by the driver.
            return int(parsed) if parsed == parsed.to_integral_value() else float(parsed)
        return parsed
    if vt in {"json", "object", "array"}:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return value
        return value
    if vt in {"string", "text", "str"}:
        # Keep JSON null seeds as null (e.g. optional account-ref defaults); only stringify
        # non-null scalars into the declared string type.
        return value if value is None or isinstance(value, str) else str(value)
    return value


async def get_tenant_setting(
    session: AsyncSession,
    tenant_id: UUID | str,
    namespace: str,
    key: str,
    default: Any = None,
) -> Any:
    """Read one tenant setting and return its typed value (``default`` when absent/invalid)."""
    tenant_uuid = tenant_id if isinstance(tenant_id, UUID) else UUID(str(tenant_id))
    result = await session.execute(
        select(p.tenant_settings.c.value, p.tenant_settings.c.value_type).where(
            p.tenant_settings.c.tenant_id == tenant_uuid,
            p.tenant_settings.c.namespace == namespace,
            p.tenant_settings.c.key == key,
        )
    )
    row = result.mappings().first()
    if row is None:
        return default
    return coerce_setting_value(row["value"], row["value_type"], default)


__all__ = ["coerce_setting_value", "get_tenant_setting", "normalise_stored_setting"]
