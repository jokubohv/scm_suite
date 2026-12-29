"""P4-5a inventory worksheet (T-08) hardening: supported type, line cap and item/ownership prohibitions.

NetSuite references (policy only; no claim of full NetSuite parity):

* Inventory Adjustments — "For serialized or lot-numbered items, you can use the Inventory
  Adjustment form only." https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2259648.html
* Creating an Inventory Worksheet — "You can't use them for lot-numbered, serialized, or inactive
  items." Up to 1,000 line items. https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_161981128590.html
* Consigned Inventory Management — consigned items cannot be added to an Inventory Worksheet.
  https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_94502112.html

The repo has a single absolute worksheet type (``ABSOLUTE``; DATA-MODEL / FS-04). These guards run
at worksheet create, pre-post PATCH and post, and again in the ledger posting engine for every
non-reversal T-08 posting so a direct/generic T-08 command cannot bypass the document checks.
Rows inserted by raw SQL are therefore rejected at post (not silently misposted); a DB-level
CHECK/trigger remains a documented residual because it would need a new migration/head.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory_ledger.errors import (
    InvalidWorksheetType,
    ProhibitedWorksheetItem,
    ValidationFailed,
    WorksheetLineLimitExceeded,
)

WORKSHEET_TYPES: frozenset[str] = frozenset({"ABSOLUTE"})
WORKSHEET_LINE_LIMIT = 1000
WORKSHEET_OWNERSHIP = "OWNED"
DEFAULT_SNAPSHOT_TOLERANCE = Decimal("0.000000000001")
SNAPSHOT_TOLERANCE_SETTING_KEYS = (
    "inventory.worksheet.snapshot_tolerance",
    "worksheet.snapshot_tolerance",
)
REQUIRE_APPROVAL_SETTING_KEYS = (
    "inventory.worksheet.require_approval",
    "worksheet.require_approval",
)
#: FS-04 default: declarative approval is required unless the tenant opts out explicitly.
DEFAULT_REQUIRE_APPROVAL = True

_VIOLATION_MESSAGES: dict[str, str] = {
    "LOT_SERIAL_LINE": (
        "inventory worksheet lines cannot reference a lot or serial; lot-numbered and serialized "
        "items must use inventory adjustments or counts"
    ),
    "NUMBERED_ITEM_TYPE": (
        "lot-numbered/serialized items cannot be used on an inventory worksheet; use an inventory "
        "adjustment or count instead"
    ),
    "CONSIGNED_OWNERSHIP": (
        "consigned ownership cannot be used on an inventory worksheet; consigned stock is "
        "adjusted/counted through the consigned path (T-23)"
    ),
    "NON_OWNED_OWNERSHIP": "inventory worksheet lines must be owned; only OWNED ownership is allowed",
    "INACTIVE_ITEM": "inactive items cannot be used on an inventory worksheet",
}


def _as_uuid(value: Any, field: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValidationFailed(f"{field} must be a UUID") from exc


def normalise_worksheet_type(value: Any, *, default: str | None = None) -> str:
    """Return the supported worksheet type or raise ``422 INVALID_WORKSHEET_TYPE``.

    ``default`` is used only by create (omitted/blank type means ``ABSOLUTE``). PATCH and post
    supply no default, so an explicit null/blank/invalid value is rejected.
    """

    if value is None or (isinstance(value, str) and not value.strip()):
        if default is not None:
            return default
        raise InvalidWorksheetType(
            "worksheet_type is required; allowed: ABSOLUTE",
            details={"field": "worksheet_type", "allowed": sorted(WORKSHEET_TYPES)},
        )
    normalised = str(value).strip().upper()
    if normalised not in WORKSHEET_TYPES:
        raise InvalidWorksheetType(
            f"worksheet_type {value!r} is not supported; allowed: ABSOLUTE",
            details={"field": "worksheet_type", "value": str(value), "allowed": sorted(WORKSHEET_TYPES)},
        )
    return normalised


def assert_worksheet_line_limit(count: int) -> None:
    """Reject a worksheet with more than 1,000 lines (NetSuite worksheet line cap)."""

    if count > WORKSHEET_LINE_LIMIT:
        raise WorksheetLineLimitExceeded(
            f"inventory worksheet has {count} lines; the maximum is {WORKSHEET_LINE_LIMIT}",
            details={"lines": count, "max_lines": WORKSHEET_LINE_LIMIT},
        )


def parse_snapshot_tolerance(value: Any) -> Decimal:
    """Return a non-negative tolerance from a setting value, or the FS-04 default ``1e-12``."""

    if value is None:
        return DEFAULT_SNAPSHOT_TOLERANCE
    if isinstance(value, str):
        value = value.strip().strip('"')
    try:
        tolerance = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return DEFAULT_SNAPSHOT_TOLERANCE
    if not tolerance.is_finite() or tolerance < 0:
        return DEFAULT_SNAPSHOT_TOLERANCE
    return tolerance


async def worksheet_snapshot_tolerance(
    session: AsyncSession, tenant_id: uuid.UUID | str
) -> Decimal:
    """Read the optional tenant tolerance (unseeded; FS-04 default ``0.000000000001``).

    Both the fully-qualified FS-04 key and the namespace-relative key are accepted. A missing,
    non-numeric or negative value falls back to the default so posting is never weakened silently.
    No migration/seed is required: the setting is read opportunistically from ``platform.tenant_setting``.
    """

    tenant_uuid = _as_uuid(tenant_id, "tenant_id")
    result = await session.execute(
        text(
            "SELECT value FROM platform.tenant_setting "
            " WHERE tenant_id = :tenant_id AND namespace = 'inventory' "
            "   AND key IN ('inventory.worksheet.snapshot_tolerance', 'worksheet.snapshot_tolerance') "
            " ORDER BY key LIMIT 1"
        ),
        {"tenant_id": tenant_uuid},
    )
    raw = result.scalar_one_or_none()
    return parse_snapshot_tolerance(raw)


def parse_require_approval(value: Any) -> bool:
    """Return the worksheet approval policy from a tenant setting value (FS-04 default ``true``).

    Missing/blank/unrecognised values fall back to the strict default (approval required) so a
    malformed setting can never silently weaken the approval gate.
    """

    if value is None:
        return DEFAULT_REQUIRE_APPROVAL
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    if isinstance(value, str):
        normalised = value.strip().strip('"').strip().lower()
        if normalised in {"1", "true", "yes", "on"}:
            return True
        if normalised in {"0", "false", "no", "off"}:
            return False
        if normalised == "":
            return DEFAULT_REQUIRE_APPROVAL
    return DEFAULT_REQUIRE_APPROVAL


async def worksheet_require_approval(
    session: AsyncSession, tenant_id: uuid.UUID | str
) -> bool:
    """Read ``inventory.worksheet.require_approval`` (default **true**; unseeded/optional).

    Both the fully-qualified FS-04 key and the namespace-relative key are accepted in the
    ``inventory`` namespace, mirroring the snapshot-tolerance reader. A missing row means approval
    is required; tenants opt out by setting the value to ``false``.
    """

    tenant_uuid = _as_uuid(tenant_id, "tenant_id")
    result = await session.execute(
        text(
            "SELECT value FROM platform.tenant_setting "
            " WHERE tenant_id = :tenant_id AND namespace = 'inventory' "
            "   AND key IN ('inventory.worksheet.require_approval', 'worksheet.require_approval') "
            " ORDER BY key LIMIT 1"
        ),
        {"tenant_id": tenant_uuid},
    )
    raw = result.scalar_one_or_none()
    return parse_require_approval(raw)


async def item_base_uom_id(
    session: AsyncSession, tenant_id: uuid.UUID | str, item_id: uuid.UUID
) -> uuid.UUID | None:
    """Return the item's base UoM id (used to populate ``inventory_worksheet_line.uom_id``)."""

    tenant_uuid = _as_uuid(tenant_id, "tenant_id")
    result = await session.execute(
        text(
            "SELECT base_uom_id FROM item_master.item "
            " WHERE tenant_id = :tenant_id AND id = :item_id"
        ),
        {"tenant_id": tenant_uuid, "item_id": item_id},
    )
    value = result.scalar_one_or_none()
    if value is None:
        return None
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def line_payload_violation(
    *, lot_id: Any = None, serial_id: Any = None, ownership: Any = None
) -> dict[str, Any] | None:
    """Return the static prohibition for one worksheet line, or ``None`` when it may pass.

    Numbered lines, consigned/non-owned ownership are checked here; item-level numbering and
    inactive items need the database lookup in :func:`assert_worksheet_line_allowed`.
    """

    if lot_id not in (None, ""):
        return {"reason": "LOT_SERIAL_LINE", "field": "lot_id", "value": str(lot_id)}
    if serial_id not in (None, ""):
        return {"reason": "LOT_SERIAL_LINE", "field": "serial_id", "value": str(serial_id)}
    if ownership is not None:
        raw = str(ownership).strip().upper()
        if raw != WORKSHEET_OWNERSHIP:
            reason = "CONSIGNED_OWNERSHIP" if raw == "CONSIGNED" else "NON_OWNED_OWNERSHIP"
            return {"reason": reason, "ownership": raw or None, "provided_ownership": str(ownership)}
    return None


async def _item_facts(
    session: AsyncSession, tenant_id: uuid.UUID | str, item_id: uuid.UUID
) -> dict[str, Any] | None:
    tenant_uuid = _as_uuid(tenant_id, "tenant_id")
    result = await session.execute(
        text(
            "SELECT i.item_number, i.is_active, t.code AS item_type_code, t.requires_numbering "
            "  FROM item_master.item i "
            "  JOIN item_master.item_type_definition t "
            "    ON t.tenant_id = i.tenant_id AND t.id = i.item_type_id "
            " WHERE i.tenant_id = :tenant_id AND i.id = :item_id"
        ),
        {"tenant_id": tenant_uuid, "item_id": item_id},
    )
    row = result.mappings().first()
    return dict(row) if row else None


def _raise_prohibited(violation: dict[str, Any], base_details: dict[str, Any]) -> None:
    reason = str(violation["reason"])
    details = {**base_details, **violation}
    prefix = f"line {base_details['line_number']}: " if "line_number" in base_details else ""
    raise ProhibitedWorksheetItem(f"{prefix}{_VIOLATION_MESSAGES[reason]}", details=details)


async def assert_worksheet_line_allowed(
    session: AsyncSession,
    tenant_id: uuid.UUID | str,
    *,
    item_id: uuid.UUID | str,
    lot_id: Any = None,
    serial_id: Any = None,
    ownership: Any = None,
    line_number: int | None = None,
    line_id: Any = None,
    source: str = "INVENTORY_WORKSHEET",
) -> None:
    """Validate one worksheet line: no lot/serial, OWNED only, active non-numbered item."""

    item_uuid = _as_uuid(item_id, "item_id")
    base_details: dict[str, Any] = {"item_id": str(item_uuid), "source": source}
    if line_number is not None:
        base_details["line_number"] = line_number
    if line_id is not None:
        base_details["line_id"] = str(line_id)
    violation = line_payload_violation(lot_id=lot_id, serial_id=serial_id, ownership=ownership)
    if violation is not None:
        _raise_prohibited(violation, base_details)
    facts = await _item_facts(session, tenant_id, item_uuid)
    if facts is None:
        # Unknown items are left to the existing FK/validation path (no behaviour change).
        return
    base_details["item_number"] = facts.get("item_number")
    base_details["item_type_code"] = facts.get("item_type_code")
    if facts.get("requires_numbering"):
        _raise_prohibited({"reason": "NUMBERED_ITEM_TYPE"}, base_details)
    if not facts.get("is_active"):
        _raise_prohibited({"reason": "INACTIVE_ITEM"}, base_details)


async def assert_worksheet_movements_allowed(
    session: AsyncSession,
    tenant_id: uuid.UUID | str,
    movements: Sequence[Mapping[str, Any]],
) -> None:
    """P4-5a ledger-level guard for a non-reversal T-08 posting command.

    Checks the movement line and every detail row (lot/serial/ownership) plus the item type
    (numbered) and active flag, so direct ``PostingPort.post_worksheet`` / generic T-08 posting
    cannot bypass the worksheet document rules.
    """

    assert_worksheet_line_limit(len(movements))
    for movement in movements:
        raw_line_number = movement.get("line_number")
        line_number = int(raw_line_number) if raw_line_number is not None else None
        await assert_worksheet_line_allowed(
            session,
            tenant_id,
            item_id=movement["item_id"],
            lot_id=movement.get("lot_id"),
            serial_id=movement.get("serial_id"),
            ownership=movement.get("ownership"),
            line_number=line_number,
            source="T-08",
        )
        for detail in movement.get("details") or []:
            await assert_worksheet_line_allowed(
                session,
                tenant_id,
                item_id=movement["item_id"],
                lot_id=detail.get("lot_id"),
                serial_id=detail.get("serial_id"),
                ownership=detail.get("ownership"),
                line_number=line_number,
                source="T-08",
            )
