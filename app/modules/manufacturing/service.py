"""FS-09 manufacturing domain service (assembly/BOM/WO/WIP/build/unbuild/outsourced/ECO/scheduling/
capacity/available-to-build/compatibility).

All stock and value effects go through the frozen FS-04 ``PostingPort`` / ``BalanceReadPort`` and
FS-05 ``CostingPort``; procurement drafts go through the FS-08 ``ProcurementFacade``. The service
participates in the caller's AsyncSession transaction (no commits, no HTTP), and persists manufacturing
documents/read models only. Modules may substitute the ports in tests (``posting=``/``balances=``).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.outbox import emit as emit_outbox
from app.core.tenant_settings import coerce_setting_value, get_tenant_setting
from app.modules.item_master.tracking import tracking_mode
from app.modules.manufacturing import compat as compat_engine
from app.modules.manufacturing import tables as t
from app.modules.manufacturing.errors import (
    BomCycleError,
    CompatibilityViolation,
    DomainDisabled,
    DuplicateDocument,
    InsufficientAvailable,
    InvalidStateTransition,
    NotFoundError,
    PolicyViolation,
    StaleVersion,
    UnbuildDispositionInvalid,
    UnbuildNotReversible,
    ValidationFailed,
    WipMethodIncompatible,
    WoOverBuild,
)
from app.modules.manufacturing.library_items import LibraryItems, lock_libraries
from app.modules.manufacturing.receiving import operation_order
from app.modules.manufacturing.state_machines import (
    is_same_state,
    require_reopen_allowed,
    require_transition,
)

ZERO = Decimal("0")
_UNSET = object()
TENANT_SCOPED = {name: table for name, table in t.metadata.tables.items()}
TABLE_BY_NAME = {table.name: table for table in t.ALL_TABLES}
CONTEXT_SCOPES = frozenset({"CONFIGURATION", "ORDER", "CUSTOMER", "REGION", "CHANNEL"})


def utc_now() -> datetime:
    return datetime.now(UTC)


def _uuid(value: Any, *, field: str = "id") -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise ValidationFailed(f"{field} must be a UUID", details={"field": field}) from exc


def dec(value: Any) -> Decimal:
    if value is None:
        return ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def qty(value: Any) -> Decimal:
    return dec(value).quantize(Decimal("0.000000000001"))


_qty = qty


def to_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ValidationFailed(f"invalid date {value!r}", details={"value": str(value)}) from exc


def _jsonify(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _jsonify(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonify(v) for v in value]
    return value


def serialize(row: Mapping[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {}
    return {key: _jsonify(value) for key, value in dict(row).items()}


def _rows(result: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in result.mappings().all()]


def _row(result: Any) -> dict[str, Any] | None:
    mapping = result.mappings().first()
    return dict(mapping) if mapping is not None else None


YIELD_EPSILON = Decimal("0.000000000001")

#: Commitment statuses that still carry an outstanding quantity (D-03).
OPEN_COMMITMENT_STATUSES = frozenset({"ACTIVE", "PARTIALLY_FULFILLED"})


def commitment_outstanding(row: Mapping[str, Any]) -> Decimal:
    """D-03 outstanding quantity for one commitment: ``qty_committed - qty_fulfilled - released_qty``.

    ``inventory_commitment.qty_committed`` is the promised snapshot and is never decremented; the
    forecastable/available position is the remaining outstanding quantity. Terminal rows contribute 0.
    """
    committed = dec(row.get("qty_committed"))
    fulfilled = dec(row.get("qty_fulfilled") or 0)
    released = dec(row.get("released_qty") or 0)
    return max(committed - fulfilled - released, ZERO)


def wip_close_movement(
    *,
    item_id: Any,
    location_id: Any,
    inventory_status_id: Any,
    residual: Any,
    source_line_ref: str = "1",
) -> dict[str, Any]:
    """Build the T-19 value-only movement: qty 0 plus the signed residual WIP value.

    ``T-19`` is in the ledger's value-only posting set, so the movement carries no quantity at all and
    the ledger normalises the movement class to ``COST_ONLY`` (Phase 2 value-only line check). There is
    deliberately no ``1e-12`` quantity placeholder here (M-22).
    """
    return {
        "item_id": str(item_id),
        "location_id": str(location_id),
        "inventory_status_id": str(inventory_status_id),
        "qty": "0",
        "value_base": str(dec(residual)),
        "movement_type": "COST_ONLY",
        "source_line_ref": source_line_ref,
    }


def component_requirement(
    qty_per: Any, qty_ordered: Any, *, yield_percent: Any = None, round_up: bool = False
) -> Decimal:
    """Component quantity math (RULE-MFG-11): yield-adjusted, round-up in stock UoM precision."""
    base = dec(qty_per) * dec(qty_ordered)
    yield_value = dec(yield_percent) if yield_percent is not None else Decimal("100")
    if yield_value <= 0 or yield_value > 100:
        raise ValidationFailed("component yield_percent must be > 0 and <= 100")
    required = base / (yield_value / Decimal("100"))
    if round_up:
        return required.to_integral_value(rounding=ROUND_CEILING).quantize(Decimal("0.000000000001"))
    return required.quantize(Decimal("0.000000000001"))


def component_requirement_rounded(qty_per: Any, qty_ordered: Any, *, yield_percent: Any = None) -> Decimal:
    """``ceil`` variant used by ``round_up_component_qty`` BOM members."""
    return component_requirement(qty_per, qty_ordered, yield_percent=yield_percent, round_up=True)


def atb_input_hash(
    *,
    assembly_item_id: Any,
    item_id: Any,
    location_id: Any,
    level_mode: str,
    basis: str,
    as_of: str,
    components: Sequence[Mapping[str, Any]],
    on_hand: Any,
    buildable_qty: Any,
) -> str:
    """Deterministic SHA-256 over the ATB inputs + result (propagated to V-21 as ``input_hash``)."""
    import hashlib
    import json as json_module

    ordered_components = [
        {
            "component_item_id": str(component.get("component_item_id")),
            "qty_per": str(component.get("qty_per")),
            "qty_required": str(component.get("qty_required")),
            "level": component.get("level"),
        }
        for component in sorted(
            components, key=lambda item: (str(item.get("component_item_id")), int(item.get("level") or 0))
        )
    ]
    canonical = {
        "assembly_item_id": str(assembly_item_id),
        "item_id": str(item_id),
        "location_id": str(location_id),
        "level_mode": str(level_mode),
        "basis": str(basis),
        "as_of": str(as_of),
        "on_hand": str(on_hand),
        "buildable_qty": str(buildable_qty),
        "components": ordered_components,
    }
    return hashlib.sha256(
        json_module.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def atb_per_level(components: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Group resolved BOM leaves by level for the ``per_level`` breakdown passed to V-21."""
    levels: dict[int, list[dict[str, Any]]] = {}
    for component in components:
        level = int(component.get("level") or 1)
        levels.setdefault(level, []).append(
            {
                "component_item_id": str(component.get("component_item_id")),
                "item_number": component.get("item_number"),
                "qty_per": str(component.get("qty_per")),
                "qty_required": str(component.get("qty_required")),
                "available": component.get("available"),
                "limiting": component.get("limiting", False),
            }
        )
    return [{"level": level, "components": levels[level]} for level in sorted(levels)]


class ManufacturingService:
    """Request-scoped FS-09 service (caller owns the transaction)."""

    def __init__(
        self,
        session: AsyncSession,
        tenant_id: uuid.UUID | str,
        *,
        actor_id: uuid.UUID | str | None = None,
        posting: Any | None = None,
        balances: Any | None = None,
        procurement: Any | None = None,
    ) -> None:
        self.session = session
        self.tenant_id = _uuid(tenant_id, field="tenant_id")
        self.actor_id = _uuid(actor_id, field="actor_id") if actor_id else None
        self._library_items = LibraryItems(session, self.tenant_id)
        self._posting = posting
        self._balances = balances
        self._procurement = procurement

    # ------------------------------------------------------------------ ports ----------------
    @property
    def posting(self) -> Any:
        if self._posting is None:
            from app.modules.inventory_ledger.facade import PostingPort

            self._posting = PostingPort(self.session, self.tenant_id)
        return self._posting

    @property
    def balances(self) -> Any:
        if self._balances is None:
            from app.modules.inventory_ledger.facade import BalanceReadPort

            self._balances = BalanceReadPort(self.session, self.tenant_id)
        return self._balances

    @property
    def procurement(self) -> Any:
        if self._procurement is None:
            from app.modules.procurement.facade import ProcurementFacade

            self._procurement = ProcurementFacade(self.session, self.tenant_id)
        return self._procurement

    # ------------------------------------------------------------------ helpers --------------
    async def _exec(self, sql: str, **params: Any) -> None:
        await self.session.execute(text(sql), {"tenant_id": self.tenant_id, **params})

    async def _one(self, sql: str, **params: Any) -> dict[str, Any] | None:
        return _row(await self.session.execute(text(sql), {"tenant_id": self.tenant_id, **params}))

    async def _all(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return _rows(await self.session.execute(text(sql), {"tenant_id": self.tenant_id, **params}))

    def _table(self, name: str) -> Any:
        table = TABLE_BY_NAME.get(name)
        if table is None:
            raise NotFoundError(f"unknown manufacturing table {name}")
        return table

    @staticmethod
    def _coerce(column: Any, value: Any) -> Any:
        """Coerce JSON/request scalar strings to the column's Python type (asyncpg is strict)."""
        from datetime import date as _date
        from datetime import datetime as _datetime
        from decimal import Decimal as _Decimal

        from sqlalchemy import JSON, Boolean, Date, DateTime, Numeric
        from sqlalchemy import null as sa_null

        column_type = column.type
        if value is None:
            # SQLAlchemy's JSON type serialises Python None as the JSON literal ``null`` unless told
            # otherwise; JSONB optional columns need SQL NULL (e.g. compat_attribute_value CK).
            return sa_null() if isinstance(column_type, JSON) else None
        if not isinstance(value, str):
            return value
        if isinstance(column_type, DateTime):
            try:
                return _datetime.fromisoformat(value)
            except ValueError:
                return value
        if isinstance(column_type, Date):
            try:
                return _date.fromisoformat(value)
            except ValueError:
                return value
        if isinstance(column_type, Numeric):
            try:
                return _Decimal(value)
            except Exception:  # noqa: BLE001 - leave for the driver to report a typed error
                return value
        if isinstance(column_type, Boolean):
            return value.strip().lower() in {"true", "t", "1", "yes"}
        return value

    async def _create(self, name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        from sqlalchemy import insert

        table = self._table(name)
        payload = {
            str(key): self._coerce(table.c[str(key)], value) for key, value in values.items() if str(key) in table.c
        }
        payload.setdefault("id", uuid.uuid4())
        payload["tenant_id"] = self.tenant_id
        payload.setdefault("created_by", self.actor_id)
        payload.setdefault("updated_by", self.actor_id)
        row = _row(await self.session.execute(insert(table).values(**payload).returning(table)))
        assert row is not None
        return row

    async def _update(
        self,
        name: str,
        row_id: Any,
        values: Mapping[str, Any],
        *,
        allowed: Iterable[str] | None = None,
        status_from: str | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Update one tenant-scoped row, optionally guarded by an atomic ``If-Match`` version.

        With ``expected_version`` the version predicate is part of the SQL ``UPDATE ... WHERE`` so a
        concurrent writer makes the statement match zero rows (the failed attempt never mutates,
        audits or emits); the current row is then inspected to distinguish 404/412/409.
        """
        from sqlalchemy import update

        table = self._table(name)
        allowed_set = set(allowed or table.c.keys())
        payload = {
            str(key): self._coerce(table.c[str(key)], value)
            for key, value in values.items()
            if str(key) in allowed_set and str(key) in table.c
        }
        if not payload:
            existing = await self._fetch(name, row_id)
            if existing is None:
                raise NotFoundError(f"{name} {row_id} not found")
            self._check_expected_version(name, row_id, existing, expected_version)
            return existing
        payload.update(updated_at=utc_now(), updated_by=self.actor_id, version=table.c.version + 1)
        clause = [table.c.tenant_id == self.tenant_id, table.c.id == _uuid(row_id, field="id")]
        if status_from is not None:
            clause.append(table.c.status == status_from)
        if expected_version is not None:
            clause.append(table.c.version == expected_version)
        row = _row(await self.session.execute(update(table).where(*clause).values(**payload).returning(table)))
        if row is None:
            current = await self._fetch(name, row_id)
            if current is None:
                raise NotFoundError(f"{name} {row_id} not found")
            self._check_expected_version(name, row_id, current, expected_version)
            raise InvalidStateTransition(
                f"{name} is in state {current.get('status')!r}, expected {status_from!r}",
                details={"current": current.get("status"), "expected": status_from},
            )
        return row

    @staticmethod
    def _check_expected_version(
        name: str, row_id: Any, current: Mapping[str, Any], expected_version: int | None
    ) -> None:
        """Raise 412 ``STALE_VERSION`` when the row's current version differs from ``If-Match``."""
        if expected_version is None:
            return
        raw_version = current.get("version")
        try:
            current_version = int(raw_version) if raw_version is not None else 0
        except (TypeError, ValueError):
            current_version = 0
        if current_version != expected_version:
            raise StaleVersion(
                f"{name} version does not match If-Match",
                details={
                    "resource": name,
                    "id": str(row_id),
                    "expected_version": expected_version,
                    "current_version": current_version,
                },
            )

    async def _fetch(self, name: str, row_id: Any) -> dict[str, Any] | None:
        from sqlalchemy import select

        table = self._table(name)
        return _row(
            await self.session.execute(
                select(table).where(table.c.tenant_id == self.tenant_id, table.c.id == _uuid(row_id))
            )
        )

    async def _list(
        self, name: str, *, status: str | None = None, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        from sqlalchemy import select

        table = self._table(name)
        query = select(table).where(table.c.tenant_id == self.tenant_id)
        if status and "status" in table.c:
            query = query.where(table.c.status == status)
        query = query.order_by(table.c.created_at.desc()).limit(max(1, min(limit, 500))).offset(offset)
        return _rows(await self.session.execute(query))

    async def _next_number(self, doc_type: str) -> str:
        row = await self._one(
            """
            UPDATE platform.number_sequence
               SET next_value = next_value + 1, updated_at = now(), version = version + 1
             WHERE tenant_id = :tenant_id AND doc_type = :doc_type AND scope_key IN ('TENANT','') AND period_key IS NULL
            RETURNING prefix, padding, next_value - 1 AS value
            """,
            doc_type=doc_type,
        )
        if row is None:
            prefix = {"WO": "WO-", "WIP": "WIP-", "AB": "AB-", "AU": "AU-", "ECN": "ECN-", "MFGSCH": "SCH-"}.get(
                doc_type, doc_type + "-"
            )
            return f"{prefix}000001"
        return f"{row['prefix']}{int(row['value']):0{int(row['padding'])}d}"

    async def _setting(self, key: str, default: Any = None) -> Any:
        """Read a manufacturing tenant setting through the shared typed reader (BUG-011).

        ``platform.tenant_setting.value`` is JSONB with a ``value_type`` discriminator; legacy rows
        may contain JSON strings such as ``"false"``. The shared reader coerces by ``value_type``
        and this wrapper additionally coerces legacy string values when the caller's default
        declares the expected Python type (so ``bool("false")`` can never leak through).
        """
        value = await get_tenant_setting(self.session, self.tenant_id, "manufacturing", key, _UNSET)
        if value is _UNSET:
            return default
        if isinstance(default, bool):
            # Also tolerate legacy rows whose value_type is STRING/undeclared but hold "true"/"false".
            coerced = coerce_setting_value(value, "boolean", default)
            return default if coerced is None else coerced
        if isinstance(default, int | float) and not isinstance(default, bool) and isinstance(value, str):
            coerced = coerce_setting_value(value, "number", default)
            return default if coerced is None else coerced
        return value

    async def _flag(self, flag: str) -> bool:
        row = await self._one(
            "SELECT is_enabled FROM platform.feature_flag WHERE tenant_id = :tenant_id AND flag_key = :flag",
            flag=flag,
        )
        return bool(row and row["is_enabled"])

    async def _require_enabled(self, *, wip: bool = False) -> None:
        if not await self._flag("manufacturing.enabled"):
            raise DomainDisabled("manufacturing is disabled for this tenant")
        if wip and not await self._flag("manufacturing.wip.enabled"):
            raise DomainDisabled("manufacturing WIP is disabled for this tenant")

    async def _item(self, item_id: Any) -> dict[str, Any]:
        row = await self._one(
            "SELECT i.*, it.code AS item_type_code, ii.costing_method FROM item_master.item i "
            "JOIN item_master.item_type_definition it ON it.tenant_id = i.tenant_id AND it.id = i.item_type_id "
            "LEFT JOIN item_master.item_inventory ii ON ii.tenant_id = i.tenant_id AND ii.item_id = i.id "
            "WHERE i.tenant_id = :tenant_id AND i.id = :id",
            id=_uuid(item_id, field="item_id"),
        )
        if row is None:
            raise NotFoundError("item not found", details={"item_id": str(item_id)})
        return row

    async def _assembly(self, assembly_item_id: Any) -> dict[str, Any]:
        row = await self._one(
            """
            SELECT ai.*, i.item_number, i.display_name, ii.costing_method, i.base_uom_id
              FROM manufacturing.assembly_item ai
              JOIN item_master.item i ON i.tenant_id = ai.tenant_id AND i.id = ai.item_id
              JOIN item_master.item_inventory ii ON ii.tenant_id = i.tenant_id AND ii.item_id = i.id
             WHERE ai.tenant_id = :tenant_id AND ai.id = :id
            """,
            id=_uuid(assembly_item_id, field="assembly_item_id"),
        )
        if row is None:
            raise NotFoundError("assembly item not found", details={"assembly_item_id": str(assembly_item_id)})
        return row

    async def _assembly_item_id(self, assembly_extension_id: Any) -> uuid.UUID:
        """Item-master id for an assembly extension row (stock-movement lines reference items)."""
        row = await self._one(
            "SELECT item_id FROM manufacturing.assembly_item WHERE tenant_id = :tenant_id AND id = :id",
            id=_uuid(assembly_extension_id, field="assembly_item_id"),
        )
        if row is None:
            raise NotFoundError("assembly item not found")
        return _uuid(row["item_id"], field="item_id")

    async def _default_location(self) -> uuid.UUID:
        row = await self._one(
            "SELECT id FROM traceability.location WHERE tenant_id = :tenant_id AND NOT is_inactive ORDER BY code LIMIT 1"
        )
        if row is None:
            raise ValidationFailed("tenant has no active inventory location")
        return row["id"]

    async def _default_status(self) -> uuid.UUID:
        row = await self._one(
            "SELECT id FROM traceability.inventory_status WHERE tenant_id = :tenant_id AND code = 'AVAILABLE' LIMIT 1"
        )
        if row is None:
            raise ValidationFailed("tenant has no AVAILABLE inventory status")
        return row["id"]

    async def _uom(self, item: Mapping[str, Any]) -> uuid.UUID:
        if item.get("base_uom_id"):
            return item["base_uom_id"]
        row = await self._one(
            "SELECT uom_id FROM item_master.item_uom WHERE tenant_id = :tenant_id AND item_id = :id AND is_stock_uom LIMIT 1",
            id=item["id"],
        )
        if row is None:
            raise ValidationFailed("item has no stock UoM", details={"item_id": str(item["id"])})
        return row["uom_id"]

    # ------------------------------------------------------------------ events ----------------
    async def _emit_manufacturing_event(
        self,
        event_type: str,
        *,
        aggregate_type: str,
        aggregate_id: Any,
        payload: Mapping[str, Any],
        aggregate_version: int = 1,
    ) -> None:
        """Emit one manufacturing outbox event in the caller's transaction (FS-09 §7 names)."""
        await emit_outbox(
            self.session,
            event_type=event_type,
            tenant_id=str(self.tenant_id),
            aggregate_type=aggregate_type,
            aggregate_id=str(aggregate_id),
            aggregate_version=aggregate_version,
            payload={"tenant_id": str(self.tenant_id), **{key: _jsonify(value) for key, value in payload.items()}},
        )

    # ------------------------------------------------------------------ WO commitments --------
    async def _work_order_component_ids(self, work_order_id: Any) -> set[str]:
        rows = await self._all(
            "SELECT woc.id FROM manufacturing.work_order_component woc "
            "JOIN manufacturing.work_order_line wol ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id "
            "WHERE woc.tenant_id = :tenant_id AND wol.work_order_id = :wo",
            wo=_uuid(work_order_id),
        )
        return {str(row["id"]) for row in rows}

    async def _work_order_commitments(self, work_order_id: Any) -> list[dict[str, Any]]:
        """Read WO component commitments through the posting port (no direct ledger writes).

        New commitments carry ``external_ref = work order id``; legacy rows without it fall back to a
        filter on the work order's component ids so a leak cannot hide behind the lookup.
        """
        lister = getattr(self.posting, "list_commitments", None)
        if lister is None:
            lister = getattr(getattr(self.posting, "documents", None), "list_commitments", None)
        if lister is None:
            return []
        page = await lister(source_type="WORK_ORDER", external_ref=str(work_order_id), limit=500)
        items = page.get("items", []) if isinstance(page, Mapping) else list(page or [])
        rows = [dict(item) for item in items]
        if rows:
            return rows
        component_ids = await self._work_order_component_ids(work_order_id)
        if not component_ids:
            return []
        page = await lister(source_type="WORK_ORDER", limit=500)
        items = page.get("items", []) if isinstance(page, Mapping) else list(page or [])
        return [dict(item) for item in items if str(item.get("source_line_ref")) in component_ids]

    @staticmethod
    def _open_component_commitment(
        rows: Sequence[Mapping[str, Any]], component_id: Any
    ) -> dict[str, Any] | None:
        """Newest ACTIVE/PARTIALLY_FULFILLED commitment with outstanding qty for one component."""
        candidates = [
            dict(row)
            for row in rows
            if str(row.get("source_line_ref")) == str(component_id)
            and str(row.get("status") or "").upper() in OPEN_COMMITMENT_STATUSES
            and commitment_outstanding(row) > 0
        ]
        return candidates[-1] if candidates else None

    async def _commit_work_order_components(
        self, header: Mapping[str, Any], details: Mapping[str, Any], *, location_id: Any
    ) -> tuple[int, list[dict[str, Any]]]:
        """Raise component commitments for a WO release (C-01 source_type=WORK_ORDER, line=component id)."""
        commit_on_release = bool(await self._setting("component.commit_on_release", True))
        if not commit_on_release:
            return 0, []
        status_id = await self._default_status()
        committed = 0
        rows: list[dict[str, Any]] = []
        for component in details["components"]:
            already = dec(component.get("qty_issued") or 0)
            qty_required = dec(component["qty_required"])
            if qty_required <= already:
                continue
            requested = qty_required - already
            payload = {
                "item_id": component["component_item_id"],
                "location_id": location_id,
                "inventory_status_id": status_id,
                "qty": str(requested),
                "source_type": "WORK_ORDER",
                "source_line_ref": component["id"],
                "external_ref": str(header["id"]),
                "required_by_date": str(header["start_date"]),
            }
            try:
                result = await self.posting.commit(
                    payload, idempotency_key=f"wo-release:{header['id']}:{component['id']}"
                )
            except Exception as exc:  # insufficient availability is a typed conflict
                raise InsufficientAvailable(
                    "cannot release work order: component availability insufficient",
                    details={"component_item_id": component["component_item_id"], "error": str(exc)},
                ) from exc
            commitment_id = result.get("commitment_id")
            if not commitment_id:
                continue
            committed_qty = dec(result.get("qty_committed") or requested)
            await self._exec(
                "UPDATE manufacturing.work_order_component SET qty_committed = :qty, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                qty=committed_qty,
                id=_uuid(component["id"]),
            )
            committed += 1
            rows.append(
                {
                    "work_order_component_id": str(component["id"]),
                    "commitment_id": str(commitment_id),
                    "qty_committed": str(committed_qty),
                }
            )
        return committed, rows

    async def _consume_work_order_commitments(
        self,
        work_order_id: Any,
        quantities: Mapping[str, Any],
        *,
        transaction_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Consume issued/backflushed component qty against outstanding WO commitments (D-03)."""
        if not quantities:
            return []
        rows = await self._work_order_commitments(work_order_id)
        consumed: list[dict[str, Any]] = []
        for component_id, raw_qty in quantities.items():
            requested = dec(raw_qty)
            if requested <= 0:
                continue
            row = self._open_component_commitment(rows, component_id)
            if row is None:
                continue
            outstanding = commitment_outstanding(row)
            quantity = min(requested, outstanding)
            if quantity <= 0:
                continue
            result = await self.posting.consume_commitment(
                str(row["id"]), quantity, transaction_id=transaction_id
            )
            remaining = outstanding - quantity
            await self._exec(
                "UPDATE manufacturing.work_order_component SET qty_committed = :qty, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                qty=remaining,
                id=_uuid(component_id),
            )
            consumed.append(
                {
                    "commitment_id": str(row["id"]),
                    "work_order_component_id": str(component_id),
                    "qty_consumed": str(quantity),
                    "qty_remaining": str(remaining),
                    "status": (result or {}).get("status"),
                }
            )
        return consumed

    async def _release_work_order_commitments(self, work_order_id: Any) -> list[dict[str, Any]]:
        """Release every outstanding WO component commitment (safe/idempotent on terminal rows)."""
        rows = await self._work_order_commitments(work_order_id)
        released: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("status") or "").upper() not in OPEN_COMMITMENT_STATUSES:
                continue
            outstanding = commitment_outstanding(row)
            if outstanding <= 0:
                continue
            result = await self.posting.release_commitment(str(row["id"]), reason="work order closed/voided")
            result = result or {}
            released.append(
                {
                    "commitment_id": str(row["id"]),
                    "work_order_component_id": str(row.get("source_line_ref") or ""),
                    "qty_released": str(
                        result.get("released_qty") if result.get("released_qty") is not None else outstanding
                    ),
                    "status": result.get("status"),
                }
            )
        await self._exec(
            "UPDATE manufacturing.work_order_component woc SET qty_committed = 0, updated_at = now(), version = woc.version + 1 "
            "FROM manufacturing.work_order_line wol "
            "WHERE wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id "
            "AND woc.tenant_id = :tenant_id AND wol.work_order_id = :wo AND woc.qty_committed <> 0",
            wo=_uuid(work_order_id),
        )
        return released

    @staticmethod
    def _match_work_order_component(
        components: Sequence[Mapping[str, Any]],
        *,
        item_id: Any,
        component_id: Any | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a generic WIP line to a WO component (explicit id first, then item id)."""
        if component_id:
            for component in components:
                if str(component["id"]) == str(component_id):
                    return dict(component)
            return None
        for component in components:
            if str(component["component_item_id"]) == str(item_id):
                return dict(component)
        return None

    # ================================================================ assembly / BOM master ==
    async def create_assembly_item(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._require_enabled()
        item = await self._item(payload.get("item_id"))
        assembly_type = str(payload.get("assembly_type") or "STANDARD").upper()
        if assembly_type == "WIP":
            if not await self._flag("manufacturing.wip.enabled"):
                raise DomainDisabled("manufacturing WIP is disabled for this tenant")
            if str(item.get("costing_method") or "").upper() not in {"STANDARD", "AVERAGE"}:
                raise WipMethodIncompatible(
                    "WIP assemblies require STANDARD or AVERAGE costing", details={"item_id": str(item["id"])}
                )
        values = dict(payload)
        values["item_id"] = _uuid(payload.get("item_id"))
        row = await self._create("assembly_item", values)
        return serialize(row) or {}

    async def list_assembly_items(self, *, assembly_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = (
            "SELECT ai.*, i.item_number, i.display_name FROM manufacturing.assembly_item ai "
            "JOIN item_master.item i ON i.tenant_id = ai.tenant_id AND i.id = ai.item_id "
            "WHERE ai.tenant_id = :tenant_id"
        )
        params: dict[str, Any] = {"limit": max(1, min(limit, 500))}
        if assembly_type:
            sql += " AND ai.assembly_type = :assembly_type"
            params["assembly_type"] = assembly_type.upper()
        sql += " ORDER BY i.item_number LIMIT :limit"
        return [serialize(row) for row in await self._all(sql, **params)]

    async def get_assembly_item(self, assembly_item_id: Any) -> dict[str, Any]:
        return serialize(await self._assembly(assembly_item_id)) or {}

    async def update_assembly_item(
        self, assembly_item_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {
            "default_bom_id",
            "default_routing_id",
            "unbuild_variance_account_ref",
            "wip_account_ref",
            "build_cost",
            "revision_control",
            "backflush_default",
            "component_yield_percent",
            "round_up_component_qty",
            "is_outsourced",
        }
        row = await self._update(
            "assembly_item", assembly_item_id, payload, allowed=allowed, expected_version=expected_version
        )
        return serialize(row) or {}

    # ------------------------------------------------------------------ BOMs -----------------
    async def create_bom(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        assembly = await self._assembly(payload.get("assembly_item_id"))
        values = dict(payload)
        values["assembly_item_id"] = assembly["id"]
        row = await self._create("bom", values)
        return serialize(row) or {}

    async def list_boms(
        self, *, assembly_item_id: Any | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM manufacturing.bom WHERE tenant_id = :tenant_id"
        params: dict[str, Any] = {"limit": max(1, min(limit, 500))}
        if assembly_item_id:
            query += " AND assembly_item_id = :assembly_item_id"
            params["assembly_item_id"] = _uuid(assembly_item_id)
        if status:
            query += " AND status = :status"
            params["status"] = status.upper()
        query += " ORDER BY created_at DESC LIMIT :limit"
        return [serialize(row) for row in await self._all(query, **params)]

    async def get_bom(self, bom_id: Any) -> dict[str, Any]:
        bom = await self._fetch("bom", bom_id)
        if bom is None:
            raise NotFoundError("BOM not found")
        revisions = await self._all(
            "SELECT * FROM manufacturing.bom_revision WHERE tenant_id = :tenant_id AND bom_id = :bom_id ORDER BY effective_from DESC",
            bom_id=bom["id"],
        )
        result = serialize(bom) or {}
        result["revisions"] = [serialize(row) for row in revisions]
        return result

    async def activate_bom(self, bom_id: Any) -> dict[str, Any]:
        return await self._update("bom", bom_id, {"status": "ACTIVE"})

    async def create_bom_revision(self, bom_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        bom = await self._fetch("bom", bom_id)
        if bom is None:
            raise NotFoundError("BOM not found")
        values = dict(payload)
        values["bom_id"] = bom["id"]
        row = await self._create("bom_revision", values)
        return serialize(row) or {}

    async def list_bom_revisions(self, bom_id: Any) -> list[dict[str, Any]]:
        return [
            serialize(row)
            for row in await self._all(
                "SELECT * FROM manufacturing.bom_revision WHERE tenant_id = :tenant_id AND bom_id = :bom_id ORDER BY effective_from DESC",
                bom_id=_uuid(bom_id),
            )
        ]

    async def get_bom_revision(self, revision_id: Any) -> dict[str, Any]:
        revision = await self._fetch("bom_revision", revision_id)
        if revision is None:
            raise NotFoundError("BOM revision not found")
        components = await self.list_bom_components(revision_id)
        result = serialize(revision) or {}
        result["components"] = components
        return result

    async def activate_bom_revision(self, revision_id: Any) -> dict[str, Any]:
        revision = await self._fetch("bom_revision", revision_id)
        if revision is None:
            raise NotFoundError("BOM revision not found")
        components = await self.list_bom_components(revision_id)
        if not components:
            raise ValidationFailed("cannot activate a BOM revision without components")
        overlap = await self._one(
            """
            SELECT id FROM manufacturing.bom_revision
             WHERE tenant_id = :tenant_id AND bom_id = :bom_id AND id <> :id AND status = 'ACTIVE'
               AND daterange(effective_from, effective_to, '[]') && daterange(:from_date, :to_date, '[]')
             LIMIT 1
            """,
            bom_id=revision["bom_id"],
            id=revision["id"],
            from_date=revision["effective_from"],
            to_date=revision.get("effective_to") or date(9999, 12, 31),
        )
        if overlap is not None:
            raise PolicyViolation("BOM revision effective range overlaps another ACTIVE revision")
        await self._compat_gate(
            revision["bom_id"],
            context="BOM",
            components=components,
            override=False,
            context_refs={},
        )
        row = await self._update(
            "bom_revision",
            revision_id,
            {"status": "ACTIVE", "approved_at": utc_now(), "approved_by": self.actor_id},
        )
        return serialize(row) or {}

    async def update_bom_revision(
        self, revision_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {"revision_code", "effective_from", "effective_to", "notes"}
        return (
            serialize(
                await self._update(
                    "bom_revision",
                    revision_id,
                    payload,
                    allowed=allowed,
                    status_from="DRAFT",
                    expected_version=expected_version,
                )
            )
            or {}
        )

    async def list_bom_components(self, revision_id: Any, *, as_of: date | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT bc.*, i.item_number, i.display_name,
                   COALESCE(bc.component_yield_percent, ai.component_yield_percent) AS effective_yield_percent,
                   COALESCE(bc.round_up_component_qty, ai.round_up_component_qty) AS effective_round_up
              FROM manufacturing.bom_component bc
              JOIN item_master.item i ON i.tenant_id = bc.tenant_id AND i.id = bc.component_item_id
              LEFT JOIN manufacturing.assembly_item ai ON ai.tenant_id = bc.tenant_id AND ai.item_id = bc.component_item_id
             WHERE bc.tenant_id = :tenant_id AND bc.bom_revision_id = :revision_id
             ORDER BY bc.line_number
        """
        rows = await self._all(sql, revision_id=_uuid(revision_id))
        if as_of is None:
            return [serialize(row) or {} for row in rows]
        included: list[dict[str, Any]] = []
        for row in rows:
            controls = await self._all(
                "SELECT * FROM manufacturing.bom_component_control WHERE tenant_id = :tenant_id AND bom_component_id = :id",
                id=row["id"],
            )
            if not controls:
                included.append(row)
                continue
            active = [
                control
                for control in controls
                if control["effective_from"] <= as_of
                and (control.get("effective_to") is None or control["effective_to"] >= as_of)
                and (control.get("obsolete_date") is None or control["obsolete_date"] > as_of)
            ]
            if any(control["is_included"] for control in active):
                included.append(row)
        return [serialize(row) or {} for row in included]

    async def add_bom_component(self, revision_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        revision = await self._fetch("bom_revision", revision_id)
        if revision is None:
            raise NotFoundError("BOM revision not found")
        if revision["status"] != "DRAFT":
            raise InvalidStateTransition("components can only be edited on DRAFT revisions")
        bom = await self._fetch("bom", revision["bom_id"])
        assert bom is not None
        assembly = await self._fetch("assembly_item", bom["assembly_item_id"])
        assert assembly is not None
        component_item_id = _uuid(payload.get("component_item_id"), field="component_item_id")
        if component_item_id == assembly["item_id"]:
            raise ValidationFailed("a BOM cannot contain its own assembly")
        # BUG-036: validate the component reference + positive quantity up-front (4xx, no DB 500).
        item_row = await self._one(
            "SELECT 1 AS ok FROM item_master.item WHERE tenant_id = :tenant_id AND id = :id",
            id=component_item_id,
        )
        if item_row is None:
            raise NotFoundError("component item not found", details={"component_item_id": str(component_item_id)})
        if payload.get("qty_per") is None:
            raise ValidationFailed("qty_per is required", details={"field": "qty_per"})
        qty_per = dec(payload.get("qty_per"))
        if qty_per <= ZERO:
            raise ValidationFailed("qty_per must be > 0", details={"field": "qty_per"})
        await self._assert_no_bom_cycle(assembly["item_id"], component_item_id)
        values = dict(payload)
        values["bom_revision_id"] = revision["id"]
        row = await self._create("bom_component", values)
        return serialize(row) or {}

    async def _assert_no_bom_cycle(self, assembly_item_id: uuid.UUID, component_item_id: uuid.UUID) -> None:
        seen: set[uuid.UUID] = set()
        stack = [component_item_id]
        depth = 0
        max_depth = int(await self._setting("bom.max_depth", 20) or 20)
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            depth += 1
            if depth > max_depth:
                raise BomCycleError("BOM explosion depth exceeded", details={"max_depth": max_depth})
            if current == assembly_item_id:
                raise BomCycleError("BOM cycle detected: the assembly is reachable through its components")
            rows = await self._all(
                "SELECT bc.component_item_id FROM manufacturing.bom_component bc "
                "JOIN manufacturing.bom_revision br ON br.tenant_id = bc.tenant_id AND br.id = bc.bom_revision_id "
                "JOIN manufacturing.bom b ON b.tenant_id = br.tenant_id AND b.id = br.bom_id "
                "JOIN manufacturing.assembly_item ai ON ai.tenant_id = b.tenant_id AND ai.id = b.assembly_item_id "
                "WHERE bc.tenant_id = :tenant_id AND ai.item_id = :item_id",
                item_id=current,
            )
            stack.extend(row["component_item_id"] for row in rows)

    async def update_bom_component(
        self, component_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        row = await self._update(
            "bom_component",
            component_id,
            payload,
            allowed={
                "qty_per",
                "component_yield_percent",
                "round_up_component_qty",
                "operation_sequence",
                "sort_order",
            },
            expected_version=expected_version,
        )
        return serialize(row) or {}

    async def delete_bom_component(self, component_id: Any) -> None:
        row = await self._fetch("bom_component", component_id)
        if row is None:
            raise NotFoundError("BOM component not found")
        revision = await self._fetch("bom_revision", row["bom_revision_id"])
        if revision is None or revision["status"] != "DRAFT":
            raise InvalidStateTransition("components can only be removed from DRAFT revisions")
        await self._exec(
            "DELETE FROM manufacturing.bom_component WHERE tenant_id = :tenant_id AND id = :id", id=row["id"]
        )

    async def upsert_component_control(self, component_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        component = await self._fetch("bom_component", component_id)
        if component is None:
            raise NotFoundError("BOM component not found")
        existing = await self._one(
            "SELECT id FROM manufacturing.bom_component_control WHERE tenant_id = :tenant_id "
            "AND bom_component_id = :component_id AND control_type = :control_type AND effective_from = :effective_from",
            component_id=component["id"],
            control_type=str(payload.get("control_type") or "EFFECTIVE_DATE").upper(),
            effective_from=payload.get("effective_from"),
        )
        values = dict(payload)
        values["bom_component_id"] = component["id"]
        if existing is not None:
            row = await self._update(
                "bom_component_control",
                existing["id"],
                values,
                allowed={"revision_code", "effective_from", "effective_to", "obsolete_date", "is_included"},
            )
        else:
            row = await self._create("bom_component_control", values)
        return serialize(row) or {}

    async def list_component_controls(self, component_id: Any) -> list[dict[str, Any]]:
        return [
            serialize(row)
            for row in await self._all(
                "SELECT * FROM manufacturing.bom_component_control WHERE tenant_id = :tenant_id AND bom_component_id = :id ORDER BY effective_from",
                id=_uuid(component_id),
            )
        ]

    async def resolve_bom(
        self,
        assembly_item_id: Any,
        *,
        as_of: date | None = None,
        bom_revision_id: Any | None = None,
        qty_ordered: Any = 1,
        location_id: Any | None = None,
    ) -> list[dict[str, Any]]:
        """Resolve the effective multi-level component set (phantom-expanded, yield/round-up applied)."""
        moment = as_of or date.today()
        assembly = await self._fetch("assembly_item", assembly_item_id)
        if assembly is None:
            raise NotFoundError("assembly item not found")
        result: list[dict[str, Any]] = []
        await self._explode(
            assembly["id"],
            qty_ordered=qty_ordered,
            as_of=moment,
            revision_id=bom_revision_id,
            level=1,
            result=result,
            visited=(),
        )
        return result

    async def _resolve_revision(
        self, assembly_item_id: uuid.UUID, *, as_of: date, revision_id: Any | None
    ) -> dict[str, Any] | None:
        if revision_id is not None:
            # BUG-013: an explicit revision must exist, belong to this assembly and be valid UUID;
            # never silently fall back to the active BOM when the caller supplied a revision.
            revision = await self._fetch("bom_revision", revision_id)
            if revision is None:
                raise NotFoundError(
                    "bom revision not found", details={"bom_revision_id": str(revision_id)}
                )
            bom = await self._fetch("bom", revision["bom_id"])
            if bom is None or _uuid(bom["assembly_item_id"]) != _uuid(assembly_item_id):
                raise NotFoundError(
                    "bom revision does not belong to this assembly",
                    details={"bom_revision_id": str(revision_id), "assembly_item_id": str(assembly_item_id)},
                )
            return revision
        bom = await self._one(
            "SELECT * FROM manufacturing.bom WHERE tenant_id = :tenant_id AND assembly_item_id = :assembly_item_id "
            "AND status = 'ACTIVE' ORDER BY is_default DESC, created_at LIMIT 1",
            assembly_item_id=assembly_item_id,
        )
        if bom is None:
            return None
        revisions = await self._all(
            "SELECT * FROM manufacturing.bom_revision WHERE tenant_id = :tenant_id AND bom_id = :bom_id "
            "AND status = 'ACTIVE' AND effective_from <= :as_of "
            "AND (effective_to IS NULL OR effective_to >= :as_of) ORDER BY effective_from DESC LIMIT 1",
            bom_id=bom["id"],
            as_of=as_of,
        )
        return revisions[0] if revisions else None

    async def _explode(
        self,
        assembly_item_id: uuid.UUID,
        *,
        qty_ordered: Decimal,
        as_of: date,
        revision_id: Any | None,
        level: int,
        result: list[dict[str, Any]],
        visited: tuple[uuid.UUID, ...],
    ) -> None:
        assembly = await self._fetch("assembly_item", assembly_item_id)
        if assembly is None:
            return
        max_depth = int(await self._setting("bom.max_depth", 20) or 20)
        if level > max_depth:
            raise BomCycleError("BOM explosion depth exceeded", details={"max_depth": max_depth})
        if assembly_item_id in visited:
            raise BomCycleError("BOM cycle detected during explosion")
        revision = await self._resolve_revision(assembly_item_id, as_of=as_of, revision_id=revision_id)
        if revision is None:
            return
        components = await self.list_bom_components(revision["id"], as_of=as_of)
        for component in components:
            component_item = await self._item(component["component_item_id"])
            qty_per = dec(component["qty_per"])
            yield_percent = component.get("effective_yield_percent")
            round_up = bool(component.get("effective_round_up") or component.get("round_up_component_qty"))
            required = component_requirement(qty_per, qty_ordered, yield_percent=yield_percent, round_up=round_up)
            component_uom = component.get("uom_id") or await self._uom(component_item)
            child_assembly = await self._one(
                "SELECT * FROM manufacturing.assembly_item WHERE tenant_id = :tenant_id AND item_id = :item_id",
                item_id=_uuid(component["component_item_id"]),
            )
            is_phantom = bool(component.get("is_phantom")) or (
                child_assembly is not None and str(child_assembly["assembly_type"]) == "PHANTOM"
            )
            if is_phantom:
                await self._explode(
                    child_assembly["id"] if child_assembly else component["component_item_id"],
                    qty_ordered=required,
                    as_of=as_of,
                    revision_id=None,
                    level=level + 1,
                    result=result,
                    visited=visited + (assembly_item_id,),
                )
                continue
            result.append(
                {
                    "level": level,
                    "component_item_id": str(component["component_item_id"]),
                    "item_number": component_item["item_number"],
                    "qty_required": str(required),
                    "qty_per": str(qty_per),
                    "uom_id": str(component_uom),
                    "component_yield_percent": str(yield_percent) if yield_percent is not None else None,
                    "round_up_component_qty": round_up,
                    "is_phantom": False,
                    "operation_sequence": component.get("operation_sequence"),
                    "source_bom_component_id": str(component["id"]),
                    "bom_revision_id": str(revision["id"]),
                }
            )

    async def bom_inquiry(self, assembly_item_id: Any, *, qty: Any = 1, as_of: date | None = None) -> dict[str, Any]:
        assembly = await self._assembly(assembly_item_id)
        lines = await self.resolve_bom(assembly["id"], as_of=as_of, qty_ordered=qty)
        return {
            "assembly_item_id": str(assembly["id"]),
            "item_number": assembly["item_number"],
            "qty": str(qty),
            "lines": lines,
        }

    async def where_used(self, component_item_id: Any, *, limit: int = 200) -> dict[str, Any]:
        item = await self._item(component_item_id)
        rows = await self._all(
            """
            SELECT bc.component_item_id, b.bom_code, br.revision_code, br.status, ai.id AS assembly_item_id,
                   i.item_number AS assembly_item_number
              FROM manufacturing.bom_component bc
              JOIN manufacturing.bom_revision br ON br.tenant_id = bc.tenant_id AND br.id = bc.bom_revision_id
              JOIN manufacturing.bom b ON b.tenant_id = br.tenant_id AND b.id = br.bom_id
              JOIN manufacturing.assembly_item ai ON ai.tenant_id = b.tenant_id AND ai.id = b.assembly_item_id
              JOIN item_master.item i ON i.tenant_id = ai.tenant_id AND i.id = ai.item_id
             WHERE bc.tenant_id = :tenant_id AND bc.component_item_id = :item_id
             ORDER BY i.item_number LIMIT :limit
            """,
            item_id=item["id"],
            limit=min(limit, 500),
        )
        return {
            "component_item_id": str(item["id"]),
            "item_number": item["item_number"],
            "parents": [serialize(row) for row in rows],
        }

    async def costed_bom_inquiry(
        self, assembly_item_id: Any, *, qty: Any = 1, as_of: date | None = None
    ) -> dict[str, Any]:
        from app.contracts.costing.reads import resolve_item_unit_costs

        assembly = await self._assembly(assembly_item_id)
        try:
            quantity = _qty(1 if qty is None else qty)
        except Exception as exc:  # noqa: BLE001 - malformed query value is a validation error
            raise ValidationFailed("qty must be a positive number", details={"field": "qty"}) from exc
        if quantity <= 0:
            raise ValidationFailed("qty must be > 0", details={"field": "qty"})
        moment = as_of or date.today()
        lines = await self.resolve_bom(assembly["id"], as_of=moment, qty_ordered=quantity)
        cost_basis = await resolve_item_unit_costs(
            self.session,
            self.tenant_id,
            [str(line["component_item_id"]) for line in lines],
            as_of=moment,
        )
        total = ZERO
        costed_lines: list[dict[str, Any]] = []
        for line in lines:
            basis = cost_basis.get(
                str(line["component_item_id"]),
                {"unit_cost": ZERO, "costing_method": "AVERAGE", "source": "NONE"},
            )
            unit_cost = dec(basis["unit_cost"])
            extended = _qty(unit_cost * dec(line["qty_required"]))
            total += extended
            costed_lines.append(
                {
                    **line,
                    "unit_cost": str(unit_cost),
                    "extended_cost": str(extended),
                    "costing_method": basis["costing_method"],
                    "cost_source": basis["source"],
                }
            )
        method = str(assembly.get("costing_method") or "AVERAGE").upper()
        return {
            "assembly_item_id": str(assembly["id"]),
            "qty": str(quantity),
            "as_of": moment.isoformat(),
            "method": method,
            "costing_method": method,
            "build_cost": str(total),
            "lines": costed_lines,
        }

    # ================================================================ routing / work centres ==
    async def create_routing(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._item(payload.get("item_id"))
        return serialize(await self._create("routing", payload)) or {}

    async def list_routings(
        self, *, item_id: Any | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM manufacturing.routing WHERE tenant_id = :tenant_id"
        params: dict[str, Any] = {"limit": max(1, min(limit, 500))}
        if item_id:
            query += " AND item_id = :item_id"
            params["item_id"] = _uuid(item_id)
        if status:
            query += " AND status = :status"
            params["status"] = status.upper()
        query += " ORDER BY created_at DESC LIMIT :limit"
        return [serialize(row) for row in await self._all(query, **params)]

    async def get_routing(self, routing_id: Any) -> dict[str, Any]:
        routing = await self._fetch("routing", routing_id)
        if routing is None:
            raise NotFoundError("routing not found")
        steps = await self._all(
            "SELECT rs.*, wc.code AS work_center_code FROM manufacturing.routing_step rs "
            "JOIN manufacturing.work_center wc ON wc.tenant_id = rs.tenant_id AND wc.id = rs.work_center_id "
            "WHERE rs.tenant_id = :tenant_id AND rs.routing_id = :id ORDER BY rs.sequence",
            id=routing["id"],
        )
        result = serialize(routing) or {}
        result["steps"] = [serialize(step) for step in steps]
        return result

    async def activate_routing(self, routing_id: Any) -> dict[str, Any]:
        routing = await self._fetch("routing", routing_id)
        if routing is None:
            raise NotFoundError("routing not found")
        steps = await self._all(
            "SELECT id FROM manufacturing.routing_step WHERE tenant_id = :tenant_id AND routing_id = :id",
            id=routing["id"],
        )
        if not steps:
            raise ValidationFailed("cannot activate a routing without steps")
        return serialize(await self._update("routing", routing_id, {"status": "ACTIVE"})) or {}

    async def update_routing(
        self, routing_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        return (
            serialize(
                await self._update(
                    "routing",
                    routing_id,
                    payload,
                    allowed={"routing_code", "name", "is_default", "effective_from", "effective_to"},
                    status_from="DRAFT",
                    expected_version=expected_version,
                )
            )
            or {}
        )

    async def add_routing_step(self, routing_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        routing = await self._fetch("routing", routing_id)
        if routing is None:
            raise NotFoundError("routing not found", details={"routing_id": str(routing_id)})
        if payload.get("work_center_id") is None:
            raise ValidationFailed("work_center_id is required", details={"field": "work_center_id"})
        work_center = await self._fetch("work_center", payload.get("work_center_id"))
        if work_center is None:
            raise NotFoundError("work center not found", details={"work_center_id": str(payload.get("work_center_id"))})
        sequence = payload.get("sequence")
        if sequence is None:
            raise ValidationFailed("sequence must be a positive integer", details={"field": "sequence"})
        try:
            sequence_int = int(str(sequence).strip())
        except (TypeError, ValueError) as exc:
            raise ValidationFailed("sequence must be a positive integer", details={"field": "sequence"}) from exc
        if sequence_int <= 0:
            raise ValidationFailed("sequence must be > 0", details={"field": "sequence"})
        existing = await self._one(
            "SELECT id FROM manufacturing.routing_step WHERE tenant_id = :tenant_id AND routing_id = :routing "
            "AND sequence = :sequence",
            routing=_uuid(routing_id), sequence=sequence_int,
        )
        if existing is not None:
            raise DuplicateDocument(
                "routing step sequence already exists",
                details={"routing_id": str(routing_id), "sequence": sequence_int},
            )
        values = dict(payload)
        values["routing_id"] = _uuid(routing_id)
        return serialize(await self._create("routing_step", values)) or {}

    async def update_routing_step(
        self, step_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {
            "description",
            "work_center_id",
            "setup_time_minutes",
            "run_time_per_unit_minutes",
            "cost_category_id",
            "is_outsourced",
        }
        return (
            serialize(
                await self._update(
                    "routing_step", step_id, payload, allowed=allowed, expected_version=expected_version
                )
            )
            or {}
        )

    async def add_routing_step_charge(self, step_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._fetch("routing_step", step_id)
        values = dict(payload)
        values["routing_step_id"] = _uuid(step_id)
        return serialize(await self._create("routing_step_charge", values)) or {}

    async def list_work_centers(self, limit: int = 100) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("work_center", limit=limit)]

    async def create_work_center(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not str(payload.get("code") or "").strip():
            raise ValidationFailed("work center code is required", details={"field": "code"})
        if not str(payload.get("name") or "").strip():
            raise ValidationFailed("work center name is required", details={"field": "name"})
        return serialize(await self._create("work_center", payload)) or {}

    async def update_work_center(
        self, work_center_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {
            "name",
            "location_id",
            "calendar_id",
            "group_id",
            "cost_per_hour",
            "capacity_hours_per_day",
            "efficiency_percent",
            "is_active",
        }
        return (
            serialize(
                await self._update(
                    "work_center", work_center_id, payload, allowed=allowed, expected_version=expected_version
                )
            )
            or {}
        )

    async def create_work_center_group(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return serialize(await self._create("work_center_group", payload)) or {}

    async def list_work_center_groups(self) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("work_center_group")]

    async def create_work_center_calendar(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return serialize(await self._create("work_center_calendar", payload)) or {}

    async def list_work_center_calendars(self) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("work_center_calendar")]

    async def upsert_calendar_days(self, calendar_id: Any, days: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        await self._fetch("work_center_calendar", calendar_id)
        stored: list[dict[str, Any]] = []
        for day in days:
            values = dict(day)
            values["calendar_id"] = _uuid(calendar_id)
            existing = await self._one(
                "SELECT id FROM manufacturing.work_center_calendar_day WHERE tenant_id = :tenant_id AND calendar_id = :calendar_id "
                "AND day_of_week IS NOT DISTINCT FROM :day_of_week AND specific_date IS NOT DISTINCT FROM :specific_date AND shift_code = :shift_code",
                calendar_id=values["calendar_id"],
                day_of_week=values.get("day_of_week"),
                specific_date=values.get("specific_date"),
                shift_code=values.get("shift_code", "DAY"),
            )
            if existing is not None:
                row = await self._update("work_center_calendar_day", existing["id"], values)
            else:
                row = await self._create("work_center_calendar_day", values)
            stored.append(serialize(row) or {})
        return stored

    async def create_cost_template(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return serialize(await self._create("manufacturing_cost_template", payload)) or {}

    async def list_cost_templates(self) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("manufacturing_cost_template")]

    async def add_cost_template_line(self, template_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._fetch("manufacturing_cost_template", template_id)
        values = dict(payload)
        values["template_id"] = _uuid(template_id)
        return serialize(await self._create("manufacturing_cost_template_line", values)) or {}

    # ==================================================================== work orders ========
    async def create_work_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._require_enabled()
        assembly = await self._assembly(payload.get("assembly_item_id"))
        assembly_type = str(assembly["assembly_type"])
        if assembly_type in {"PHANTOM", "MATRIX_PARENT"}:
            raise PolicyViolation("phantom/matrix-parent assemblies cannot be work orders")
        wo_type = str(payload.get("wo_type") or ("WIP" if assembly_type == "WIP" else "STANDARD")).upper()
        if wo_type == "WIP":
            await self._require_enabled(wip=True)
            if str(assembly.get("costing_method") or "").upper() not in {"STANDARD", "AVERAGE"}:
                raise WipMethodIncompatible("WIP work orders require STANDARD or AVERAGE costing")
        qty_ordered = qty(payload.get("qty_ordered"))
        if qty_ordered <= 0:
            raise ValidationFailed("qty_ordered must be > 0")
        uom_id = payload.get("uom_id") or await self._uom(assembly)
        start_date = to_date(payload.get("start_date")) or date.today()
        end_date = to_date(payload.get("end_date")) or start_date
        if end_date < start_date:
            raise ValidationFailed("end_date must be >= start_date")
        bom_revision = await self._resolve_revision(
            assembly["id"], as_of=start_date, revision_id=payload.get("bom_revision_id")
        )
        routing = None
        routing_id = payload.get("routing_id")
        if routing_id is not None:
            # BUG-013: validate an explicit routing reference (existence, tenant, assembly item) so
            # unknown ids are a 404 instead of a DB 500.
            routing = await self._fetch("routing", routing_id)
            if routing is None:
                raise NotFoundError("routing not found", details={"routing_id": str(routing_id)})
            if _uuid(routing["item_id"]) != _uuid(assembly["item_id"]):
                raise NotFoundError(
                    "routing does not belong to this assembly",
                    details={"routing_id": str(routing_id), "assembly_item_id": str(assembly["id"])},
                )
        resolved_routing_id = routing["id"] if routing is not None else None
        document_number = payload.get("document_number") or await self._next_number("WO")
        header = await self._create(
            "work_order",
            {
                "document_number": document_number,
                "transaction_date": start_date,
                "status": "PLANNED",
                "assembly_item_id": assembly["id"],
                "wo_type": wo_type,
                "qty_ordered": qty_ordered,
                "uom_id": uom_id,
                "bom_revision_id": bom_revision["id"] if bom_revision else None,
                "routing_id": resolved_routing_id,
                "wip_location_id": payload.get("wip_location_id"),
                "start_date": start_date,
                "end_date": end_date,
                "parent_work_order_id": payload.get("parent_work_order_id"),
                "external_sales_ref": payload.get("external_sales_ref"),
                "memo": payload.get("memo"),
            },
        )
        line = await self._create(
            "work_order_line",
            {
                "work_order_id": header["id"],
                "line_number": 1,
                "assembly_item_id": assembly["id"],
                "qty_ordered": qty_ordered,
                "uom_id": uom_id,
                "due_date": end_date,
                "status": "PLANNED",
                "bom_revision_id": bom_revision["id"] if bom_revision else None,
                "routing_id": resolved_routing_id,
            },
        )
        components = await self.resolve_bom(
            assembly["id"],
            as_of=start_date,
            bom_revision_id=bom_revision["id"] if bom_revision else None,
            qty_ordered=qty_ordered,
        )
        for line_number, component in enumerate(components, start=1):
            await self._create(
                "work_order_component",
                {
                    "work_order_line_id": line["id"],
                    "line_number": line_number,
                    "component_item_id": _uuid(component["component_item_id"]),
                    "qty_required": dec(component["qty_required"]),
                    "uom_id": _uuid(component["uom_id"]),
                    "component_yield_percent": dec(component["component_yield_percent"])
                    if component.get("component_yield_percent")
                    else None,
                    "round_up_component_qty": bool(component.get("round_up_component_qty")),
                    "over_issue_tolerance": dec(await self._setting("over_issue_tolerance_pct", 0) or 0),
                    "operation_sequence": component.get("operation_sequence"),
                    "is_phantom": bool(component.get("is_phantom")),
                    "source_bom_component_id": _uuid(component["source_bom_component_id"])
                    if component.get("source_bom_component_id")
                    else None,
                },
            )
        if routing is not None:
            steps = await self._all(
                "SELECT * FROM manufacturing.routing_step WHERE tenant_id = :tenant_id AND routing_id = :id ORDER BY sequence",
                id=routing["id"],
            )
            for step in steps:
                await self._create(
                    "work_order_operation",
                    {
                        "work_order_id": header["id"],
                        "sequence": int(step["sequence"]),
                        "routing_step_id": step["id"],
                        "work_center_id": step["work_center_id"],
                        "status": "PENDING",
                    },
                )
        await self._compat_gate(
            assembly["id"],
            context="WO",
            components=[
                {"item_id": component["component_item_id"], "qty": component["qty_required"]}
                for component in components
            ],
            override=bool(payload.get("compat_override")),
            context_refs=payload.get("compat_context_refs") or {},
            override_reason=payload.get("compat_override_reason"),
            persist=bool(payload.get("compat_validate")),
        )
        result = await self.get_work_order(header["id"])
        await self._emit_manufacturing_event(
            "work_order.created",
            aggregate_type="WORK_ORDER",
            aggregate_id=header["id"],
            payload={
                "work_order_id": str(header["id"]),
                "assembly_item_id": str(header["assembly_item_id"]),
                "qty": str(dec(header["qty_ordered"])),
                "wo_type": wo_type,
                "lines": [
                    {
                        "line_number": line["line_number"],
                        "assembly_item_id": line["assembly_item_id"],
                        "qty_ordered": str(dec(line["qty_ordered"])),
                    }
                    for line in result["lines"]
                ],
                "components": [
                    {
                        "component_id": component["id"],
                        "item_id": component["component_item_id"],
                        "qty_required": str(dec(component["qty_required"])),
                    }
                    for component in result["components"]
                ],
            },
        )
        return result

    async def list_work_orders(
        self,
        *,
        status: str | None = None,
        assembly_item_id: Any | None = None,
        external_sales_ref: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT wo.*, i.item_number, i.display_name FROM manufacturing.work_order wo "
            "JOIN manufacturing.assembly_item ai ON ai.tenant_id = wo.tenant_id AND ai.id = wo.assembly_item_id "
            "JOIN item_master.item i ON i.tenant_id = ai.tenant_id AND i.id = ai.item_id WHERE wo.tenant_id = :tenant_id"
        )
        params: dict[str, Any] = {"limit": max(1, min(limit, 500)), "offset": max(0, offset)}
        if status:
            query += " AND wo.status = :status"
            params["status"] = status.upper()
        if assembly_item_id:
            query += " AND wo.assembly_item_id = :assembly_item_id"
            params["assembly_item_id"] = _uuid(assembly_item_id)
        if external_sales_ref:
            query += " AND wo.external_sales_ref = :external_sales_ref"
            params["external_sales_ref"] = external_sales_ref
        query += " ORDER BY wo.created_at DESC LIMIT :limit OFFSET :offset"
        return [serialize(row) for row in await self._all(query, **params)]

    async def get_work_order(self, work_order_id: Any) -> dict[str, Any]:
        header = await self._one(
            "SELECT * FROM manufacturing.work_order WHERE tenant_id = :tenant_id AND id = :id",
            id=_uuid(work_order_id),
        )
        if header is None:
            raise NotFoundError("work order not found")
        lines = await self._all(
            "SELECT * FROM manufacturing.work_order_line WHERE tenant_id = :tenant_id AND work_order_id = :id ORDER BY line_number",
            id=header["id"],
        )
        components: list[dict[str, Any]] = []
        for line in lines:
            components.extend(
                await self._all(
                    "SELECT woc.*, i.item_number FROM manufacturing.work_order_component woc "
                    "JOIN item_master.item i ON i.tenant_id = woc.tenant_id AND i.id = woc.component_item_id "
                    "WHERE woc.tenant_id = :tenant_id AND woc.work_order_line_id = :line_id ORDER BY woc.line_number",
                    line_id=line["id"],
                )
            )
        operations = await self._all(
            "SELECT * FROM manufacturing.work_order_operation WHERE tenant_id = :tenant_id AND work_order_id = :id ORDER BY sequence",
            id=header["id"],
        )
        result = serialize(header) or {}
        result["lines"] = [serialize(line) for line in lines]
        result["components"] = [serialize(component) for component in components]
        result["operations"] = [serialize(operation) for operation in operations]
        return result

    async def update_work_order(
        self, work_order_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        if header["status"] not in {"PLANNED", "FIRM_PLANNED"}:
            raise InvalidStateTransition("only planned work orders can be edited")
        allowed = {"end_date", "start_date", "wip_location_id", "external_sales_ref", "memo", "routing_id"}
        row = await self._update(
            "work_order", work_order_id, payload, allowed=allowed, expected_version=expected_version
        )
        return await self.get_work_order(row["id"])

    async def firm_work_order(self, work_order_id: Any) -> dict[str, Any]:
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        if is_same_state(header["status"], "FIRM_PLANNED"):
            return await self.get_work_order(work_order_id)
        require_transition("work_order", header["status"], "FIRM_PLANNED")
        await self._update("work_order", work_order_id, {"status": "FIRM_PLANNED", "firm_planned_at": utc_now()})
        result = await self.get_work_order(work_order_id)
        await self._emit_manufacturing_event(
            "work_order.firmed",
            aggregate_type="WORK_ORDER",
            aggregate_id=header["id"],
            payload={
                "work_order_id": str(header["id"]),
                "firm_planned_at": result.get("firm_planned_at"),
            },
        )
        return result

    async def release_work_order(self, work_order_id: Any, *, wip_location_id: Any | None = None) -> dict[str, Any]:
        await self._require_enabled()
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        if is_same_state(header["status"], "RELEASED"):
            return await self.get_work_order(work_order_id)
        require_transition("work_order", header["status"], "RELEASED")
        if header["wo_type"] == "WIP":
            await self._require_enabled(wip=True)
        details = await self.get_work_order(work_order_id)
        await self._compat_gate(
            header["assembly_item_id"],
            context="WO",
            components=[
                {"item_id": component["component_item_id"], "qty": component["qty_required"]}
                for component in details["components"]
            ],
            override=False,
            context_refs={},
            persist=False,
        )
        effective_location = wip_location_id or header.get("wip_location_id") or await self._default_location()
        committed, commitment_rows = await self._commit_work_order_components(
            header, details, location_id=effective_location
        )
        await self._update(
            "work_order",
            work_order_id,
            {
                "status": "RELEASED",
                "released_at": utc_now(),
                "wip_location_id": wip_location_id or header.get("wip_location_id"),
            },
        )
        await self._exec(
            "UPDATE manufacturing.work_order_line SET status = 'RELEASED', updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo AND status = 'PLANNED'",
            wo=header["id"],
        )
        result = await self.get_work_order(work_order_id)
        result["components_committed"] = committed
        result["commitments"] = commitment_rows
        await self._emit_manufacturing_event(
            "work_order.released",
            aggregate_type="WORK_ORDER",
            aggregate_id=header["id"],
            payload={
                "work_order_id": str(header["id"]),
                "wo_type": header["wo_type"],
                "wip_location_id": str(effective_location),
                "components": [
                    {
                        "component_id": component["id"],
                        "item_id": component["component_item_id"],
                        "qty_required": str(dec(component["qty_required"])),
                        "qty_committed": str(dec(component.get("qty_committed") or 0)),
                        "qty_issued": str(dec(component.get("qty_issued") or 0)),
                        "uom_id": component["uom_id"],
                    }
                    for component in result["components"]
                ],
                "commitments": commitment_rows,
            },
        )
        return result

    async def void_work_order(self, work_order_id: Any, *, reason: str = "") -> dict[str, Any]:
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        if header["status"] in {"BUILT", "CLOSED"}:
            raise InvalidStateTransition("posted work orders must be reversed before voiding")
        posted = await self._one(
            "SELECT id FROM manufacturing.wip_transaction WHERE tenant_id = :tenant_id AND work_order_id = :wo AND status = 'POSTED' LIMIT 1",
            wo=header["id"],
        )
        if posted is not None:
            raise InvalidStateTransition("work order has posted WIP transactions; reverse them first")
        require_transition("work_order", header["status"], "VOID")
        released = await self._release_work_order_commitments(header["id"])
        await self._update("work_order", work_order_id, {"status": "VOID"})
        result = await self.get_work_order(work_order_id)
        result["released_commitments"] = released
        await self._emit_manufacturing_event(
            "work_order.voided",
            aggregate_type="WORK_ORDER",
            aggregate_id=header["id"],
            payload={
                "work_order_id": str(header["id"]),
                "reason": reason,
                "released_commitments": released,
            },
        )
        return result

    async def reopen_work_order(self, work_order_id: Any, *, reason: str = "") -> dict[str, Any]:
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        was_closed = is_same_state(header["status"], "CLOSED")
        require_transition("work_order", header["status"], "RELEASED")
        require_reopen_allowed(header["wo_type"])
        await self._update("work_order", work_order_id, {"status": "RELEASED"})
        committed = 0
        if was_closed:
            # Close released the component commitments; reopening re-raises them for remaining demand.
            details = await self.get_work_order(work_order_id)
            location_id = header.get("wip_location_id") or await self._default_location()
            committed, _ = await self._commit_work_order_components(header, details, location_id=location_id)
        result = await self.get_work_order(work_order_id)
        result["components_recommitted"] = committed
        await self._emit_manufacturing_event(
            "work_order.reopened",
            aggregate_type="WORK_ORDER",
            aggregate_id=header["id"],
            payload={"work_order_id": str(header["id"]), "reason": reason},
        )
        return result

    async def pick_requirements(self, work_order_id: Any) -> dict[str, Any]:
        details = await self.get_work_order(work_order_id)
        requirements = []
        for component in details["components"]:
            remaining = dec(component["qty_required"]) - dec(component.get("qty_issued") or 0)
            if remaining <= 0:
                continue
            requirements.append(
                {
                    "component_item_id": component["component_item_id"],
                    "item_number": component.get("item_number"),
                    "qty_required": component["qty_required"],
                    "qty_issued": component.get("qty_issued") or "0",
                    "qty_remaining": str(remaining),
                    "uom_id": component["uom_id"],
                    "wip_location_id": details.get("wip_location_id"),
                    "lot_required": False,
                }
            )
        return {"work_order_id": details["id"], "components": requirements}

    # ==================================================================== WIP flow ============
    async def issue_components(self, work_order_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._require_enabled(wip=True)
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        if header["status"] not in {"RELEASED", "IN_PROCESS"}:
            raise InvalidStateTransition("components can only be issued to a released/in-process work order")
        details = await self.get_work_order(work_order_id)
        requested = payload.get("lines")
        if requested is None:
            lines = [
                {
                    "work_order_component_id": component["id"],
                    "qty": str(dec(component["qty_required"]) - dec(component.get("qty_issued") or 0)),
                }
                for component in details["components"]
                if dec(component["qty_required"]) > dec(component.get("qty_issued") or 0)
            ]
        else:
            lines = list(requested)
        if not lines:
            raise ValidationFailed("nothing to issue")
        wip_location = payload.get("location_id") or header.get("wip_location_id") or await self._default_location()
        status_id = payload.get("inventory_status_id") or await self._default_status()
        transaction_date = payload.get("transaction_date") or date.today()
        component_map = {component["id"]: component for component in details["components"]}
        doc = await self._create(
            "wip_transaction",
            {
                "document_number": payload.get("document_number") or await self._next_number("WIP"),
                "transaction_date": transaction_date,
                "status": "DRAFT",
                "wip_transaction_type": "ISSUE",
                "work_order_id": header["id"],
                "is_backflush": bool(payload.get("is_backflush", False)),
                "memo": payload.get("memo"),
            },
        )
        movements: list[dict[str, Any]] = []
        value_issued = dec(payload.get("value_issued") or 0)
        total_issue_qty = sum((qty(line.get("qty")) for line in lines), ZERO)
        allocated_value = ZERO
        for index, line in enumerate(lines, start=1):
            component = component_map.get(str(line.get("work_order_component_id")))
            if component is None:
                raise ValidationFailed("unknown work_order_component_id", details={"line": line})
            quantity = qty(line.get("qty"))
            if quantity <= 0:
                raise ValidationFailed("issue qty must be > 0")
            already = dec(component.get("qty_issued") or 0)
            tolerance = dec(component.get("over_issue_tolerance") or 0)
            allowed = dec(component["qty_required"]) * (1 + tolerance / 100)
            if already + quantity > allowed + YIELD_EPSILON:
                raise WoOverBuild(
                    "component over-issue exceeds tolerance",
                    details={
                        "component_id": component["id"],
                        "max": str(allowed),
                        "requested": str(already + quantity),
                    },
                )
            item = await self._item(component["component_item_id"])
            if index == len(lines):
                line_value = value_issued - allocated_value
            else:
                line_value = (
                    qty(value_issued * quantity / total_issue_qty) if total_issue_qty > ZERO else ZERO
                )
            allocated_value += line_value
            line_unit_cost = qty(line_value / quantity) if quantity > ZERO else ZERO
            await self._create(
                "wip_transaction_line",
                {
                    "wip_transaction_id": doc["id"],
                    "line_number": index,
                    "item_id": item["id"],
                    "qty": quantity,
                    "uom_id": component["uom_id"],
                    "unit_cost": line_unit_cost,
                    "value_base": line_value,
                    "is_assembly_output": False,
                    "work_order_component_id": _uuid(component["id"]),
                    "location_id": _uuid(wip_location),
                    "inventory_status_id": _uuid(status_id),
                },
            )
            movements.append(
                {
                    "item_id": str(item["id"]),
                    "location_id": str(wip_location),
                    "inventory_status_id": str(status_id),
                    "qty": str(-quantity),
                    "movement_type": "WIP_ISSUE",
                    "source_line_ref": str(index),
                }
            )
        result = await self.posting.post_wip_issue(
            transaction_date=transaction_date,
            source_doc_type="WIP_TRANSACTION",
            source_doc_id=str(doc["id"]),
            idempotency_key=payload.get("idempotency_key") or f"wip-issue:{doc['id']}",
            movements=movements,
        )
        issue_quantities: dict[str, Decimal] = {}
        for line in lines:
            component = component_map[str(line["work_order_component_id"])]
            quantity = qty(line.get("qty"))
            issue_quantities[component["id"]] = issue_quantities.get(component["id"], ZERO) + quantity
            await self._exec(
                "UPDATE manufacturing.work_order_component SET qty_issued = qty_issued + :qty, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                qty=quantity,
                id=_uuid(component["id"]),
            )
        await self._update(
            "wip_transaction",
            doc["id"],
            {"status": "POSTED", "posted_transaction_id": _uuid(result["transaction_id"], field="transaction_id")},
        )
        if header["status"] == "RELEASED":
            await self._update("work_order", header["id"], {"status": "IN_PROCESS"})
        await self._bump_wip_balance(
            header["id"], qty_issued=sum((qty(line.get("qty")) for line in lines), ZERO), value_issued=value_issued
        )
        consumed = await self._consume_work_order_commitments(
            header["id"],
            issue_quantities,
            transaction_id=str(result.get("transaction_id") or ""),
        )
        wip_transaction = await self.get_wip_transaction(doc["id"])
        await self._emit_manufacturing_event(
            "wip.issued",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=doc["id"],
            payload={
                "wip_transaction_id": str(doc["id"]),
                "work_order_id": str(header["id"]),
                "is_backflush": bool(payload.get("is_backflush", False)),
                "lines": [
                    {
                        "line_number": line["line_number"],
                        "item_id": line["item_id"],
                        "qty": str(dec(line["qty"])),
                        "uom_id": line["uom_id"],
                        "work_order_component_id": line.get("work_order_component_id"),
                        "location_id": line["location_id"],
                    }
                    for line in wip_transaction["lines"]
                ],
                "value_issued": str(value_issued),
                "commitments": consumed,
            },
        )
        await self._emit_manufacturing_event(
            "component.consumed",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=doc["id"],
            payload={
                "source_ref": str(doc["id"]),
                "source_type": "WIP_ISSUE",
                "work_order_id": str(header["id"]),
                "components": [
                    {
                        "item_id": component_map[str(line["work_order_component_id"])]["component_item_id"],
                        "component_item_id": component_map[str(line["work_order_component_id"])]["component_item_id"],
                        "qty": str(qty(line.get("qty"))),
                        "work_order_component_id": str(line["work_order_component_id"]),
                        "location_id": str(wip_location),
                        "inventory_status_id": str(status_id),
                    }
                    for line in lines
                ],
            },
        )
        return {**wip_transaction, "posting": result, "commitments_consumed": consumed}

    async def get_wip_transaction(self, wip_transaction_id: Any) -> dict[str, Any]:
        transaction = await self._fetch("wip_transaction", wip_transaction_id)
        if transaction is None:
            raise NotFoundError("WIP transaction not found")
        lines = await self._all(
            "SELECT * FROM manufacturing.wip_transaction_line WHERE tenant_id = :tenant_id AND wip_transaction_id = :id ORDER BY line_number",
            id=transaction["id"],
        )
        result = serialize(transaction) or {}
        result["lines"] = [serialize(line) for line in lines]
        return result

    async def get_wip_balance(self, work_order_id: Any) -> dict[str, Any]:
        # BUG-040: unknown work orders are a 404, not a fabricated zero balance.
        work_order = await self._fetch("work_order", work_order_id)
        if work_order is None:
            raise NotFoundError(
                "work order not found", details={"work_order_id": str(work_order_id)}
            )
        row = await self._one(
            "SELECT * FROM manufacturing.work_order_wip_balance WHERE tenant_id = :tenant_id AND work_order_id = :id",
            id=_uuid(work_order_id),
        )
        return serialize(row) or {
            "work_order_id": str(work_order_id),
            "qty_issued": "0",
            "value_issued": "0",
            "qty_completed": "0",
            "value_completed": "0",
            "wip_value": "0",
            "status": "OPEN",
        }

    async def _bump_wip_balance(
        self,
        work_order_id: uuid.UUID,
        *,
        qty_issued: Decimal = ZERO,
        value_issued: Decimal = ZERO,
        qty_completed: Decimal = ZERO,
        value_completed: Decimal = ZERO,
    ) -> dict[str, Any]:
        current = await self._one(
            "SELECT * FROM manufacturing.work_order_wip_balance WHERE tenant_id = :tenant_id AND work_order_id = :id",
            id=work_order_id,
        )
        if current is None:
            current = await self._create(
                "work_order_wip_balance",
                {
                    "work_order_id": work_order_id,
                    "qty_issued": ZERO,
                    "value_issued": ZERO,
                    "qty_completed": ZERO,
                    "value_completed": ZERO,
                    "wip_value": ZERO,
                    "status": "OPEN",
                },
            )
        issued_qty = dec(current["qty_issued"]) + qty_issued
        issued_value = dec(current["value_issued"]) + value_issued
        completed_qty = dec(current["qty_completed"]) + qty_completed
        completed_value = dec(current["value_completed"]) + value_completed
        wip_value = issued_value - completed_value
        await self._exec(
            "UPDATE manufacturing.work_order_wip_balance SET qty_issued = :qi, value_issued = :vi, qty_completed = :qc, "
            "value_completed = :vc, wip_value = :wip, updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            qi=issued_qty,
            vi=issued_value,
            qc=completed_qty,
            vc=completed_value,
            wip=wip_value,
            wo=work_order_id,
        )
        return await self.get_wip_balance(work_order_id)

    async def complete_work_order(self, work_order_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._require_enabled(wip=True)
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        if header["status"] not in {"RELEASED", "IN_PROCESS"}:
            raise InvalidStateTransition("work order must be released/in-process to complete")
        details = await self.get_work_order(work_order_id)
        quantity = qty(payload.get("qty"))
        if quantity <= 0:
            raise ValidationFailed("completion qty must be > 0")
        remaining = dec(header["qty_ordered"]) - dec(header["qty_built"])
        if quantity > remaining + YIELD_EPSILON:
            raise WoOverBuild("completion exceeds ordered quantity", details={"remaining": str(remaining)})
        transaction_date = payload.get("transaction_date") or date.today()
        location_id = payload.get("location_id") or header.get("wip_location_id") or await self._default_location()
        status_id = payload.get("inventory_status_id") or await self._default_status()
        # BUG-011: an explicit payload value wins over tenant configuration; both go through the
        # typed boolean coercion so a legacy/string "false" is never truthy.
        if "backflush" in payload and payload.get("backflush") is not None:
            is_backflush = bool(coerce_setting_value(payload.get("backflush"), "boolean", False))
        else:
            is_backflush = bool(await self._setting("backflush.explicit_enabled", False))
        components_to_consume: list[dict[str, Any]] = []
        if is_backflush:
            for component in details["components"]:
                pending = dec(component["qty_required"]) - dec(component.get("qty_issued") or 0)
                if pending > 0:
                    components_to_consume.append({"component": component, "qty": pending})
        # F3: backflush completion must credit WIP for the component cost it consumes (and any
        # declared completion value above issued WIP is recognised as conversion/labor WIP debit) so
        # WIP value reconciles and never goes negative; the values are persisted on the WIP lines.
        completion_value = dec(payload.get("value_completed") or 0)
        component_cost_by_item: dict[str, Decimal] = {}
        if components_to_consume:
            from app.contracts.costing.reads import resolve_item_unit_costs

            costs = await resolve_item_unit_costs(
                self.session,
                self.tenant_id,
                sorted({str(entry["component"]["component_item_id"]) for entry in components_to_consume}),
                as_of=transaction_date,
            )
            component_cost_by_item = {str(key): dec(value.get("unit_cost")) for key, value in costs.items()}
        current_wip = await self._one(
            "SELECT value_issued FROM manufacturing.work_order_wip_balance "
            "WHERE tenant_id = :tenant_id AND work_order_id = :id",
            id=_uuid(header["id"]),
        ) or {"value_issued": ZERO}
        component_cost_total = ZERO
        doc = await self._create(
            "wip_transaction",
            {
                "document_number": await self._next_number("WIP"),
                "transaction_date": transaction_date,
                "status": "DRAFT",
                "wip_transaction_type": "COMPLETION",
                "work_order_id": header["id"],
                "is_backflush": is_backflush,
            },
        )
        movements: list[dict[str, Any]] = []
        line_number = 0
        for entry in components_to_consume:
            component = entry["component"]
            component_unit_cost = component_cost_by_item.get(str(component["component_item_id"]), ZERO)
            component_line_value = _qty(dec(entry["qty"]) * component_unit_cost)
            component_cost_total += component_line_value
            line_number += 1
            await self._create(
                "wip_transaction_line",
                {
                    "wip_transaction_id": doc["id"],
                    "line_number": line_number,
                    "item_id": component["component_item_id"],
                    "qty": entry["qty"],
                    "uom_id": component["uom_id"],
                    "unit_cost": component_unit_cost,
                    "value_base": component_line_value,
                    "is_assembly_output": False,
                    "work_order_component_id": _uuid(component["id"]),
                    "location_id": _uuid(location_id),
                    "inventory_status_id": _uuid(status_id),
                },
            )
            movements.append(
                {
                    "item_id": component["component_item_id"],
                    "location_id": str(location_id),
                    "inventory_status_id": str(status_id),
                    "qty": str(-entry["qty"]),
                    # BUG-010: backflushed component consumption is a WIP issue (T-18); the ledger
                    # vocabulary/constraint allows WIP_ISSUE (WIP_CONSUMPTION was never permitted).
                    "movement_type": "WIP_ISSUE",
                    "source_line_ref": str(line_number),
                }
            )
            await self._exec(
                "UPDATE manufacturing.work_order_component SET qty_issued = qty_required, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                id=_uuid(component["id"]),
            )
        line_number += 1
        output_item_id = await self._assembly_item_id(details["assembly_item_id"])
        await self._create(
            "wip_transaction_line",
            {
                "wip_transaction_id": doc["id"],
                "line_number": line_number,
                "item_id": output_item_id,
                "qty": quantity,
                "uom_id": details["uom_id"],
                "unit_cost": _qty(completion_value / quantity) if quantity > ZERO else ZERO,
                "value_base": completion_value,
                "is_assembly_output": True,
                "location_id": _uuid(location_id),
                "inventory_status_id": _uuid(status_id),
            },
        )
        movements.append(
            {
                "item_id": str(output_item_id),
                "location_id": str(location_id),
                "inventory_status_id": str(status_id),
                "qty": str(quantity),
                "movement_type": "WIP_COMPLETION",
                "source_line_ref": str(line_number),
            }
        )
        result = await self.posting.post_wip_completion(
            transaction_date=transaction_date,
            source_doc_type="WIP_TRANSACTION",
            source_doc_id=str(doc["id"]),
            idempotency_key=payload.get("idempotency_key") or f"wip-complete:{doc['id']}",
            movements=movements,
        )
        await self._update(
            "wip_transaction",
            doc["id"],
            {"status": "POSTED", "posted_transaction_id": _uuid(result["transaction_id"], field="transaction_id")},
        )
        new_built = dec(header["qty_built"]) + quantity
        await self._update(
            "work_order",
            header["id"],
            {"qty_built": new_built, "status": "BUILT" if new_built >= dec(header["qty_ordered"]) else "IN_PROCESS"},
        )
        await self._exec(
            "UPDATE manufacturing.work_order_line SET qty_built = :qty, status = CASE WHEN :qty >= qty_ordered THEN 'BUILT' ELSE 'IN_PROCESS' END, "
            "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            qty=new_built,
            wo=header["id"],
        )
        projected_issued_value = dec(current_wip["value_issued"]) + component_cost_total
        conversion_credit = max(completion_value - projected_issued_value, ZERO)
        value_issued_credit = component_cost_total + conversion_credit
        await self._bump_wip_balance(
            header["id"],
            qty_completed=quantity,
            value_completed=completion_value,
            qty_issued=sum((entry["qty"] for entry in components_to_consume), ZERO) if is_backflush else ZERO,
            value_issued=value_issued_credit,
        )
        backflush_quantities = {
            str(entry["component"]["id"]): dec(entry["qty"]) for entry in components_to_consume
        }
        consumed = await self._consume_work_order_commitments(
            header["id"],
            backflush_quantities,
            transaction_id=str(result.get("transaction_id") or ""),
        )
        wip_transaction = await self.get_wip_transaction(doc["id"])
        completed_status = "BUILT" if new_built >= dec(header["qty_ordered"]) else "IN_PROCESS"
        await self._emit_manufacturing_event(
            "wip.completed",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=doc["id"],
            payload={
                "wip_transaction_id": str(doc["id"]),
                "work_order_id": str(header["id"]),
                "qty": str(quantity),
                "value_completed": str(completion_value),
                "value_issued_credited": str(value_issued_credit),
                "component_cost": str(component_cost_total),
                "conversion_credit": str(conversion_credit),
                "variance": str(dec(payload.get("variance") or 0)),
                "is_backflush": is_backflush,
                "commitments": consumed,
            },
        )
        if is_backflush and components_to_consume:
            await self._emit_manufacturing_event(
                "wip.backflushed",
                aggregate_type="WIP_TRANSACTION",
                aggregate_id=doc["id"],
                payload={
                    "wip_transaction_id": str(doc["id"]),
                    "work_order_id": str(header["id"]),
                    "qty": str(sum((entry["qty"] for entry in components_to_consume), ZERO)),
                    "components": [
                        {
                            "item_id": entry["component"]["component_item_id"],
                            "component_item_id": entry["component"]["component_item_id"],
                            "qty": str(entry["qty"]),
                            "work_order_component_id": entry["component"]["id"],
                            "location_id": str(location_id),
                            "inventory_status_id": str(status_id),
                        }
                        for entry in components_to_consume
                    ],
                },
            )
            await self._emit_manufacturing_event(
                "component.consumed",
                aggregate_type="WIP_TRANSACTION",
                aggregate_id=doc["id"],
                payload={
                    "source_ref": str(doc["id"]),
                    "source_type": "WIP_BACKFLUSH",
                    "work_order_id": str(header["id"]),
                    "components": [
                        {
                            "item_id": entry["component"]["component_item_id"],
                            "component_item_id": entry["component"]["component_item_id"],
                            "qty": str(entry["qty"]),
                            "work_order_component_id": entry["component"]["id"],
                            "location_id": str(location_id),
                            "inventory_status_id": str(status_id),
                        }
                        for entry in components_to_consume
                    ],
                },
            )
        if completed_status == "BUILT":
            await self._emit_manufacturing_event(
                "work_order.built",
                aggregate_type="WORK_ORDER",
                aggregate_id=header["id"],
                payload={
                    "work_order_id": str(header["id"]),
                    "qty_built": str(new_built),
                    "build_ref": str(doc["id"]),
                    "source": "WIP_COMPLETION",
                },
            )
        return {**wip_transaction, "posting": result, "commitments_consumed": consumed}

    async def backflush_work_order(
        self, work_order_id: Any, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        await self._require_enabled(wip=True)
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        details = await self.get_work_order(work_order_id)
        components = [
            {
                "work_order_component_id": component["id"],
                "qty": str(dec(component["qty_required"]) - dec(component.get("qty_issued") or 0)),
            }
            for component in details["components"]
            if dec(component["qty_required"]) > dec(component.get("qty_issued") or 0)
        ]
        if not components:
            return {"work_order_id": str(work_order_id), "backflushed": 0}
        result = await self.issue_components(
            work_order_id, {**(payload or {}), "lines": components, "is_backflush": True}
        )
        await self._emit_manufacturing_event(
            "wip.backflushed",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=result["id"],
            payload={
                "wip_transaction_id": result["id"],
                "work_order_id": str(work_order_id),
                "qty": str(sum((qty(entry["qty"]) for entry in components), ZERO)),
                "components": [
                    {
                        "item_id": line["item_id"],
                        "component_item_id": line["item_id"],
                        "qty": str(dec(line["qty"])),
                        "work_order_component_id": line.get("work_order_component_id"),
                        "location_id": line["location_id"],
                        "inventory_status_id": line["inventory_status_id"],
                    }
                    for line in result.get("lines", [])
                ],
            },
        )
        return {
            "work_order_id": str(work_order_id),
            "backflushed": len(components),
            "wip_transaction_id": result["id"],
            "commitments_consumed": result.get("commitments_consumed", []),
        }

    async def close_work_order(self, work_order_id: Any, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        header = await self._fetch("work_order", work_order_id)
        if header is None:
            raise NotFoundError("work order not found")
        if header["status"] not in {"BUILT", "RELEASED", "IN_PROCESS"}:
            raise InvalidStateTransition("only built/released work orders can be closed")
        require_transition("work_order", header["status"], "CLOSED")
        wip = await self.get_wip_balance(work_order_id)
        if header["wo_type"] == "WIP":
            await self._require_enabled(wip=True)
            residual = dec(wip.get("wip_value") or 0)
            if residual != 0:
                # Value-only T-19: qty 0 + signed residual value (no quantity placeholder). The same
                # generic posting path (/wip-transactions/{id}/post) is used so both entry points agree.
                doc = await self._create(
                    "wip_transaction",
                    {
                        "document_number": payload.get("document_number") or await self._next_number("WIP"),
                        "transaction_date": payload.get("transaction_date") or date.today(),
                        "status": "DRAFT",
                        "wip_transaction_type": "CLOSE",
                        "work_order_id": header["id"],
                        "memo": payload.get("memo"),
                    },
                )
                posted = await self.post_wip_transaction(
                    doc["id"],
                    {
                        "transaction_date": payload.get("transaction_date") or date.today(),
                        "location_id": payload.get("location_id")
                        or header.get("wip_location_id")
                        or await self._default_location(),
                        "inventory_status_id": payload.get("inventory_status_id") or await self._default_status(),
                        "idempotency_key": payload.get("idempotency_key") or f"wip-close:{doc['id']}",
                    },
                )
                result = await self.get_work_order(work_order_id)
                result["wip_close"] = {
                    "wip_transaction_id": posted["id"],
                    "status": posted["status"],
                    "residual_value": str(residual),
                    "posted_transaction_id": posted.get("posted_transaction_id"),
                }
                return result
            # Zero residual: there is no value to reconcile and T-19 is value-only (non-zero value is
            # required by the ledger), so the work order closes status-only (no T-19 row) and any
            # outstanding component commitments are still released.
        await self._update("work_order", work_order_id, {"status": "CLOSED"})
        released = await self._release_work_order_commitments(header["id"])
        if header["wo_type"] == "WIP":
            await self._exec(
                "UPDATE manufacturing.work_order_wip_balance SET status = 'CLOSED', wip_value = 0, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
                wo=header["id"],
            )
        await self._exec(
            "UPDATE manufacturing.work_order_line SET status = 'CLOSED', updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            wo=header["id"],
        )
        result = await self.get_work_order(work_order_id)
        await self._emit_manufacturing_event(
            "work_order.closed",
            aggregate_type="WORK_ORDER",
            aggregate_id=header["id"],
            payload={
                "work_order_id": str(header["id"]),
                "qty_built": str(dec(header["qty_built"])),
                "qty_scrapped": str(dec(header.get("qty_scrapped") or 0)),
                "variance_refs": [],
                "wip_transaction_id": None,
                "released_commitments": released,
            },
        )
        result["released_commitments"] = released
        return result

    async def reverse_wip_transaction(
        self, wip_transaction_id: Any, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        payload = dict(payload or {})
        transaction = await self._fetch("wip_transaction", wip_transaction_id)
        if transaction is None:
            raise NotFoundError("WIP transaction not found")
        require_transition("wip_transaction", transaction["status"], "REVERSED")
        if not transaction.get("posted_transaction_id"):
            raise InvalidStateTransition("WIP transaction was not posted")
        await self.posting.reverse(
            str(transaction["posted_transaction_id"]),
            reason=payload.get("reason") or "wip reversal",
            idempotency_key=payload.get("idempotency_key") or f"wip-reverse:{transaction['id']}",
        )
        # BUG-012: reversing a WIP transaction must also roll back the document/derived state it
        # applied (component qty_issued, WO qty_built, WIP balance) so the operation can be re-run.
        lines = await self._all(
            "SELECT * FROM manufacturing.wip_transaction_line WHERE tenant_id = :tenant_id "
            "AND wip_transaction_id = :id ORDER BY line_number",
            id=transaction["id"],
        )
        txn_type = str(transaction["wip_transaction_type"]).upper()
        if txn_type == "ISSUE":
            await self._rollback_wip_issue(transaction, lines)
        elif txn_type == "COMPLETION":
            await self._rollback_wip_completion(transaction, lines)
        elif txn_type == "CLOSE":
            await self._rollback_wip_close(transaction)
        await self._update("wip_transaction", wip_transaction_id, {"status": "REVERSED"})
        return await self.get_wip_transaction(wip_transaction_id)

    async def _wip_event_payload(self, transaction_id: Any, event_type: str) -> dict[str, Any]:
        row = await self._one(
            "SELECT payload FROM platform.outbox_event WHERE tenant_id = :tenant_id "
            "AND aggregate_type = 'WIP_TRANSACTION' AND aggregate_id = :id AND event_type = :event "
            "ORDER BY occurred_at DESC LIMIT 1",
            id=_uuid(transaction_id), event=event_type,
        )
        if row is None:
            return {}
        raw = row.get("payload")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return {}
        if not isinstance(raw, Mapping):
            return {}
        # F3: platform.outbox_event.payload is the event envelope; domain fields live under ``data``.
        data = raw.get("data")
        if isinstance(data, Mapping):
            return dict(data)
        return dict(raw)

    async def _rollback_wip_issue(
        self, transaction: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]
    ) -> None:
        event = await self._wip_event_payload(transaction["id"], "wip.issued")
        total_qty = sum((dec(line["qty"]) for line in lines), ZERO)
        line_value = sum((dec(line.get("value_base") or 0) for line in lines), ZERO)
        value = dec(event.get("value_issued")) if event.get("value_issued") is not None else line_value
        details = await self.get_work_order(transaction["work_order_id"])
        components = [dict(component) for component in details["components"]]
        qty_by_component: dict[str, Decimal] = {}
        for line in lines:
            component_id = line.get("work_order_component_id")
            if component_id is None:
                matched = self._match_work_order_component(
                    components, item_id=line["item_id"], component_id=None
                )
                component_id = matched["id"] if matched is not None else None
            if component_id is not None:
                key = str(component_id)
                qty_by_component[key] = qty_by_component.get(key, ZERO) + dec(line["qty"])
        for component_id, qty_to_rollback in qty_by_component.items():
            await self._exec(
                "UPDATE manufacturing.work_order_component "
                "SET qty_issued = GREATEST(qty_issued - :qty, 0), updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                qty=qty_to_rollback, id=_uuid(component_id),
            )
        wip = await self._one(
            "SELECT * FROM manufacturing.work_order_wip_balance WHERE tenant_id = :tenant_id AND work_order_id = :id",
            id=_uuid(transaction["work_order_id"]),
        ) or {"qty_issued": ZERO, "value_issued": ZERO, "qty_completed": ZERO, "value_completed": ZERO}
        new_qty_issued = max(dec(wip["qty_issued"]) - total_qty, ZERO)
        new_value_issued = max(dec(wip["value_issued"]) - max(value, ZERO), ZERO)
        new_wip_value = max(new_value_issued - dec(wip["value_completed"]), ZERO)
        await self._exec(
            "UPDATE manufacturing.work_order_wip_balance "
            "SET qty_issued = :qi, value_issued = :vi, wip_value = :wip, "
            "    updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            qi=new_qty_issued, vi=new_value_issued, wip=new_wip_value,
            wo=_uuid(transaction["work_order_id"]),
        )

    async def _rollback_wip_completion(
        self, transaction: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]
    ) -> None:
        event = await self._wip_event_payload(transaction["id"], "wip.completed")
        output_lines = [line for line in lines if line.get("is_assembly_output")]
        output_qty = sum((dec(line["qty"]) for line in output_lines), ZERO)
        line_value = sum((dec(line.get("value_base") or 0) for line in output_lines), ZERO)
        output_value = (
            dec(event.get("value_completed")) if event.get("value_completed") is not None else line_value
        )
        detail_lines = [line for line in lines if not line.get("is_assembly_output")]
        backflush_qty = sum((dec(line["qty"]) for line in detail_lines), ZERO)
        detail_line_value = sum((dec(line.get("value_base") or 0) for line in detail_lines), ZERO)
        issued_value_rollback = (
            dec(event.get("value_issued_credited"))
            if event.get("value_issued_credited") is not None
            else detail_line_value
        )
        details = await self.get_work_order(transaction["work_order_id"])
        components = [dict(component) for component in details["components"]]
        qty_by_component: dict[str, Decimal] = {}
        for line in detail_lines:
            component_id = line.get("work_order_component_id")
            if component_id is None:
                matched = self._match_work_order_component(
                    components, item_id=line["item_id"], component_id=None
                )
                component_id = matched["id"] if matched is not None else None
            if component_id is not None:
                key = str(component_id)
                qty_by_component[key] = qty_by_component.get(key, ZERO) + dec(line["qty"])
        for component_id, qty_to_rollback in qty_by_component.items():
            await self._exec(
                "UPDATE manufacturing.work_order_component "
                "SET qty_issued = GREATEST(qty_issued - :qty, 0), updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                qty=qty_to_rollback, id=_uuid(component_id),
            )
        wip = await self._one(
            "SELECT * FROM manufacturing.work_order_wip_balance WHERE tenant_id = :tenant_id AND work_order_id = :id",
            id=_uuid(transaction["work_order_id"]),
        ) or {"qty_issued": ZERO, "value_issued": ZERO, "qty_completed": ZERO, "value_completed": ZERO}
        new_qty_issued = max(dec(wip["qty_issued"]) - backflush_qty, ZERO)
        new_value_issued = max(dec(wip["value_issued"]) - max(issued_value_rollback, ZERO), ZERO)
        new_qty_completed = max(dec(wip["qty_completed"]) - output_qty, ZERO)
        new_value_completed = max(dec(wip["value_completed"]) - max(output_value, ZERO), ZERO)
        new_wip_value = max(new_value_issued - new_value_completed, ZERO)
        await self._exec(
            "UPDATE manufacturing.work_order_wip_balance "
            "SET qty_issued = :qi, value_issued = :vi, qty_completed = :qc, value_completed = :vc, "
            "    wip_value = :wip, updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            qi=new_qty_issued, vi=new_value_issued, qc=new_qty_completed, vc=new_value_completed,
            wip=new_wip_value, wo=_uuid(transaction["work_order_id"]),
        )
        header = await self._fetch("work_order", transaction["work_order_id"])
        if header is not None and output_qty > ZERO:
            new_built = max(dec(header["qty_built"]) - output_qty, ZERO)
            if new_built > ZERO and new_built >= dec(header["qty_ordered"]):
                status = "BUILT"
            elif new_built > ZERO or new_qty_issued > ZERO:
                status = "IN_PROCESS"
            else:
                status = "RELEASED"
            await self._update(
                "work_order", header["id"], {"qty_built": new_built, "status": status}
            )
            await self._exec(
                "UPDATE manufacturing.work_order_line SET qty_built = :qty, "
                "status = CASE WHEN :qty >= qty_ordered THEN 'BUILT' WHEN :qty > 0 OR :qi > 0 THEN 'IN_PROCESS' ELSE 'PLANNED' END, "
                "updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
                qty=new_built, qi=new_qty_issued, wo=header["id"],
            )

    async def _rollback_wip_close(self, transaction: Mapping[str, Any]) -> None:
        event = await self._wip_event_payload(transaction["id"], "wip.closed")
        wip = await self._one(
            "SELECT * FROM manufacturing.work_order_wip_balance WHERE tenant_id = :tenant_id AND work_order_id = :id",
            id=_uuid(transaction["work_order_id"]),
        ) or {"qty_issued": ZERO, "value_issued": ZERO, "qty_completed": ZERO, "value_completed": ZERO}
        residual = (
            dec(event.get("residual_value"))
            if event.get("residual_value") is not None
            else max(dec(wip["value_issued"]) - dec(wip["value_completed"]), ZERO)
        )
        issued_qty = dec(wip["qty_issued"])
        header = await self._fetch("work_order", transaction["work_order_id"])
        if header is not None and str(header["status"]).upper() == "CLOSED":
            built = dec(header["qty_built"])
            if built > ZERO and built >= dec(header["qty_ordered"]):
                status = "BUILT"
            elif built > ZERO or issued_qty > ZERO:
                status = "IN_PROCESS"
            else:
                status = "RELEASED"
            await self._update("work_order", header["id"], {"status": status})
            await self._exec(
                "UPDATE manufacturing.work_order_line SET "
                "status = CASE WHEN qty_built >= qty_ordered THEN 'BUILT' WHEN qty_built > 0 OR :qi > 0 THEN 'IN_PROCESS' ELSE 'PLANNED' END, "
                "updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
                qi=issued_qty, wo=header["id"],
            )
        await self._exec(
            "UPDATE manufacturing.work_order_wip_balance SET status = 'OPEN', wip_value = :residual, "
            "updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            residual=max(residual, ZERO), wo=_uuid(transaction["work_order_id"]),
        )

    async def add_operation_completion(self, operation_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        operation = await self._fetch("work_order_operation", operation_id)
        if operation is None:
            raise NotFoundError("work order operation not found")
        completed = qty(payload.get("qty_completed"))
        scrapped = qty(payload.get("qty_scrapped") or 0)
        if completed < 0 or scrapped < 0:
            raise ValidationFailed("completion quantities cannot be negative")
        if await self._setting("completion.validate_sequence", True) and not payload.get("override_sequence"):
            prior = await self._one(
                "SELECT id FROM manufacturing.work_order_operation WHERE tenant_id = :tenant_id AND work_order_id = :wo "
                "AND sequence < :sequence AND status <> 'COMPLETED' LIMIT 1",
                wo=operation["work_order_id"],
                sequence=operation["sequence"],
            )
            if prior is not None:
                raise InvalidStateTransition("previous operation must be completed first")
        existing = await self._one(
            "SELECT COALESCE(MAX(completion_number), 0) AS last FROM manufacturing.operation_completion "
            "WHERE tenant_id = :tenant_id AND work_order_operation_id = :id",
            id=operation["id"],
        )
        completion = await self._create(
            "operation_completion",
            {
                "work_order_operation_id": operation["id"],
                "completion_number": int((existing or {}).get("last", 0)) + 1,
                "qty_completed": completed,
                "qty_scrapped": scrapped,
                "labor_hours": dec(payload.get("labor_hours") or 0),
                "machine_hours": dec(payload.get("machine_hours") or 0),
                "completed_by": self.actor_id,
                "completed_at": utc_now(),
                "notes": payload.get("notes"),
            },
        )
        total_completed = dec(operation["qty_completed"]) + completed
        status = "COMPLETED" if completed > 0 and not payload.get("keep_in_progress") else "IN_PROGRESS"
        await self._update(
            "work_order_operation",
            operation["id"],
            {
                "status": status,
                "qty_completed": total_completed,
                "qty_scrapped": dec(operation["qty_scrapped"]) + scrapped,
                "actual_start": operation.get("actual_start") or utc_now(),
                "actual_end": utc_now() if status == "COMPLETED" else None,
                "setup_minutes_actual": dec(operation["setup_minutes_actual"])
                + dec(payload.get("setup_minutes_actual") or 0),
                "run_minutes_actual": dec(operation["run_minutes_actual"])
                + dec(payload.get("run_minutes_actual") or 0),
            },
        )
        return serialize(completion) or {}

    # ==================================================================== build / unbuild ====
    async def create_build(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._require_enabled()
        assembly = await self._assembly(payload.get("assembly_item_id"))
        quantity = qty(payload.get("qty_built"))
        if quantity <= 0:
            raise ValidationFailed("qty_built must be > 0")
        location_id = payload.get("location_id") or await self._default_location()
        location_row = await self._one(
            "SELECT 1 AS ok FROM traceability.location WHERE tenant_id = :tenant_id AND id = :id AND NOT is_inactive",
            id=_uuid(location_id),
        )
        if location_row is None:
            raise NotFoundError("location not found or inactive", details={"location_id": str(location_id)})
        uom_id = payload.get("uom_id") or await self._uom(assembly)
        transaction_date = payload.get("transaction_date") or date.today()
        revision = await self._resolve_revision(
            assembly["id"], as_of=transaction_date, revision_id=payload.get("bom_revision_id")
        )
        build = await self._create(
            "assembly_build",
            {
                "document_number": payload.get("document_number") or await self._next_number("AB"),
                "transaction_date": transaction_date,
                "status": "DRAFT",
                "assembly_item_id": assembly["id"],
                "work_order_id": payload.get("work_order_id"),
                "qty_built": quantity,
                "uom_id": uom_id,
                "location_id": _uuid(location_id),
                "bom_revision_id": revision["id"] if revision else None,
                "build_cost": dec(payload.get("build_cost") or assembly.get("build_cost") or 0),
                "lot_id": payload.get("lot_id") if payload.get("lot_id") else None,
                "serial_ids": payload.get("serial_ids"),
                "is_from_original_build": bool(payload.get("is_from_original_build", False)),
            },
        )
        components = await self.resolve_bom(
            assembly["id"],
            as_of=transaction_date,
            bom_revision_id=revision["id"] if revision else None,
            qty_ordered=quantity,
        )
        for line_number, component in enumerate(components, start=1):
            await self._create(
                "assembly_build_component",
                {
                    "assembly_build_id": build["id"],
                    "line_number": line_number,
                    "component_item_id": _uuid(component["component_item_id"]),
                    "qty_consumed": dec(component["qty_required"]),
                    "uom_id": _uuid(component["uom_id"]),
                    "unit_cost": ZERO,
                    "location_id": _uuid(location_id),
                    "inventory_status_id": await self._default_status(),
                    "source_bom_component_id": _uuid(component["source_bom_component_id"])
                    if component.get("source_bom_component_id")
                    else None,
                },
            )
        await self._compat_gate(
            assembly["id"],
            context="BUILD",
            components=[
                {"item_id": component["component_item_id"], "qty": component["qty_required"]}
                for component in components
            ],
            override=bool(payload.get("compat_override")),
            context_refs=payload.get("compat_context_refs") or {},
            persist=bool(payload.get("compat_validate")),
        )
        return await self.get_build(build["id"])

    async def get_build(self, build_id: Any) -> dict[str, Any]:
        build = await self._fetch("assembly_build", build_id)
        if build is None:
            raise NotFoundError("assembly build not found")
        components = await self._all(
            "SELECT * FROM manufacturing.assembly_build_component WHERE tenant_id = :tenant_id AND assembly_build_id = :id ORDER BY line_number",
            id=build["id"],
        )
        result = serialize(build) or {}
        result["components"] = [serialize(component) for component in components]
        return result

    async def list_builds(self, *, assembly_item_id: Any | None = None, limit: int = 100) -> list[dict[str, Any]]:
        query = "SELECT * FROM manufacturing.assembly_build WHERE tenant_id = :tenant_id"
        params: dict[str, Any] = {"limit": max(1, min(limit, 500))}
        if assembly_item_id:
            query += " AND assembly_item_id = :assembly_item_id"
            params["assembly_item_id"] = _uuid(assembly_item_id)
        query += " ORDER BY created_at DESC LIMIT :limit"
        return [serialize(row) for row in await self._all(query, **params)]

    async def post_build(self, build_id: Any, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        build = await self.get_build(build_id)
        require_transition("assembly_build", build["status"], "POSTED")
        movements: list[dict[str, Any]] = []
        for line_number, component in enumerate(build["components"], start=1):
            movements.append(
                {
                    "item_id": component["component_item_id"],
                    "location_id": component["location_id"],
                    "inventory_status_id": component["inventory_status_id"],
                    "qty": str(-dec(component["qty_consumed"])),
                    # P4-3b: use the ledger MOVEMENT_TYPES vocabulary (ASSEMBLY_BUILD); the
                    # previous ``ASSEMBLY_CONSUMPTION`` label violated the line CHECK constraint
                    # and made real-ledger build posting fail (tests used a recording port).
                    "movement_type": "ASSEMBLY_BUILD",
                    "source_line_ref": str(line_number),
                }
            )
        output_index = len(movements) + 1
        build_item_id = await self._assembly_item_id(build["assembly_item_id"])
        mode = await tracking_mode(self.session, self.tenant_id, build_item_id)
        output: dict[str, Any] = {}
        if mode != "NONE":
            serials = build.get("serial_ids") or []
            lot = build.get("lot_id")
            if bool(lot) != (mode in ("LOT", "BOTH")) or bool(serials) != (mode in ("SERIAL", "BOTH")):
                raise ValidationFailed("Provide the assembly's required lot and serial dimensions")
            if serials and (len(set(serials)) != len(serials) or len(serials) != dec(build["qty_built"])):
                raise ValidationFailed("Provide one distinct serial per built unit")
            output["lot_id"] = lot
            if serials:
                output["details"] = [{"qty": "1", "serial_id": serial, "lot_id": lot} for serial in serials]
        movements.append(
            {
                **output,
                "item_id": str(build_item_id),
                "location_id": build["location_id"],
                "inventory_status_id": str(await self._default_status()),
                "qty": str(dec(build["qty_built"])),
                "movement_type": "ASSEMBLY_BUILD",
                "source_line_ref": str(output_index),
            }
        )
        result = await self.posting.post_assembly_build(
            transaction_date=build["transaction_date"],
            source_doc_type="ASSEMBLY_BUILD",
            source_doc_id=str(build["id"]),
            idempotency_key=payload.get("idempotency_key") or f"build-post:{build['id']}",
            movements=movements,
        )
        await self._update(
            "assembly_build",
            build_id,
            {"status": "POSTED", "posted_transaction_id": _uuid(result["transaction_id"], field="transaction_id")},
        )
        linked_built = False
        if build.get("work_order_id"):
            wo = await self._fetch("work_order", build["work_order_id"])
            if wo is not None:
                new_built = dec(wo["qty_built"]) + dec(build["qty_built"])
                new_status = "BUILT" if new_built >= dec(wo["qty_ordered"]) else "IN_PROCESS"
                await self._update(
                    "work_order",
                    wo["id"],
                    {
                        "qty_built": new_built,
                        "status": new_status,
                    },
                )
                linked_built = new_status == "BUILT"
                if linked_built:
                    await self._emit_manufacturing_event(
                        "work_order.built",
                        aggregate_type="WORK_ORDER",
                        aggregate_id=wo["id"],
                        payload={
                            "work_order_id": str(wo["id"]),
                            "qty_built": str(new_built),
                            "build_ref": str(build["id"]),
                            "source": "ASSEMBLY_BUILD",
                        },
                    )
        await self._emit_manufacturing_event(
            "assembly.built",
            aggregate_type="ASSEMBLY_BUILD",
            aggregate_id=build["id"],
            payload={
                "build_ref": str(build["id"]),
                "work_order_id": str(build["work_order_id"]) if build.get("work_order_id") else None,
                "assembly_item_id": str(build["assembly_item_id"]),
                "qty": str(dec(build["qty_built"])),
                "location_id": str(build["location_id"]),
                "cost_txn_ref": str(result["transaction_id"]),
                "ledger_transaction_id": str(result["transaction_id"]),
                "work_order_built": linked_built,
            },
        )
        await self._emit_manufacturing_event(
            "component.consumed",
            aggregate_type="ASSEMBLY_BUILD",
            aggregate_id=build["id"],
            payload={
                "source_ref": str(build["id"]),
                "source_type": "ASSEMBLY_BUILD",
                "components": [
                    {
                        "item_id": component["component_item_id"],
                        "component_item_id": component["component_item_id"],
                        "qty": str(dec(component["qty_consumed"])),
                        "location_id": component["location_id"],
                        "inventory_status_id": component["inventory_status_id"],
                        "lot_id": component.get("lot_id"),
                        "serial_ids": component.get("serial_ids"),
                    }
                    for component in build["components"]
                ],
            },
        )
        return {**build, "status": "POSTED", "posting": result}

    async def reverse_build(self, build_id: Any, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        build = await self._fetch("assembly_build", build_id)
        if build is None:
            raise NotFoundError("assembly build not found")
        require_transition("assembly_build", build["status"], "REVERSED")
        transaction_id = build.get("posted_transaction_id")
        if transaction_id is None:
            posted = await self._one(
                "SELECT posted_transaction_id AS transaction_id FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant_id AND source_doc_type = 'ASSEMBLY_BUILD' AND source_doc_id = :id LIMIT 1",
                id=build["id"],
            )
            transaction_id = (posted or {}).get("transaction_id")
        if transaction_id is None:
            raise InvalidStateTransition("assembly build was not posted")
        await self.posting.reverse(
            str(transaction_id),
            reason=payload.get("reason") or "build reversal",
            idempotency_key=f"build-reverse:{build_id}",
        )
        await self._update("assembly_build", build_id, {"status": "REVERSED"})
        return serialize(await self._fetch("assembly_build", build_id)) or {}

    async def create_unbuild(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._require_enabled()
        assembly = await self._assembly(payload.get("assembly_item_id"))
        quantity = qty(payload.get("qty_unbuilt"))
        if quantity <= 0:
            raise ValidationFailed("qty_unbuilt must be > 0")
        location_id = payload.get("location_id") or await self._default_location()
        uom_id = payload.get("uom_id") or await self._uom(assembly)
        transaction_date = payload.get("transaction_date") or date.today()
        revision = await self._resolve_revision(
            assembly["id"], as_of=transaction_date, revision_id=payload.get("bom_revision_id")
        )
        unbuild = await self._create(
            "assembly_unbuild",
            {
                "document_number": payload.get("document_number") or await self._next_number("AU"),
                "transaction_date": transaction_date,
                "status": "DRAFT",
                "assembly_item_id": assembly["id"],
                "original_assembly_build_id": payload.get("original_assembly_build_id"),
                "qty_unbuilt": quantity,
                "uom_id": uom_id,
                "location_id": _uuid(location_id),
                "reason_code_id": payload.get("reason_code_id"),
                "unbuild_variance_account_ref": payload.get("unbuild_variance_account_ref")
                or assembly.get("unbuild_variance_account_ref"),
                "bom_revision_id": revision["id"] if revision else None,
            },
        )
        components = await self.resolve_bom(
            assembly["id"],
            as_of=transaction_date,
            bom_revision_id=revision["id"] if revision else None,
            qty_ordered=quantity,
        )
        original_components: list[dict[str, Any]] = []
        if payload.get("original_assembly_build_id"):
            original_components = await self._all(
                "SELECT * FROM manufacturing.assembly_build_component WHERE tenant_id = :tenant_id AND assembly_build_id = :id ORDER BY line_number",
                id=_uuid(payload["original_assembly_build_id"]),
            )
        policy_default = str(await self._setting("unbuild.value_policy", "ORIGINAL_COST") or "ORIGINAL_COST")
        lines = payload.get("lines") or []
        line_payload_map: dict[str, Mapping[str, Any]] = {}
        for line in lines:
            key = str(line.get("component_item_id") or line.get("component_id") or "")
            if key:
                line_payload_map[key] = line
        for line_number, component in enumerate(components, start=1):
            key = str(component["component_item_id"])
            requested = line_payload_map.get(key, {})
            disposition = str(
                requested.get("disposition")
                or await self._setting("unbuild.default_disposition", "RETURN_TO_STOCK")
                or "RETURN_TO_STOCK"
            ).upper()
            is_used = bool(requested.get("is_used", False))
            condition_id = requested.get("condition_code_id")
            return_status = requested.get("return_status_id")
            if is_used and not return_status:
                used_status = await self._one(
                    "SELECT id FROM traceability.inventory_status WHERE tenant_id = :tenant_id AND code = :code LIMIT 1",
                    code=str(await self._setting("unbuild.default_used_status_code", "USED") or "USED"),
                )
                return_status = used_status["id"] if used_status else None
            value_policy = str(requested.get("value_policy") or policy_default).upper()
            unit_value = requested.get("unit_value")
            if value_policy == "MANUAL" and unit_value is None:
                raise UnbuildDispositionInvalid(
                    "MANUAL unbuild valuation requires unit_value", details={"component_item_id": key}
                )
            if disposition == "SCRAP" and (
                return_status or requested.get("target_location_id") or requested.get("target_bin_id")
            ):
                raise UnbuildDispositionInvalid(
                    "SCRAP lines cannot return stock to a status/location", details={"component_item_id": key}
                )
            original_cost = dec(requested.get("unit_cost") or 0)
            if original_cost == 0 and original_components:
                match = next((row for row in original_components if str(row["component_item_id"]) == key), None)
                original_cost = dec(match["unit_cost"]) if match else ZERO
            if value_policy == "ORIGINAL_COST":
                unit_cost_used = original_cost
            elif value_policy == "MANUAL":
                unit_cost_used = dec(unit_value)
            else:  # NRV: use configured source, falling back to original cost
                unit_cost_used = original_cost
            variance_value = (unit_cost_used - original_cost) * dec(component["qty_required"])
            serial_ids = requested.get("serial_ids") or component.get("serial_ids") or []
            if serial_ids and len(serial_ids) != int(dec(component["qty_required"])):
                raise UnbuildDispositionInvalid(
                    "serial identity count must equal returned quantity", details={"component_item_id": key}
                )
            await self._create(
                "assembly_unbuild_component",
                {
                    "assembly_unbuild_id": unbuild["id"],
                    "line_number": line_number,
                    "component_item_id": _uuid(key),
                    "qty_restored": dec(component["qty_required"]),
                    "uom_id": _uuid(component["uom_id"]),
                    "unit_cost": original_cost,
                    "lot_id": requested.get("lot_id"),
                    "serial_ids": serial_ids,
                    "variance_value": variance_value,
                    "location_id": _uuid(location_id),
                    "disposition": disposition,
                    "is_used": is_used,
                    "condition_code_id": _uuid(condition_id) if condition_id else None,
                    "return_status_id": _uuid(return_status) if return_status else None,
                    "target_location_id": _uuid(requested["target_location_id"])
                    if requested.get("target_location_id")
                    else None,
                    "target_bin_id": _uuid(requested["target_bin_id"]) if requested.get("target_bin_id") else None,
                    "allow_resale": bool(requested.get("allow_resale", False)),
                    "value_policy": value_policy,
                    "unit_value": dec(unit_value) if unit_value is not None else None,
                    "reason_code_id": requested.get("reason_code_id") or payload.get("reason_code_id"),
                },
            )
        return await self.get_unbuild(unbuild["id"])

    async def get_unbuild(self, unbuild_id: Any) -> dict[str, Any]:
        unbuild = await self._fetch("assembly_unbuild", unbuild_id)
        if unbuild is None:
            raise NotFoundError("assembly unbuild not found")
        lines = await self._all(
            "SELECT * FROM manufacturing.assembly_unbuild_component WHERE tenant_id = :tenant_id AND assembly_unbuild_id = :id ORDER BY line_number",
            id=unbuild["id"],
        )
        result = serialize(unbuild) or {}
        result["lines"] = [serialize(line) for line in lines]
        return result

    async def list_unbuilds(self, limit: int = 100) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("assembly_unbuild", limit=limit)]

    async def post_unbuild(self, unbuild_id: Any, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        unbuild = await self.get_unbuild(unbuild_id)
        require_transition("assembly_unbuild", unbuild["status"], "POSTED")
        movements: list[dict[str, Any]] = []
        scrap_value = ZERO
        for line_number, line in enumerate(unbuild["lines"], start=1):
            disposition = str(line["disposition"])
            if disposition == "SCRAP":
                scrap_value += dec(line["unit_cost"]) * dec(line["qty_restored"]) + dec(line["variance_value"])
                continue
            status_id = line.get("return_status_id") or str(await self._default_status())
            target_location = line.get("target_location_id") or line["location_id"]
            movements.append(
                {
                    "item_id": line["component_item_id"],
                    "location_id": target_location,
                    "inventory_status_id": status_id,
                    "qty": str(dec(line["qty_restored"])),
                    # P4-3b: allowed ledger MOVEMENT_TYPES label (was ASSEMBLY_UNBUILD_RETURN).
                    "movement_type": "ASSEMBLY_UNBUILD",
                    "source_line_ref": str(line_number),
                    "unit_cost": line["unit_cost"],
                    "details": [
                        {
                            "lot_id": line.get("lot_id"),
                            "serial_id": serial_id,
                            "inventory_status_id": status_id,
                            "ownership": "OWNED",
                            "qty": "1",
                        }
                        for serial_id in (line.get("serial_ids") or [])
                    ],
                }
            )
        unbuild_item_id = await self._assembly_item_id(unbuild["assembly_item_id"])
        movements.append(
            {
                "item_id": str(unbuild_item_id),
                "location_id": unbuild["location_id"],
                "inventory_status_id": str(await self._default_status()),
                "qty": str(-dec(unbuild["qty_unbuilt"])),
                "movement_type": "ASSEMBLY_UNBUILD",
                "source_line_ref": "output",
            }
        )
        result = await self.posting.post_assembly_unbuild(
            transaction_date=unbuild["transaction_date"],
            source_doc_type="ASSEMBLY_UNBUILD",
            source_doc_id=str(unbuild["id"]),
            idempotency_key=payload.get("idempotency_key") or f"unbuild-post:{unbuild['id']}",
            movements=movements,
        )
        await self._update(
            "assembly_unbuild",
            unbuild_id,
            {"status": "POSTED", "posted_transaction_id": _uuid(result["transaction_id"], field="transaction_id")},
        )
        await self._emit_manufacturing_event(
            "assembly.unbuilt",
            aggregate_type="ASSEMBLY_UNBUILD",
            aggregate_id=unbuild["id"],
            payload={
                "unbuild_ref": str(unbuild["id"]),
                "assembly_item_id": str(unbuild["assembly_item_id"]),
                "qty": str(dec(unbuild["qty_unbuilt"])),
                "location_id": str(unbuild["location_id"]),
                "variance_value": str(scrap_value),
                "ledger_transaction_id": str(result["transaction_id"]),
                "components": [
                    {
                        "component_item_id": line["component_item_id"],
                        "qty_restored": str(dec(line["qty_restored"])),
                        "disposition": line["disposition"],
                        "unit_cost": str(dec(line["unit_cost"])),
                        "variance_value": str(dec(line.get("variance_value") or 0)),
                        "location_id": line.get("target_location_id") or line["location_id"],
                        "inventory_status_id": line.get("return_status_id"),
                        "lot_id": line.get("lot_id"),
                        "serial_ids": line.get("serial_ids"),
                    }
                    for line in unbuild["lines"]
                ],
            },
        )
        disposition_audit = [
            line
            for line in unbuild["lines"]
            if str(line.get("disposition") or "RETURN_TO_STOCK").upper() != "RETURN_TO_STOCK"
            or line.get("is_used")
            or str(line.get("value_policy") or "ORIGINAL_COST").upper() != "ORIGINAL_COST"
        ]
        if disposition_audit:
            await self._emit_manufacturing_event(
                "assembly.unbuild.disposition.recorded",
                aggregate_type="ASSEMBLY_UNBUILD",
                aggregate_id=unbuild["id"],
                payload={
                    "unbuild_id": str(unbuild["id"]),
                    "lines": [
                        {
                            "component_item_id": line["component_item_id"],
                            "disposition": line["disposition"],
                            "is_used": bool(line.get("is_used")),
                            "value_policy": line.get("value_policy"),
                            "qty_restored": str(dec(line["qty_restored"])),
                            "unit_cost": str(dec(line["unit_cost"])),
                            "variance_value": str(dec(line.get("variance_value") or 0)),
                        }
                        for line in disposition_audit
                    ],
                    "scrap_value": str(scrap_value),
                    "serial_lot_refs": [
                        {"lot_id": line.get("lot_id"), "serial_ids": line.get("serial_ids")}
                        for line in disposition_audit
                    ],
                },
            )
        return {**unbuild, "status": "POSTED", "scrap_value": str(scrap_value), "posting": result}

    async def reverse_unbuild(self, unbuild_id: Any, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        unbuild = await self._fetch("assembly_unbuild", unbuild_id)
        if unbuild is None:
            raise NotFoundError("assembly unbuild not found")
        require_transition("assembly_unbuild", unbuild["status"], "REVERSED")
        transaction_id = unbuild.get("posted_transaction_id")
        if transaction_id is None:
            posted = await self._one(
                "SELECT posted_transaction_id AS transaction_id FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant_id AND source_doc_type = 'ASSEMBLY_UNBUILD' AND source_doc_id = :id LIMIT 1",
                id=unbuild["id"],
            )
            transaction_id = (posted or {}).get("transaction_id")
        if transaction_id is None:
            raise UnbuildNotReversible("assembly unbuild was not posted")
        await self.posting.reverse(
            str(transaction_id),
            reason=payload.get("reason") or "unbuild reversal",
            idempotency_key=f"unbuild-reverse:{unbuild_id}",
        )
        await self._update("assembly_unbuild", unbuild_id, {"status": "REVERSED"})
        return serialize(await self._fetch("assembly_unbuild", unbuild_id)) or {}

    # ==================================================================== outsourced ==========
    async def _operation_requires_charge(self, assembly_id: Any) -> bool:
        """Serialize new routing decisions with first publication on the output item."""
        from app.modules.procurement.receiving_policy import has_policy

        row = await self._one(
            """SELECT i.id, a.mode FROM manufacturing.assembly_item m
               JOIN item_master.item i ON i.tenant_id=m.tenant_id AND i.id=m.item_id
               LEFT JOIN item_master.assembly_tracking a ON a.tenant_id=i.tenant_id AND a.item_id=i.id
               WHERE m.tenant_id=:tenant_id AND m.id=:assembly FOR SHARE OF i""",
            assembly=_uuid(assembly_id),
        )
        if not row:
            raise NotFoundError("assembly item not found")
        return bool(row["mode"]) or await has_policy(self.session, self.tenant_id, row["id"])

    async def create_outsourced_operation(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self._require_enabled()
        assembly = await self._assembly(payload.get("assembly_item_id"))
        if not assembly.get("is_outsourced"):
            raise PolicyViolation("assembly item is not configured as outsourced")
        values = dict(payload)
        if await self._operation_requires_charge(assembly["id"]):
            if payload.get("purchase_order_id") or payload.get("status", "PLANNED") != "PLANNED" or payload.get("qty_received"):
                raise ValidationFailed("Create a planned operation and order its service through create-po")
            values = {key: payload[key] for key in ("operation_code", "work_order_id", "qty_ordered") if key in payload}
        elif payload.get("purchase_order_id") and await operation_order(
            self.session, self.tenant_id, _uuid(payload["purchase_order_id"])
        ):
            raise PolicyViolation("A service PO already belongs to its linked operations")
        values["assembly_item_id"] = assembly["id"]
        values["vendor_id"] = _uuid(payload.get("vendor_id"), field="vendor_id")
        values["component_location_id"] = _uuid(payload.get("component_location_id") or await self._default_location())
        return serialize(await self._create("outsourced_operation", values)) or {}

    async def list_outsourced_operations(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("outsourced_operation", status=status, limit=limit)]

    async def _locked_operation(self, operation_id: Any) -> dict[str, Any]:
        operation = await self._one(
            "SELECT * FROM manufacturing.outsourced_operation WHERE tenant_id=:tenant_id AND id=:id FOR UPDATE",
            id=_uuid(operation_id),
        )
        if not operation:
            raise NotFoundError("outsourced operation not found")
        return operation

    async def _service_charge(self, charge_item_id: Any) -> uuid.UUID:
        charge = await self._item(_uuid(charge_item_id, field="charge_item_id"))
        if not charge["is_active"] or charge["item_type_code"] not in {"SERVICE", "OTHER_CHARGE"}:
            raise ValidationFailed("Select an active service or other charge item", details={"field": "charge_item_id"})
        return charge["id"]

    async def _order_operations(
        self, operations: list[dict[str, Any]], payload: Mapping[str, Any], *, consolidated: bool = False
    ) -> dict[str, Any]:
        modes = {
            await self._operation_requires_charge(assembly_id)
            for assembly_id in sorted({op["assembly_item_id"] for op in operations})
        }
        if len(modes) != 1:
            raise PolicyViolation("Order legacy and controlled operations separately")
        protected = modes.pop()
        charge_id = payload.get("charge_item_id")
        if protected:
            await self._require_enabled()
            charge_id = await self._service_charge(charge_id)
        lines = []
        for operation in operations:
            if protected or operation["status"] != "ORDERED":
                require_transition("outsourced_operation", operation["status"], "ORDERED")
            prefix = "Consolidated outsourced" if consolidated else "Outsourced operation"
            lines.append({
                # Retain the original default only for unconfigured operations.
                "item_id": charge_id or operation["assembly_item_id"],
                "description": f"{prefix} {operation['operation_code']}",
                "qty_ordered": str(dec(operation["qty_ordered"])),
                "unit_price": str(dec(payload.get("unit_price") or 0)),
                "uom_id": payload.get("uom_id") if protected or not consolidated else None,
            })
        memo = "outsourced consolidation" if consolidated else f"outsourced:{operations[0]['id']}"
        opts = {"memo": payload.get("memo") or memo}
        if protected:
            opts["actor_id"] = self.actor_id
        po = await self.procurement.create_draft_po(lines=lines, vendor=operations[0]["vendor_id"], opts=opts)
        order_id = _uuid(po["purchase_order_id"])
        if protected:
            # This append-only link pins the receipt owner. Never infer ownership of an
            # existing PO from a policy published after the order was placed.
            order = await self.procurement.get_po(order_id)
            for operation, line in zip(operations, order["lines"], strict=True):
                await self._create("operation_charge_line", {
                    "operation_id": operation["id"], "purchase_order_line_id": _uuid(line["id"]),
                })
        for operation in operations:
            await self._update("outsourced_operation", operation["id"], {
                "status": "ORDERED", "purchase_order_id": order_id,
            })
        return po

    async def create_outsourced_po(self, operation_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        operation = await self._locked_operation(operation_id)
        po = await self._order_operations([operation], payload)
        return {"outsourced_operation_id": str(operation["id"]), "purchase_order": po}

    async def consolidate_outsourced_operations(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        operations = await self._all(
            "SELECT * FROM manufacturing.outsourced_operation WHERE tenant_id=:tenant_id AND vendor_id=:vendor_id "
            "AND status IN ('PLANNED','ORDERED') AND purchase_order_id IS NULL ORDER BY created_at,id FOR UPDATE",
            vendor_id=_uuid(payload.get("vendor_id"), field="vendor_id"),
        )
        if not operations:
            raise ValidationFailed("no eligible outsourced operations to consolidate")
        po = await self._order_operations(operations, payload, consolidated=True)
        return {"purchase_order": po, "consolidated_operations": len(operations)}

    async def _validate_ordered_service(
        self, operation: Mapping[str, Any], line_id: Any, payload: Mapping[str, Any]
    ) -> None:
        from app.modules.procurement.receiving_policy import has_policy

        await self._require_enabled()
        if operation["status"] not in {"ORDERED", "IN_PROCESS"}:
            raise InvalidStateTransition("An open service order is required")
        line = await self.procurement.operation_charge(
            operation["purchase_order_id"], line_id, operation["vendor_id"]
        )
        if not line or dec(line["qty_ordered"]) != dec(operation["qty_ordered"]):
            raise PolicyViolation("An approved, matching service order line is required")
        charge_id = await self._service_charge(line["item_id"])
        assembly = await self._assembly(operation["assembly_item_id"])
        await self._exec(
            "SELECT id FROM item_master.item WHERE tenant_id=:tenant_id AND id=:item FOR SHARE", item=assembly["item_id"],
        )
        if not assembly["is_outsourced"] or await has_policy(self.session, self.tenant_id, assembly["item_id"]):
            raise PolicyViolation("Controlled or unconfigured outsourced work cannot be received through this operation")
        if payload.get("location_id") and _uuid(payload["location_id"]) != operation["component_location_id"]:
            raise PolicyViolation("Build from the operation's component custody location")
        charges = payload.get("charges") or []
        if len(charges) > 1 or any(_uuid(c.get("charge_item_id"), field="charge_item_id") != charge_id for c in charges):
            raise ValidationFailed("Use the service charge on this operation's purchase order")
        if operation["status"] == "ORDERED":
            require_transition("outsourced_operation", "ORDERED", "IN_PROCESS")
            await self._update("outsourced_operation", operation["id"], {"status": "IN_PROCESS"})

    async def _require_owned_components(self, build_id: Any) -> None:
        # The posting owns these row locks. Even a tenant allowing negative stock must
        # have had actual owned components to issue against this operation.
        short = await self._one(
            """SELECT 1 FROM manufacturing.assembly_build_component c
               LEFT JOIN inventory_ledger.inventory_balance b ON b.tenant_id=c.tenant_id
                 AND b.item_id=c.component_item_id AND b.location_id=c.location_id
                 AND b.inventory_status_id=c.inventory_status_id AND b.ownership='OWNED'
                 AND b.qty_class='ON_HAND' AND b.lot_id IS NULL AND b.serial_id IS NULL
               WHERE c.tenant_id=:tenant_id AND c.assembly_build_id=:build
                 AND (b.id IS NULL OR b.qty_on_hand<0) LIMIT 1""",
            build=_uuid(build_id),
        )
        if short:
            raise PolicyViolation("Owned components are missing at the operation location")

    async def receive_outsourced_operation(self, operation_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        operation = await self._locked_operation(operation_id)
        quantity = qty(payload.get("qty_received"))
        remaining = dec(operation["qty_ordered"]) - dec(operation["qty_received"])
        if quantity <= 0 or quantity > remaining:
            raise ValidationFailed("invalid received quantity", details={"remaining": str(remaining)})
        link = await self._one(
            "SELECT purchase_order_line_id FROM manufacturing.operation_charge_line "
            "WHERE tenant_id=:tenant_id AND operation_id=:id", id=operation["id"],
        )
        if link:
            await self._validate_ordered_service(operation, link["purchase_order_line_id"], payload)
        else:
            # 0050 allowed an IN_PROCESS operation without a service-line binding.
            require_transition("outsourced_operation", operation["status"], "RECEIVED")
        build = await self.create_build({
            "assembly_item_id": operation["assembly_item_id"], "qty_built": quantity,
            "location_id": payload.get("location_id") or operation["component_location_id"],
            "lot_id": payload.get("lot_id") if link else None,
            "serial_ids": payload.get("serial_ids") if link else None,
            "compatibility_override": payload.get("compat_override"),
            "compat_context_refs": payload.get("compat_context_refs"),
        })
        if link and not build["components"]:
            raise PolicyViolation("Outsourced work requires a BOM with owned components")
        posted = await self.post_build(build["id"], {} if link else payload)
        if link:
            await self._require_owned_components(build["id"])
        for charge in payload.get("charges") or []:
            await self._create("outsourced_charge", {
                "outsourced_operation_id": operation["id"], "charge_item_id": charge.get("charge_item_id"),
                "cost_category_id": _uuid(charge.get("cost_category_id"), field="cost_category_id"),
                "amount": dec(charge.get("amount") or 0), "currency_code": charge.get("currency_code") or "USD",
                "status": "ACTUAL",
            })
        status = "IN_PROCESS" if link and quantity < remaining else "RECEIVED"
        if link and status == "RECEIVED":
            require_transition("outsourced_operation", "IN_PROCESS", "RECEIVED")
        await self._update("outsourced_operation", operation_id, {
            "qty_received": dec(operation["qty_received"]) + quantity, "status": status,
        })
        return {"outsourced_operation_id": str(operation["id"]), "build": posted}

    async def close_outsourced_operation(self, operation_id: Any) -> dict[str, Any]:
        operation = await self._fetch("outsourced_operation", operation_id)
        if operation is None:
            raise NotFoundError("outsourced operation not found")
        require_transition("outsourced_operation", operation["status"], "CLOSED")
        pending = await self._one(
            "SELECT id FROM manufacturing.outsourced_charge WHERE tenant_id = :tenant_id AND outsourced_operation_id = :id AND status = 'ESTIMATED' LIMIT 1",
            id=operation["id"],
        )
        if pending is not None:
            raise InvalidStateTransition("all outsourced charges must be ACTUAL before closing")
        return serialize(await self._update("outsourced_operation", operation_id, {"status": "CLOSED"})) or {}

    # ==================================================================== ECO ================
    async def create_eco(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        eco = await self._create(
            "eco",
            {
                "eco_number": payload.get("eco_number") or await self._next_number("ECN"),
                "status": "DRAFT",
                "effective_date": payload.get("effective_date"),
                "reason": payload.get("reason") or "",
                "eco_type_id": payload.get("eco_type_id"),
                "memo": payload.get("memo"),
            },
        )
        for line_number, line in enumerate(payload.get("lines") or [], start=1):
            await self._create(
                "eco_line",
                {
                    "eco_id": eco["id"],
                    "line_number": line_number,
                    "item_id": _uuid(line.get("item_id"), field="item_id"),
                    "bom_id": _uuid(line["bom_id"]) if line.get("bom_id") else None,
                    "bom_component_id": _uuid(line["bom_component_id"]) if line.get("bom_component_id") else None,
                    "change_type": line.get("change_type"),
                    "old_value": line.get("old_value") or {},
                    "new_value": line.get("new_value") or {},
                    "status": "PROPOSED",
                },
            )
        return await self.get_eco(eco["id"])

    async def get_eco(self, eco_id: Any) -> dict[str, Any]:
        eco = await self._fetch("eco", eco_id)
        if eco is None:
            raise NotFoundError("ECO not found")
        lines = await self._all(
            "SELECT * FROM manufacturing.eco_line WHERE tenant_id = :tenant_id AND eco_id = :id ORDER BY line_number",
            id=eco["id"],
        )
        result = serialize(eco) or {}
        result["lines"] = [serialize(line) for line in lines]
        return result

    async def list_ecos(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("eco", status=status, limit=limit)]

    async def submit_eco(self, eco_id: Any) -> dict[str, Any]:
        eco = await self._fetch("eco", eco_id)
        if eco is None:
            raise NotFoundError("ECO not found")
        require_transition("eco", eco["status"], "PENDING_APPROVAL")
        return serialize(await self._update("eco", eco_id, {"status": "PENDING_APPROVAL"})) or {}

    async def approve_eco(self, eco_id: Any) -> dict[str, Any]:
        eco = await self._fetch("eco", eco_id)
        if eco is None:
            raise NotFoundError("ECO not found")
        require_transition("eco", eco["status"], "APPROVED")
        return serialize(await self._update("eco", eco_id, {"status": "APPROVED", "approved_by": self.actor_id})) or {}

    async def implement_eco(self, eco_id: Any) -> dict[str, Any]:
        eco = await self.get_eco(eco_id)
        require_transition("eco", eco["status"], "IMPLEMENTED")
        applied = 0
        for line in eco["lines"]:
            if line["status"] != "PROPOSED":
                continue
            change_type = line["change_type"]
            if change_type == "ADD_COMPONENT" and line.get("bom_component_id"):
                await self._update(
                    "bom_component",
                    line["bom_component_id"],
                    line.get("new_value") or {},
                    allowed={"qty_per", "component_yield_percent", "round_up_component_qty"},
                )
            elif change_type == "CHANGE_QTY" and line.get("bom_component_id"):
                await self._update(
                    "bom_component", line["bom_component_id"], {"qty_per": (line.get("new_value") or {}).get("qty_per")}
                )
            elif change_type == "CHANGE_EFFECTIVITY" and line.get("bom_component_id"):
                await self._upsert_component_control(line["bom_component_id"], line.get("new_value") or {})
            elif change_type == "CHANGE_REVISION":
                continue
            await self._exec(
                "UPDATE manufacturing.eco_line SET status = 'APPLIED', updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                id=_uuid(line["id"]),
            )
            applied += 1
        row = await self._update("eco", eco_id, {"status": "IMPLEMENTED", "implemented_at": utc_now()})
        return {**(serialize(row) or {}), "lines_applied": applied}

    # ==================================================================== scheduling =========
    async def create_scheduling_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        method = str(
            payload.get("method") or await self._setting("scheduling.default_method", "BACKWARD") or "BACKWARD"
        ).upper()
        capacity_mode = str(payload.get("capacity_mode") or "INFINITE").upper()
        if method not in {"FORWARD", "BACKWARD"}:
            raise ValidationFailed("scheduling method must be FORWARD or BACKWARD")
        if capacity_mode not in {"INFINITE", "FINITE"}:
            raise ValidationFailed("capacity_mode must be INFINITE or FINITE")
        horizon_start = to_date(payload.get("horizon_start")) or date.today()
        horizon_end = to_date(payload.get("horizon_end")) or (horizon_start + timedelta(days=90))
        run = await self._create(
            "scheduling_run",
            {
                "run_number": await self._next_number("MFGSCH"),
                "method": method,
                "capacity_mode": capacity_mode,
                "horizon_start": horizon_start,
                "horizon_end": horizon_end,
                "status": "QUEUED",
                "work_center_scope": {
                    "scope": payload.get("scope") or {},
                    "policy_version": await self._setting("scheduling.policy_version", "mfg-sched-v1")
                    or "mfg-sched-v1",
                },
            },
        )
        await self.execute_scheduling_run(run["id"])
        return await self.get_scheduling_run(run["id"])

    async def get_scheduling_run(self, run_id: Any) -> dict[str, Any]:
        run = await self._fetch("scheduling_run", run_id)
        if run is None:
            raise NotFoundError("scheduling run not found")
        counted = await self._one(
            "SELECT COUNT(*) AS operations, COUNT(violation_reason) AS violations FROM manufacturing.scheduled_operation "
            "WHERE tenant_id = :tenant_id AND scheduling_run_id = :id",
            id=run["id"],
        )
        result = serialize(run) or {}
        result["operation_count"] = int((counted or {}).get("operations") or 0)
        result["violation_count"] = int((counted or {}).get("violations") or 0)
        return result

    async def list_scheduled_operations(self, run_id: Any, *, limit: int = 500) -> list[dict[str, Any]]:
        return [
            serialize(row)
            for row in await self._all(
                "SELECT * FROM manufacturing.scheduled_operation WHERE tenant_id = :tenant_id AND scheduling_run_id = :id "
                "ORDER BY planned_start, sequence LIMIT :limit",
                id=_uuid(run_id),
                limit=max(1, min(limit, 1000)),
            )
        ]

    async def execute_scheduling_run(self, run_id: Any) -> dict[str, Any]:
        run = await self._fetch("scheduling_run", run_id)
        if run is None:
            raise NotFoundError("scheduling run not found")
        require_transition("scheduling_run", run["status"], "RUNNING")
        await self._update("scheduling_run", run_id, {"status": "RUNNING", "started_at": utc_now()})
        operations = await self._all(
            """
            SELECT woo.*, wo.end_date AS wo_due_date, wo.start_date AS wo_start_date, wo.document_number,
                   wo.qty_ordered, wc.capacity_hours_per_day, wc.efficiency_percent, wcc.id AS calendar_id
              FROM manufacturing.work_order_operation woo
              JOIN manufacturing.work_order wo ON wo.tenant_id = woo.tenant_id AND wo.id = woo.work_order_id
              JOIN manufacturing.work_center wc ON wc.tenant_id = woo.tenant_id AND wc.id = woo.work_center_id
              LEFT JOIN manufacturing.work_center_calendar wcc ON wcc.tenant_id = wc.tenant_id AND wcc.id = wc.calendar_id
             WHERE woo.tenant_id = :tenant_id AND woo.status IN ('PENDING','IN_PROGRESS')
               AND wo.status IN ('RELEASED','IN_PROCESS')
             ORDER BY wo.end_date, woo.sequence
            """
        )
        capacity_used: dict[tuple[str, date], Decimal] = {}
        created = 0
        for operation in operations:
            routing_step = None
            if operation.get("routing_step_id"):
                routing_step = await self._fetch("routing_step", operation["routing_step_id"])
            setup = dec((routing_step or {}).get("setup_time_minutes") or 0) / Decimal("60")
            run_per_unit = dec((routing_step or {}).get("run_time_per_unit_minutes") or 0) / Decimal("60")
            efficiency = dec(operation.get("efficiency_percent") or 100) / Decimal("100")
            duration_hours = (setup + run_per_unit * dec(operation.get("qty_ordered") or 1)) / (
                efficiency or Decimal("1")
            )
            if duration_hours <= 0:
                duration_hours = Decimal("0.5")
            if str(run["method"]) == "BACKWARD":
                end = datetime.combine(operation["wo_due_date"], datetime.min.time(), tzinfo=UTC) + timedelta(hours=17)
            else:
                end = datetime.combine(operation["wo_start_date"], datetime.min.time(), tzinfo=UTC) + timedelta(hours=8)
            violation = None
            if str(run["capacity_mode"]) == "FINITE":
                capacity = dec(operation.get("capacity_hours_per_day") or 8)
                cursor = end - timedelta(hours=float(duration_hours))
                day = cursor.date()
                used = capacity_used.get((operation["work_center_id"], day), ZERO)
                if used + duration_hours > capacity:
                    violation = "INSUFFICIENT_CAPACITY"
                capacity_used[(operation["work_center_id"], day)] = used + duration_hours
            start = end - timedelta(hours=float(duration_hours))
            await self._create(
                "scheduled_operation",
                {
                    "scheduling_run_id": run["id"],
                    "work_order_operation_id": operation["id"],
                    "work_center_id": operation["work_center_id"],
                    "planned_start": start,
                    "planned_end": end,
                    "sequence": operation["sequence"],
                    "is_compressed": False,
                    "violation_reason": violation,
                },
            )
            created += 1
        await self._update("scheduling_run", run_id, {"status": "SUCCEEDED", "finished_at": utc_now()})
        return {"scheduling_run_id": str(run["id"]), "scheduled_operations": created}

    async def apply_scheduling_run(self, run_id: Any, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        run = await self._fetch("scheduling_run", run_id)
        if run is None:
            raise NotFoundError("scheduling run not found")
        if run["status"] != "SUCCEEDED":
            raise InvalidStateTransition("only successful scheduling runs can be applied")
        rows = await self._all(
            "SELECT so.*, woo.work_order_id FROM manufacturing.scheduled_operation so "
            "JOIN manufacturing.work_order_operation woo ON woo.tenant_id = so.tenant_id AND woo.id = so.work_order_operation_id "
            "WHERE so.tenant_id = :tenant_id AND so.scheduling_run_id = :id",
            id=run["id"],
        )
        changed = 0
        if not payload.get("dry_run"):
            for row in rows:
                await self._exec(
                    "UPDATE manufacturing.work_order_operation SET planned_start = :start, planned_end = :end, updated_at = now(), version = version + 1 "
                    "WHERE tenant_id = :tenant_id AND id = :id",
                    start=row["planned_start"],
                    end=row["planned_end"],
                    id=row["work_order_operation_id"],
                )
                changed += 1
        return {
            "scheduling_run_id": str(run["id"]),
            "operations_applied": changed,
            "dry_run": bool(payload.get("dry_run")),
        }

    async def list_capacity_plans(self, *, work_center_id: Any | None = None, limit: int = 500) -> list[dict[str, Any]]:
        query = "SELECT * FROM manufacturing.capacity_plan WHERE tenant_id = :tenant_id"
        params: dict[str, Any] = {"limit": max(1, min(limit, 1000))}
        if work_center_id:
            query += " AND work_center_id = :work_center_id"
            params["work_center_id"] = _uuid(work_center_id)
        query += " ORDER BY bucket_date LIMIT :limit"
        return [serialize(row) for row in await self._all(query, **params)]

    async def rollup_capacity(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(payload or {})
        days = int(payload.get("days") or 30)
        start = payload.get("start_date") or date.today()
        work_centers = await self._all(
            "SELECT * FROM manufacturing.work_center WHERE tenant_id = :tenant_id AND is_active"
        )
        buckets = 0
        for work_center in work_centers:
            for offset in range(days):
                bucket = start + timedelta(days=offset)
                load_row = await self._one(
                    "SELECT COALESCE(SUM(load_hours), 0) AS load FROM manufacturing.work_center_load WHERE tenant_id = :tenant_id "
                    "AND work_center_id = :wc AND load_date = :bucket",
                    wc=work_center["id"],
                    bucket=bucket,
                )
                load_hours = dec((load_row or {}).get("load") or 0)
                available = dec(work_center["capacity_hours_per_day"]) * (dec(work_center["efficiency_percent"]) / 100)
                status = "OK"
                if load_hours > available:
                    status = "OVERLOADED"
                elif available > 0 and load_hours < available / 2:
                    status = "UNDERLOADED"
                existing = await self._one(
                    "SELECT id FROM manufacturing.capacity_plan WHERE tenant_id = :tenant_id AND work_center_id = :wc AND bucket_date = :bucket",
                    wc=work_center["id"],
                    bucket=bucket,
                )
                if existing:
                    await self._update(
                        "capacity_plan",
                        existing["id"],
                        {"available_hours": available, "load_hours": load_hours, "status": status},
                    )
                else:
                    await self._create(
                        "capacity_plan",
                        {
                            "work_center_id": work_center["id"],
                            "bucket_date": bucket,
                            "available_hours": available,
                            "load_hours": load_hours,
                            "status": status,
                        },
                    )
                buckets += 1
        return {"buckets": buckets, "work_centers": len(work_centers)}

    # ==================================================================== available-to-build =
    async def available_to_build(
        self, item_id: Any, *, location_id: Any | None = None, as_of: date | None = None, level_mode: str | None = None
    ) -> dict[str, Any]:
        assembly = await self._fetch("assembly_item", item_id)
        if assembly is None:
            raise NotFoundError("assembly item not found")
        mode = str(
            level_mode or await self._setting("available_to_build.level_mode", "ALL_LEVELS") or "ALL_LEVELS"
        ).upper()
        basis = str(await self._setting("available_to_build.basis", "ON_HAND") or "ON_HAND").upper()
        moment = as_of or date.today()
        location = location_id or await self._default_location()
        policy_version = await self._setting("available_to_build.policy_version", "atb-v1") or "atb-v1"
        limiting: dict[str, Any] | None = None
        component_limit: Decimal | None = None
        on_hand = await self._on_hand(assembly["item_id"], location, basis)
        components = await self.resolve_bom(assembly["id"], as_of=moment, qty_ordered=1)
        for component in components:
            required_per_unit = dec(component["qty_required"])
            if required_per_unit <= 0:
                component["available"] = None
                continue
            available = await self._on_hand(_uuid(component["component_item_id"]), location, basis)
            component["available"] = str(available)
            component["qty_per"] = str(required_per_unit)
            units_from_component = (available / required_per_unit).to_integral_value(rounding="ROUND_FLOOR")
            if component_limit is None or units_from_component < component_limit:
                component_limit = units_from_component
                component["limiting"] = True
                limiting = {
                    "component_item_id": component["component_item_id"],
                    "item_number": component.get("item_number"),
                    "available": str(available),
                    "qty_per": str(required_per_unit),
                }
        # atb-v1: buildable = min over component requirement paths (phantom-expanded); a BOM-less
        # assembly is limited by its own on-hand supply (RULE-MFG-20 deterministic floor).
        buildable = component_limit if component_limit is not None else on_hand
        buildable = max(buildable or ZERO, ZERO)
        buildable_qty = buildable.to_integral_value(rounding="ROUND_FLOOR")
        buildable_qty_str = str(int(buildable_qty))
        input_hash = atb_input_hash(
            assembly_item_id=assembly["id"],
            item_id=assembly["item_id"],
            location_id=location,
            level_mode=mode,
            basis=basis,
            as_of=str(moment),
            components=components,
            on_hand=on_hand,
            buildable_qty=buildable_qty_str,
        )
        per_level = atb_per_level(components)
        await emit_outbox(
            self.session,
            event_type="available_to_build.calculated",
            tenant_id=str(self.tenant_id),
            aggregate_type="ASSEMBLY_ITEM",
            aggregate_id=str(assembly["id"]),
            payload={
                "tenant_id": str(self.tenant_id),
                "item_id": str(assembly["item_id"]),
                "assembly_item_id": str(assembly["id"]),
                "location_id": str(location),
                "level_mode": mode,
                "basis": basis,
                "as_of": str(moment),
                "buildable_qty": buildable_qty_str,
                "on_hand": str(on_hand),
                "limiting_component": limiting,
                "limiting_component_id": limiting["component_item_id"] if limiting else None,
                "qty_per_component": limiting["qty_per"] if limiting else None,
                "available_component_qty": limiting["available"] if limiting else None,
                "per_level": per_level,
                "policy_version": policy_version,
                "input_hash": input_hash,
                "degraded": False,
                "approximation": False,
            },
            aggregate_version=1,
        )
        return {
            "assembly_item_id": str(assembly["id"]),
            "item_id": str(assembly["item_id"]),
            "location_id": str(location),
            "as_of": str(moment),
            "level_mode": mode,
            "basis": basis,
            "on_hand": str(on_hand),
            "buildable_qty": buildable_qty_str,
            "limiting_component": limiting,
            "policy_version": policy_version,
            "input_hash": input_hash,
            "per_level": per_level,
            "degraded": False,
            "components": components,
        }

    async def _on_hand(self, item_id: uuid.UUID, location_id: Any, basis: str) -> Decimal:
        try:
            availability = await self.balances.availability(item_id=str(item_id), location_id=str(location_id))
            value = availability.get("available") if basis == "AVAILABLE" else availability.get("on_hand")
            return dec(value or 0)
        except Exception:
            row = await self._one(
                "SELECT COALESCE(SUM(qty_on_hand), 0) AS on_hand, COALESCE(SUM(qty_available), 0) AS available "
                "FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant_id AND item_id = :item_id AND location_id = :location_id",
                item_id=item_id,
                location_id=_uuid(location_id),
            )
            key = "available" if basis == "AVAILABLE" else "on_hand"
            return dec((row or {}).get(key) or 0)

    # ==================================================================== compatibility =======
    async def _compat_gate(
        self,
        assembly_item_id: Any,
        *,
        context: str,
        components: Sequence[Mapping[str, Any]],
        override: bool,
        context_refs: Mapping[str, Any],
        override_reason: str | None = None,
        persist: bool = False,
    ) -> dict[str, Any] | None:
        assembly = await self._fetch("assembly_item", assembly_item_id)
        if assembly is None:
            return None
        saved = await self._library_items.component_values(
            [_uuid(c.get("item_id"), field="item_id") for c in components]
        )
        rule_sets = await self._load_rule_sets(assembly, context=context, context_refs=context_refs)
        if not rule_sets and not persist:
            return None
        rule_set_views = []
        versions: dict[str, Any] = {}
        for rule_set in rule_sets:
            rules = await self._all(
                "SELECT * FROM manufacturing.compat_rule WHERE tenant_id = :tenant_id AND rule_set_id = :id AND is_active ORDER BY priority, code",
                id=rule_set["id"],
            )
            view_rules = tuple(
                compat_engine.RuleView(
                    code=rule["code"],
                    rule_type=rule["rule_type"],
                    subject_type=rule["subject_type"],
                    subject_expr=rule.get("subject_expr") or {},
                    constraint_expr=rule.get("constraint_expr") or {},
                    severity=rule["severity"],
                    message_code=rule["message_code"],
                    priority=int(rule["priority"]),
                    effective_from=str(rule["effective_from"]) if rule.get("effective_from") else None,
                    effective_to=str(rule["effective_to"]) if rule.get("effective_to") else None,
                    is_active=bool(rule["is_active"]),
                )
                for rule in rules
            )
            rule_set_views.append(
                compat_engine.RuleSetView(
                    code=rule_set["code"],
                    scope_type=rule_set["scope_type"],
                    priority=int(rule_set["priority"]),
                    enforcement_mode=rule_set["enforcement_mode"],
                    rules=view_rules,
                    scope_ref_key=str(rule_set.get("scope_ref_id") or rule_set.get("scope_ref_text") or ""),
                    status=rule_set["status"],
                )
            )
            versions[rule_set["code"]] = f"{rule_set['status']}:{rule_set['version']}"
        slots = []
        if rule_sets:
            slots = [
                dict(row)
                for row in await self._all(
                    "SELECT * FROM manufacturing.compat_slot_def WHERE tenant_id = :tenant_id AND is_active AND (assembly_item_id = :assembly_id OR bom_revision_id IN (SELECT br.id FROM manufacturing.bom_revision br JOIN manufacturing.bom b ON b.tenant_id = br.tenant_id AND b.id = br.bom_id WHERE b.tenant_id = :tenant_id AND b.assembly_item_id = :assembly_id))",
                    assembly_id=assembly["id"],
                )
            ]
        enriched_components = []
        for component in components:
            attributes = saved[_uuid(component["item_id"])]
            enriched_components.append({**dict(component), "attributes": attributes})
        effective_override = bool(override)
        if effective_override and not override_reason:
            raise CompatibilityViolation("compatibility override requires a mandatory reason")
        result = compat_engine.evaluate(
            rule_set_views,
            components=enriched_components,
            slots=slots,
            as_of=str(date.today()),
            tenant_default=str(await self._setting("compat.enforcement_default", "HARD") or "HARD"),
            override=effective_override,
        )
        record_id = None
        if rule_sets or persist:
            configuration_hash = compat_engine.configuration_hash(
                assembly_item_id=assembly["id"],
                components=enriched_components,
                attributes={},
                rule_set_versions=versions,
            )
            record = await self._create(
                "compat_configuration",
                {
                    "configuration_hash": configuration_hash,
                    "assembly_item_id": assembly["id"],
                    "context": context,
                    "context_ref_type": "REFERENCE" if context_refs else None,
                    "context_ref_id": next(iter([str(value) for value in context_refs.values() if value]), None),
                    "components_snapshot": enriched_components,
                    "attributes_snapshot": {
                        component["item_id"]: component.get("attributes") or {} for component in enriched_components
                    },
                    "matched_rule_sets": list(result.matched_rule_sets),
                    "matched_rules": list(result.matched_rules),
                    "rule_set_versions": versions,
                    "result": result.result,
                    "violation_count": result.violation_count,
                    "override_by": self.actor_id if effective_override else None,
                    "override_reason": override_reason if effective_override else None,
                    "overridden_at": utc_now() if effective_override else None,
                    "validated_at": utc_now(),
                    "requested_by": self.actor_id,
                },
            )
            record_id = str(record["id"])
        payload = result.as_payload()
        payload["configuration_id"] = record_id
        payload["configuration_hash"] = configuration_hash if "configuration_hash" in locals() else None
        if result.blocked:
            raise CompatibilityViolation(
                "configuration violates a HARD compatibility rule set",
                details={"violations": payload["violations"], "configuration_id": record_id},
            )
        return payload

    async def _load_rule_sets(
        self, assembly: Mapping[str, Any], *, context: str, context_refs: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        revision = await self._resolve_revision(assembly["id"], as_of=date.today(), revision_id=None)
        rows = await self._all(
            "SELECT * FROM manufacturing.compat_rule_set WHERE tenant_id = :tenant_id AND status = 'ACTIVE' "
            "AND effective_from <= :today AND (effective_to IS NULL OR effective_to >= :today)",
            today=date.today(),
        )
        matched: list[dict[str, Any]] = []
        refs = {str(value) for value in context_refs.values() if value}
        for row in rows:
            scope = str(row["scope_type"]).upper()
            ref = str(row.get("scope_ref_id") or row.get("scope_ref_text") or "")
            if scope == "ASSEMBLY":
                if ref and ref not in {
                    str(assembly["id"]),
                    str(assembly["item_id"]),
                    str(assembly.get("item_number") or ""),
                }:
                    continue
            elif scope == "BOM_REVISION":
                if revision is None or (ref and ref != str(revision["id"])):
                    continue
            elif scope in CONTEXT_SCOPES:
                if ref and ref not in refs:
                    continue
                if not ref and not refs and not context_refs:
                    continue
            else:
                continue
            matched.append(row)
        return matched

    async def validate_configuration(self, payload: Mapping[str, Any], *, simulate: bool = False) -> dict[str, Any]:
        assembly = await self._assembly(payload.get("assembly_item_id"))
        components = payload.get("components")
        if components is None:
            components = [
                {"item_id": component["component_item_id"], "qty": component["qty_required"]}
                for component in await self.resolve_bom(
                    assembly["id"], as_of=date.today(), qty_ordered=payload.get("qty") or 1
                )
            ]
        override = bool(payload.get("override"))
        result = await self._compat_gate(
            assembly["id"],
            context=str(payload.get("context") or "ATB").upper(),
            components=components,
            override=override,
            context_refs=payload.get("context_refs") or {},
            override_reason=payload.get("override_reason"),
            persist=True,
        )
        return {"simulate": simulate, **(result or {"result": "VALID", "violations": []})}

    async def get_compat_configuration(self, configuration_id: Any) -> dict[str, Any]:
        row = await self._fetch("compat_configuration", configuration_id)
        if row is None:
            raise NotFoundError("compatibility configuration not found")
        return serialize(row) or {}

    async def list_compat_configurations(
        self, *, assembly_item_id: Any | None = None, result: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM manufacturing.compat_configuration WHERE tenant_id = :tenant_id"
        params: dict[str, Any] = {"limit": max(1, min(limit, 500))}
        if assembly_item_id:
            query += " AND assembly_item_id = :assembly_item_id"
            params["assembly_item_id"] = _uuid(assembly_item_id)
        if result:
            query += " AND result = :result"
            params["result"] = result.upper()
        query += " ORDER BY validated_at DESC LIMIT :limit"
        return [serialize(row) for row in await self._all(query, **params)]

    async def compat_report(self, *, assembly_item_id: Any | None = None, limit: int = 200) -> dict[str, Any]:
        rows = await self.list_compat_configurations(assembly_item_id=assembly_item_id, limit=limit)
        violations = [row for row in rows if row["violation_count"]]
        return {"total": len(rows), "with_violations": len(violations), "records": rows}

    # compatibility master data CRUD -----------------------------------------------------------
    async def create_attribute_def(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await lock_libraries(self.session, self.tenant_id)
        if await self._one(
            "SELECT id FROM manufacturing.compat_attribute_def WHERE tenant_id = :tenant_id AND code = :code",
            code=payload.get("code"),
        ):
            raise DuplicateDocument("compatibility attribute code is already defined")
        return serialize(await self._create("compat_attribute_def", payload)) or {}

    async def list_attribute_defs(self) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("compat_attribute_def")]

    async def update_attribute_def(
        self, attribute_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        await lock_libraries(self.session, self.tenant_id)
        if await self._one(
            "SELECT id FROM manufacturing.attribute_binding WHERE tenant_id = :tenant_id "
            "AND attribute_def_id = :id LIMIT 1",
            id=_uuid(attribute_id),
        ):
            raise PolicyViolation("change managed attributes through the library revision")
        allowed = {"name", "unit", "choices", "applicable_item_types", "is_active", "description"}
        return (
            serialize(
                await self._update(
                    "compat_attribute_def",
                    attribute_id,
                    payload,
                    allowed=allowed,
                    expected_version=expected_version,
                )
            )
            or {}
        )

    async def set_item_attributes(self, item_id: Any, values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        item_uuid = _uuid(item_id, field="item_id")
        prepared = await self._library_items.prepare_write(item_uuid, values)
        stored: list[dict[str, Any]] = []
        for definition, raw in prepared:
            data_type = str(definition["data_type"])
            column = {"TEXT": "value_text", "NUMERIC": "value_number", "BOOL": "value_bool"}.get(
                data_type, "value_json"
            )
            if data_type == "NUMERIC" and raw is not None:
                raw = dec(raw)
            row = await self._one(
                "SELECT id FROM manufacturing.compat_attribute_value WHERE tenant_id = :tenant_id AND item_id = :item_id AND attribute_def_id = :attribute_id",
                item_id=item_uuid,
                attribute_id=definition["id"],
            )
            values_payload: dict[str, Any] = {
                "value_text": None,
                "value_number": None,
                "value_bool": None,
                "value_json": None,
            }
            values_payload[column] = raw
            values_payload.update(
                attribute_def_id=definition["id"], item_id=item_uuid, provenance="MANUAL", updated_by=self.actor_id
            )
            if row is not None:
                stored.append(serialize(await self._update("compat_attribute_value", row["id"], values_payload)) or {})
            else:
                stored.append(serialize(await self._create("compat_attribute_value", values_payload)) or {})
        return stored

    async def get_item_attributes(self, item_id: Any) -> dict[str, Any]:
        item = await self._item(item_id)
        saved = await self._library_items.saved([item["id"]])
        return {"item_id": str(item["id"]), "attributes": saved[item["id"]]}

    async def create_rule_set(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return serialize(await self._create("compat_rule_set", payload)) or {}

    async def list_rule_sets(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("compat_rule_set", status=status)]

    async def get_rule_set(self, rule_set_id: Any) -> dict[str, Any]:
        rule_set = await self._fetch("compat_rule_set", rule_set_id)
        if rule_set is None:
            raise NotFoundError("compatibility rule set not found")
        rules = await self._all(
            "SELECT * FROM manufacturing.compat_rule WHERE tenant_id = :tenant_id AND rule_set_id = :id ORDER BY priority, code",
            id=rule_set["id"],
        )
        result = serialize(rule_set) or {}
        result["rules"] = [serialize(rule) for rule in rules]
        return result

    async def update_rule_set(
        self, rule_set_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {
            "name",
            "priority",
            "enforcement_mode",
            "effective_from",
            "effective_to",
            "description",
            "scope_ref_id",
            "scope_ref_text",
        }
        return (
            serialize(
                await self._update(
                    "compat_rule_set",
                    rule_set_id,
                    payload,
                    allowed=allowed,
                    status_from="DRAFT",
                    expected_version=expected_version,
                )
            )
            or {}
        )

    async def activate_rule_set(self, rule_set_id: Any) -> dict[str, Any]:
        rule_set = await self._fetch("compat_rule_set", rule_set_id)
        if rule_set is None:
            raise NotFoundError("compatibility rule set not found")
        require_transition("compat_rule_set", rule_set["status"], "ACTIVE")
        if not await self._all(
            "SELECT id FROM manufacturing.compat_rule WHERE tenant_id = :tenant_id AND rule_set_id = :id",
            id=rule_set["id"],
        ):
            raise ValidationFailed("cannot activate a rule set without rules")
        return serialize(await self._update("compat_rule_set", rule_set_id, {"status": "ACTIVE"})) or {}

    async def retire_rule_set(self, rule_set_id: Any) -> dict[str, Any]:
        rule_set = await self._fetch("compat_rule_set", rule_set_id)
        if rule_set is None:
            raise NotFoundError("compatibility rule set not found")
        require_transition("compat_rule_set", rule_set["status"], "RETIRED")
        return serialize(await self._update("compat_rule_set", rule_set_id, {"status": "RETIRED"})) or {}

    async def add_rule(self, rule_set_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        rule_set = await self._fetch("compat_rule_set", rule_set_id)
        if rule_set is None:
            raise NotFoundError("compatibility rule set not found")
        if rule_set["status"] != "DRAFT":
            raise InvalidStateTransition("rules can only be edited on DRAFT rule sets")
        values = dict(payload)
        values["rule_set_id"] = rule_set["id"]
        return serialize(await self._create("compat_rule", values)) or {}

    async def update_rule(
        self, rule_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        rule = await self._fetch("compat_rule", rule_id)
        if rule is None:
            raise NotFoundError("compatibility rule not found")
        allowed = {"subject_expr", "constraint_expr", "severity", "message_code", "priority", "is_active"}
        return (
            serialize(
                await self._update(
                    "compat_rule", rule_id, payload, allowed=allowed, expected_version=expected_version
                )
            )
            or {}
        )

    async def create_slot(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return serialize(await self._create("compat_slot_def", payload)) or {}

    async def list_slots(self, *, assembly_item_id: Any | None = None) -> list[dict[str, Any]]:
        if assembly_item_id:
            rows = await self._all(
                "SELECT * FROM manufacturing.compat_slot_def WHERE tenant_id = :tenant_id AND assembly_item_id = :id",
                id=_uuid(assembly_item_id),
            )
            return [serialize(row) for row in rows]
        return [serialize(row) for row in await self._list("compat_slot_def")]

    async def update_slot(
        self, slot_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {
            "capacity",
            "component_attribute_constraints",
            "units_per_component",
            "is_required",
            "sort_order",
            "is_active",
            "unit",
        }
        return (
            serialize(
                await self._update(
                    "compat_slot_def", slot_id, payload, allowed=allowed, expected_version=expected_version
                )
            )
            or {}
        )

    async def create_condition_code(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return serialize(await self._create("condition_code", payload)) or {}

    async def list_condition_codes(self) -> list[dict[str, Any]]:
        return [serialize(row) for row in await self._list("condition_code")]

    async def update_condition_code(
        self, condition_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {
            "name",
            "is_used",
            "is_sellable_default",
            "is_committable_default",
            "description",
            "sort_order",
            "is_active",
        }
        return (
            serialize(
                await self._update(
                    "condition_code", condition_id, payload, allowed=allowed, expected_version=expected_version
                )
            )
            or {}
        )

    # ==================================================================== preferences =========
    async def get_preferences(self) -> dict[str, Any]:
        rows = await self._all(
            "SELECT key, value, version FROM platform.tenant_setting WHERE tenant_id = :tenant_id AND namespace = 'manufacturing' ORDER BY key"
        )
        flags = await self._all(
            "SELECT flag_key, is_enabled FROM platform.feature_flag WHERE tenant_id = :tenant_id AND flag_key LIKE 'manufacturing.%' ORDER BY flag_key"
        )
        return {
            "settings": {row["key"]: row["value"] for row in rows},
            "flags": {row["flag_key"]: row["is_enabled"] for row in flags},
            # Additive optimistic-concurrency token: 1 + the sum of the per-row versions of the
            # tenant's manufacturing settings rows. Every preference write increments at least one
            # row version (or inserts a row at version 1), so the token is strictly increasing.
            "version": 1 + sum(int(row["version"]) for row in rows),
        }

    async def _preferences_version(self) -> int:
        row = await self._one(
            "SELECT 1 + COALESCE(SUM(version), 0) AS version FROM platform.tenant_setting "
            "WHERE tenant_id = :tenant_id AND namespace = 'manufacturing'"
        )
        return int((row or {}).get("version") or 1)

    async def update_preferences(
        self, settings: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        import json as json_module

        # ``version``/``expected_version`` are request precondition control fields (If-Match / body),
        # never manufacturing preference keys.
        clean = {
            str(key): value
            for key, value in settings.items()
            if str(key) not in {"version", "expected_version"}
        }
        # Settings live in one ``platform.tenant_setting`` row per key, so no single row-version
        # predicate can guard the whole map. Serialize same-tenant preference writers for the
        # caller's transaction with a transaction-scoped advisory lock (taken by guarded and
        # unconditional writers alike), then compare the aggregate version before writing anything
        # (a stale attempt writes/audits nothing).
        await self._exec(
            "SELECT pg_advisory_xact_lock(hashtextextended("
            "CAST(:tenant_id AS text) || '.manufacturing.preferences', 0))",
            tenant_id=str(self.tenant_id),
        )
        if expected_version is not None:
            current_version = await self._preferences_version()
            if current_version != expected_version:
                raise StaleVersion(
                    "manufacturing preferences version does not match If-Match",
                    details={
                        "resource": "manufacturing_preferences",
                        "expected_version": expected_version,
                        "current_version": current_version,
                    },
                )
        for key, value in clean.items():
            raw = json_module.dumps(value) if not isinstance(value, str) else json_module.dumps(value)
            await self._exec(
                "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default, created_at, updated_at, version) "
                "VALUES (gen_random_uuid(), :tenant_id, 'manufacturing', :key, CAST(:value AS jsonb), :value_type, false, now(), now(), 1) "
                "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = EXCLUDED.value, updated_at = now(), version = platform.tenant_setting.version + 1",
                key=key,
                value=raw,
                value_type="json",
            )
        return await self.get_preferences()

    # ==================================================================== deferred refs =======
    async def _upsert_component_control(self, bom_component_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        return await self.upsert_component_control(bom_component_id, payload)

    async def get_assembly_item_by_item_id(self, item_id: Any) -> dict[str, Any]:
        """Resolve the assembly extension from an item-master item id (FS-10 draft-WO path)."""
        row = await self._one(
            "SELECT * FROM manufacturing.assembly_item WHERE tenant_id = :tenant_id AND item_id = :item_id",
            item_id=_uuid(item_id, field="item_id"),
        )
        if row is None:
            raise NotFoundError("assembly item not found", details={"item_id": str(item_id)})
        return await self.get_assembly_item(row["id"])

    # ==================================================================== canonical surface gaps ==
    async def get_attribute_def(self, attribute_id: Any) -> dict[str, Any]:
        row = await self._fetch("compat_attribute_def", attribute_id)
        if row is None:
            raise NotFoundError("compatibility attribute definition not found")
        return serialize(row) or {}

    async def list_rule_set_rules(self, rule_set_id: Any) -> list[dict[str, Any]]:
        await self.get_rule_set(rule_set_id)
        return [
            serialize(row) or {}
            for row in await self._all(
                "SELECT * FROM manufacturing.compat_rule WHERE tenant_id = :tenant_id AND rule_set_id = :id "
                "ORDER BY priority, code",
                id=_uuid(rule_set_id),
            )
        ]

    async def delete_rule_set(self, rule_set_id: Any) -> None:
        rule_set = await self._fetch("compat_rule_set", rule_set_id)
        if rule_set is None:
            raise NotFoundError("compatibility rule set not found")
        if rule_set["status"] != "DRAFT":
            raise InvalidStateTransition(
                "only DRAFT compatibility rule sets can be deleted; retire ACTIVE sets instead"
            )
        await self._exec(
            "DELETE FROM manufacturing.compat_rule WHERE tenant_id = :tenant_id AND rule_set_id = :id",
            id=rule_set["id"],
        )
        await self._exec(
            "DELETE FROM manufacturing.compat_rule_set WHERE tenant_id = :tenant_id AND id = :id",
            id=rule_set["id"],
        )

    async def delete_rule(self, rule_id: Any) -> None:
        rule = await self._fetch("compat_rule", rule_id)
        if rule is None:
            raise NotFoundError("compatibility rule not found")
        rule_set = await self._fetch("compat_rule_set", rule["rule_set_id"])
        if rule_set is None or rule_set["status"] != "DRAFT":
            raise InvalidStateTransition("rules can only be deleted from DRAFT compatibility rule sets")
        await self._exec(
            "DELETE FROM manufacturing.compat_rule WHERE tenant_id = :tenant_id AND id = :id", id=rule["id"]
        )

    async def list_eco_lines(self, eco_id: Any) -> list[dict[str, Any]]:
        eco = await self._fetch("eco", eco_id)
        if eco is None:
            raise NotFoundError("ECO not found")
        return [
            serialize(row) or {}
            for row in await self._all(
                "SELECT * FROM manufacturing.eco_line WHERE tenant_id = :tenant_id AND eco_id = :id ORDER BY line_number",
                id=eco["id"],
            )
        ]

    async def list_operation_completions(self, operation_id: Any) -> list[dict[str, Any]]:
        operation = await self._fetch("work_order_operation", operation_id)
        if operation is None:
            raise NotFoundError("work order operation not found")
        return [
            serialize(row) or {}
            for row in await self._all(
                "SELECT * FROM manufacturing.operation_completion WHERE tenant_id = :tenant_id "
                "AND work_order_operation_id = :id ORDER BY completion_number",
                id=operation["id"],
            )
        ]

    async def update_bom(
        self, bom_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {"bom_code", "name", "is_default", "effective_from", "effective_to"}
        row = await self._update(
            "bom", bom_id, payload, allowed=allowed, status_from="DRAFT", expected_version=expected_version
        )
        return serialize(row) or {}

    async def update_routing_step_charge(
        self, charge_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        allowed = {"charge_item_id", "rate", "rate_uom", "cost_category_id", "sort_order"}
        row = await self._update(
            "routing_step_charge", charge_id, payload, allowed=allowed, expected_version=expected_version
        )
        return serialize(row) or {}

    async def update_work_order_component(
        self, component_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        component = await self._fetch("work_order_component", component_id)
        if component is None:
            raise NotFoundError("work order component not found")
        line = await self._fetch("work_order_line", component["work_order_line_id"])
        work_order = await self._fetch("work_order", line["work_order_id"]) if line is not None else None
        if work_order is None:
            raise NotFoundError("work order not found for component")
        if work_order["status"] not in {"PLANNED", "FIRM_PLANNED"}:
            raise InvalidStateTransition(
                "component quantities can only be edited before release", details={"status": work_order["status"]}
            )
        allowed = {"qty_required", "component_yield_percent", "round_up_component_qty", "over_issue_tolerance"}
        if payload.get("qty_required") is not None:
            new_qty = qty(payload["qty_required"])
            if new_qty <= 0:
                raise ValidationFailed("qty_required must be > 0")
            if new_qty < dec(component["qty_issued"]):
                raise ValidationFailed("qty_required cannot be below the already issued quantity")
        row = await self._update(
            "work_order_component", component_id, payload, allowed=allowed, expected_version=expected_version
        )
        return serialize(row) or {}

    async def update_work_order_operation(
        self, operation_id: Any, payload: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        operation = await self._fetch("work_order_operation", operation_id)
        if operation is None:
            raise NotFoundError("work order operation not found")
        status = payload.get("status")
        if status is not None and str(status).upper() not in {"PENDING", "IN_PROGRESS", "COMPLETED", "SKIPPED"}:
            raise ValidationFailed("invalid work order operation status", details={"status": status})
        allowed = {
            "status",
            "planned_start",
            "planned_end",
            "qty_completed",
            "qty_scrapped",
            "setup_minutes_actual",
            "run_minutes_actual",
        }
        values = dict(payload)
        if values.get("status") is not None:
            values["status"] = str(values["status"]).upper()
        if values.get("status") == "COMPLETED":
            values["actual_end"] = utc_now()
            values.setdefault("actual_start", operation.get("actual_start") or utc_now())
        row = await self._update(
            "work_order_operation",
            operation_id,
            values,
            allowed=allowed | {"actual_start", "actual_end"},
            expected_version=expected_version,
        )
        return serialize(row) or {}

    async def create_unbuild_from_build(self, build_id: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        build = await self._fetch("assembly_build", build_id)
        if build is None:
            raise NotFoundError("assembly build not found")
        if build["status"] != "POSTED":
            raise InvalidStateTransition(
                "only POSTED assembly builds can be unbuilt", details={"status": build["status"]}
            )
        already = await self._one(
            "SELECT COALESCE(SUM(qty_unbuilt), 0) AS qty FROM manufacturing.assembly_unbuild "
            "WHERE tenant_id = :tenant_id AND original_assembly_build_id = :build_id AND status IN ('DRAFT','POSTED')",
            build_id=build["id"],
        )
        existing = dec((already or {}).get("qty") or 0)
        requested = qty(payload.get("qty_unbuilt") or build["qty_built"])
        if existing + requested > dec(build["qty_built"]):
            raise UnbuildNotReversible(
                "unbuild quantity exceeds the original build quantity",
                details={"built": str(build["qty_built"]), "already_unbuilt": str(existing)},
            )
        values = {
            "assembly_item_id": build["assembly_item_id"],
            "qty_unbuilt": requested,
            "location_id": build["location_id"],
            "uom_id": build["uom_id"],
            "original_assembly_build_id": build["id"],
            "transaction_date": payload.get("transaction_date") or date.today(),
            "bom_revision_id": build.get("bom_revision_id"),
            "reason_code_id": payload.get("reason_code_id"),
            "lines": payload.get("lines") or [],
        }
        return await self.create_unbuild(values)

    async def create_wip_transaction(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        transaction_type = str(payload.get("wip_transaction_type") or "").upper()
        if transaction_type not in {"ISSUE", "COMPLETION", "CLOSE"}:
            raise ValidationFailed("wip_transaction_type must be ISSUE, COMPLETION or CLOSE")
        work_order = await self._fetch("work_order", payload.get("work_order_id"))
        if work_order is None:
            raise NotFoundError("work order not found")
        if work_order["status"] in {"VOID", "CANCELLED", "CLOSED"}:
            raise InvalidStateTransition(
                "work order does not accept WIP transactions", details={"status": work_order["status"]}
            )
        lines = list(payload.get("lines") or [])
        if transaction_type == "CLOSE":
            await self._require_enabled(wip=True)
            if work_order["wo_type"] != "WIP":
                raise ValidationFailed("T-19 value-only close applies only to WIP work orders")
            if lines:
                raise ValidationFailed(
                    "CLOSE is value-only (qty 0 + residual value) and takes no quantity lines; "
                    "post it to reconcile the work order WIP balance"
                )
            if work_order["status"] not in {"BUILT", "RELEASED", "IN_PROCESS"}:
                raise InvalidStateTransition("only built/released work orders can be closed")
        transaction_date = to_date(payload.get("transaction_date")) or date.today()
        location_id = payload.get("location_id") or work_order.get("wip_location_id") or await self._default_location()
        status_id = payload.get("inventory_status_id") or await self._default_status()
        doc = await self._create(
            "wip_transaction",
            {
                "document_number": payload.get("document_number") or await self._next_number("WIP"),
                "transaction_date": transaction_date,
                "status": "DRAFT",
                "wip_transaction_type": transaction_type,
                "work_order_id": work_order["id"],
                "is_backflush": bool(payload.get("is_backflush", False)),
                "memo": payload.get("memo"),
            },
        )
        for index, line in enumerate(lines, start=1):
            item_id = line.get("item_id")
            if item_id is None:
                raise ValidationFailed("WIP transaction lines require item_id", details={"line": index})
            quantity = qty(line.get("qty"))
            if quantity == 0:
                raise ValidationFailed("WIP transaction line qty must be non-zero", details={"line": index})
            await self._create(
                "wip_transaction_line",
                {
                    "wip_transaction_id": doc["id"],
                    "line_number": index,
                    "item_id": _uuid(item_id, field="item_id"),
                    "qty": quantity,
                    "uom_id": _uuid(line.get("uom_id") or work_order["uom_id"]),
                    "unit_cost": dec(line.get("unit_cost") or 0),
                    "value_base": dec(line.get("value_base") or 0),
                    "is_assembly_output": bool(line.get("is_assembly_output", False)),
                    "work_order_component_id": _uuid(line["work_order_component_id"])
                    if line.get("work_order_component_id")
                    else None,
                    "location_id": _uuid(line.get("location_id") or location_id),
                    "inventory_status_id": _uuid(line.get("inventory_status_id") or status_id),
                },
            )
        return await self.get_wip_transaction(doc["id"])

    async def _apply_generic_wip_issue(
        self,
        header: Mapping[str, Any],
        details: Mapping[str, Any],
        transaction: Mapping[str, Any],
        result: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Apply the work-order/WIP/commitment side effects of a generic T-17 WIP issue."""
        components = [dict(component) for component in details["components"]]
        used: set[str] = set()
        qty_by_component: dict[str, Decimal] = {}
        event_components: list[dict[str, Any]] = []
        for line in transaction["lines"]:
            quantity = dec(line["qty"])
            explicit_component = line.get("work_order_component_id")
            component = self._match_work_order_component(
                components, item_id=line["item_id"], component_id=explicit_component
            )
            if component is not None and (explicit_component or str(component["id"]) not in used):
                used.add(str(component["id"]))
                already = dec(component.get("qty_issued") or 0)
                tolerance = dec(component.get("over_issue_tolerance") or 0)
                allowed = dec(component["qty_required"]) * (1 + tolerance / 100)
                if already + quantity > allowed + YIELD_EPSILON:
                    raise WoOverBuild(
                        "component over-issue exceeds tolerance",
                        details={
                            "component_id": component["id"],
                            "max": str(allowed),
                            "requested": str(already + quantity),
                        },
                    )
                qty_by_component[str(component["id"])] = (
                    qty_by_component.get(str(component["id"]), ZERO) + quantity
                )
                await self._exec(
                    "UPDATE manufacturing.work_order_component SET qty_issued = qty_issued + :qty, updated_at = now(), version = version + 1 "
                    "WHERE tenant_id = :tenant_id AND id = :id",
                    qty=quantity,
                    id=_uuid(component["id"]),
                )
            event_components.append(
                {
                    "item_id": line["item_id"],
                    "component_item_id": line["item_id"],
                    "qty": str(quantity),
                    "work_order_component_id": component["id"] if component is not None else None,
                    "location_id": line["location_id"],
                    "inventory_status_id": line["inventory_status_id"],
                }
            )
        total_qty = sum((qty(dec(line["qty"])) for line in transaction["lines"]), ZERO)
        line_value = sum((dec(line.get("value_base") or 0) for line in transaction["lines"]), ZERO)
        value_issued = dec(payload.get("value_issued") if payload.get("value_issued") is not None else line_value)
        if header["status"] == "RELEASED":
            await self._update("work_order", header["id"], {"status": "IN_PROCESS"})
        await self._bump_wip_balance(
            _uuid(header["id"]), qty_issued=total_qty, value_issued=value_issued
        )
        consumed = await self._consume_work_order_commitments(
            header["id"],
            qty_by_component,
            transaction_id=str(result.get("transaction_id") or ""),
        )
        await self._emit_manufacturing_event(
            "wip.issued",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=transaction["id"],
            payload={
                "wip_transaction_id": str(transaction["id"]),
                "work_order_id": str(header["id"]),
                "is_backflush": bool(transaction.get("is_backflush")),
                "lines": [
                    {
                        "line_number": line["line_number"],
                        "item_id": line["item_id"],
                        "qty": str(dec(line["qty"])),
                        "uom_id": line["uom_id"],
                        "work_order_component_id": line.get("work_order_component_id"),
                        "location_id": line["location_id"],
                    }
                    for line in transaction["lines"]
                ],
                "value_issued": str(value_issued),
                "commitments": consumed,
                "via": "WIP_TRANSACTION_POST",
            },
        )
        await self._emit_manufacturing_event(
            "component.consumed",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=transaction["id"],
            payload={
                "source_ref": str(transaction["id"]),
                "source_type": "WIP_ISSUE",
                "work_order_id": str(header["id"]),
                "components": event_components,
            },
        )
        return consumed

    async def _apply_generic_wip_completion(
        self,
        header: Mapping[str, Any],
        details: Mapping[str, Any],
        transaction: Mapping[str, Any],
        result: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Apply the work-order/WIP/commitment side effects of a generic T-18 WIP completion."""
        components = [dict(component) for component in details["components"]]
        used: set[str] = set()
        output_qty = ZERO
        output_value = ZERO
        component_cost_total = ZERO
        backflush_qty: dict[str, Decimal] = {}
        backflush_components: list[dict[str, Any]] = []
        for line in transaction["lines"]:
            quantity = dec(line["qty"])
            if line["is_assembly_output"]:
                output_qty += quantity
                output_value += dec(line.get("value_base") or 0)
                continue
            component_cost_total += dec(line.get("value_base") or 0)
            component = self._match_work_order_component(
                components, item_id=line["item_id"], component_id=line.get("work_order_component_id")
            )
            explicit_component = line.get("work_order_component_id")
            if component is not None and (explicit_component or str(component["id"]) not in used):
                used.add(str(component["id"]))
                already = dec(component.get("qty_issued") or 0)
                tolerance = dec(component.get("over_issue_tolerance") or 0)
                allowed = dec(component["qty_required"]) * (1 + tolerance / 100)
                if already + quantity > allowed + YIELD_EPSILON:
                    raise WoOverBuild(
                        "component backflush exceeds tolerance",
                        details={
                            "component_id": component["id"],
                            "max": str(allowed),
                            "requested": str(already + quantity),
                        },
                    )
                backflush_qty[str(component["id"])] = (
                    backflush_qty.get(str(component["id"]), ZERO) + quantity
                )
                await self._exec(
                    "UPDATE manufacturing.work_order_component SET qty_issued = qty_issued + :qty, updated_at = now(), version = version + 1 "
                    "WHERE tenant_id = :tenant_id AND id = :id",
                    qty=quantity,
                    id=_uuid(component["id"]),
                )
                backflush_components.append(
                    {
                        "item_id": line["item_id"],
                        "component_item_id": line["item_id"],
                        "qty": str(quantity),
                        "work_order_component_id": component["id"],
                        "location_id": line["location_id"],
                        "inventory_status_id": line["inventory_status_id"],
                    }
                )
        value_completed = dec(
            payload.get("value_completed") if payload.get("value_completed") is not None else output_value
        )
        if component_cost_total == ZERO and backflush_components:
            from app.contracts.costing.reads import resolve_item_unit_costs

            costs = await resolve_item_unit_costs(
                self.session,
                self.tenant_id,
                sorted({str(item["item_id"]) for item in backflush_components}),
                as_of=to_date(transaction.get("transaction_date")) or date.today(),
            )
            component_cost_total = sum(
                (
                    _qty(dec(item["qty"]) * dec((costs.get(str(item["item_id"])) or {}).get("unit_cost")))
                    for item in backflush_components
                ),
                ZERO,
            )
        current_wip = await self._one(
            "SELECT value_issued FROM manufacturing.work_order_wip_balance "
            "WHERE tenant_id = :tenant_id AND work_order_id = :id",
            id=_uuid(header["id"]),
        ) or {"value_issued": ZERO}
        projected_issued_value = dec(current_wip["value_issued"]) + component_cost_total
        conversion_credit = max(value_completed - projected_issued_value, ZERO)
        value_issued_credit = component_cost_total + conversion_credit
        completed_status = None
        new_built = dec(header["qty_built"]) + output_qty
        if output_qty > 0:
            remaining = dec(header["qty_ordered"]) - dec(header["qty_built"])
            if output_qty > remaining + YIELD_EPSILON:
                raise WoOverBuild("completion exceeds ordered quantity", details={"remaining": str(remaining)})
        if output_qty > 0 and header["status"] in {"RELEASED", "IN_PROCESS"}:
            completed_status = "BUILT" if new_built >= dec(header["qty_ordered"]) else "IN_PROCESS"
            await self._update(
                "work_order", header["id"], {"qty_built": new_built, "status": completed_status}
            )
            await self._exec(
                "UPDATE manufacturing.work_order_line SET qty_built = :qty, status = CASE WHEN :qty >= qty_ordered THEN 'BUILT' ELSE 'IN_PROCESS' END, "
                "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND work_order_id = :wo",
                qty=new_built,
                wo=header["id"],
            )
        await self._bump_wip_balance(
            _uuid(header["id"]),
            qty_completed=output_qty,
            value_completed=value_completed,
            qty_issued=sum(backflush_qty.values(), ZERO),
            value_issued=value_issued_credit,
        )
        consumed = await self._consume_work_order_commitments(
            header["id"],
            backflush_qty,
            transaction_id=str(result.get("transaction_id") or ""),
        )
        await self._emit_manufacturing_event(
            "wip.completed",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=transaction["id"],
            payload={
                "wip_transaction_id": str(transaction["id"]),
                "work_order_id": str(header["id"]),
                "qty": str(output_qty),
                "value_completed": str(value_completed),
                "value_issued_credited": str(value_issued_credit),
                "component_cost": str(component_cost_total),
                "conversion_credit": str(conversion_credit),
                "variance": str(dec(payload.get("variance") or 0)),
                "is_backflush": bool(backflush_qty),
                "commitments": consumed,
                "via": "WIP_TRANSACTION_POST",
            },
        )
        if backflush_qty:
            await self._emit_manufacturing_event(
                "wip.backflushed",
                aggregate_type="WIP_TRANSACTION",
                aggregate_id=transaction["id"],
                payload={
                    "wip_transaction_id": str(transaction["id"]),
                    "work_order_id": str(header["id"]),
                    "qty": str(sum(backflush_qty.values(), ZERO)),
                    "components": backflush_components,
                },
            )
            await self._emit_manufacturing_event(
                "component.consumed",
                aggregate_type="WIP_TRANSACTION",
                aggregate_id=transaction["id"],
                payload={
                    "source_ref": str(transaction["id"]),
                    "source_type": "WIP_BACKFLUSH",
                    "work_order_id": str(header["id"]),
                    "components": backflush_components,
                },
            )
        if completed_status == "BUILT":
            await self._emit_manufacturing_event(
                "work_order.built",
                aggregate_type="WORK_ORDER",
                aggregate_id=header["id"],
                payload={
                    "work_order_id": str(header["id"]),
                    "qty_built": str(new_built),
                    "build_ref": str(transaction["id"]),
                    "source": "WIP_COMPLETION",
                },
            )
        return consumed

    async def _post_wip_close_transaction(
        self, transaction: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Post the single value-only T-19 close transaction (qty 0 + signed residual WIP value)."""
        await self._require_enabled(wip=True)
        header = await self._fetch("work_order", transaction["work_order_id"])
        if header is None:
            raise NotFoundError("work order not found")
        if header["wo_type"] != "WIP":
            raise ValidationFailed("T-19 value-only close applies only to WIP work orders")
        if header["status"] not in {"BUILT", "RELEASED", "IN_PROCESS"}:
            raise InvalidStateTransition("only built/released work orders can be closed")
        require_transition("work_order", header["status"], "CLOSED")
        residual = dec((await self.get_wip_balance(header["id"])).get("wip_value") or 0)
        if residual == 0:
            raise ValidationFailed(
                "work order WIP residual is zero; value-only T-19 requires a non-zero residual value"
            )
        transaction_date = payload.get("transaction_date") or transaction.get("transaction_date") or date.today()
        location_id = payload.get("location_id") or header.get("wip_location_id") or await self._default_location()
        status_id = payload.get("inventory_status_id") or await self._default_status()
        item_id = await self._assembly_item_id(header["assembly_item_id"])
        movement = wip_close_movement(
            item_id=item_id,
            location_id=location_id,
            inventory_status_id=status_id,
            residual=residual,
        )
        result = await self.posting.post_wip_close(
            transaction_date=transaction_date,
            source_doc_type="WIP_TRANSACTION",
            source_doc_id=str(transaction["id"]),
            idempotency_key=payload.get("idempotency_key") or f"wip-close:{transaction['id']}",
            movements=[movement],
        )
        await self._update(
            "wip_transaction",
            transaction["id"],
            {"status": "POSTED", "posted_transaction_id": _uuid(result["transaction_id"], field="transaction_id")},
        )
        released = await self._release_work_order_commitments(header["id"])
        await self._exec(
            "UPDATE manufacturing.work_order_wip_balance SET status = 'CLOSED', wip_value = 0, "
            "last_ledger_sequence = COALESCE(:seq, last_ledger_sequence), updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            seq=result.get("ledger_sequence"),
            wo=header["id"],
        )
        await self._update("work_order", header["id"], {"status": "CLOSED"})
        await self._exec(
            "UPDATE manufacturing.work_order_line SET status = 'CLOSED', updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND work_order_id = :wo",
            wo=header["id"],
        )
        ledger_txn_id = str(result["transaction_id"])
        await self._emit_manufacturing_event(
            "wip.closed",
            aggregate_type="WIP_TRANSACTION",
            aggregate_id=transaction["id"],
            payload={
                "wip_transaction_id": str(transaction["id"]),
                "work_order_id": str(header["id"]),
                "residual_value": str(residual),
                "variance_ref": ledger_txn_id,
                "ledger_transaction_id": ledger_txn_id,
                "value_only": True,
                "qty_base": "0",
                "released_commitments": released,
            },
        )
        await self._emit_manufacturing_event(
            "work_order.closed",
            aggregate_type="WORK_ORDER",
            aggregate_id=header["id"],
            payload={
                "work_order_id": str(header["id"]),
                "qty_built": str(dec(header["qty_built"])),
                "qty_scrapped": str(dec(header.get("qty_scrapped") or 0)),
                "variance_refs": [ledger_txn_id],
                "wip_transaction_id": str(transaction["id"]),
                "released_commitments": released,
            },
        )
        return {
            **transaction,
            "status": "POSTED",
            "posted_transaction_id": ledger_txn_id,
            "residual_value": str(residual),
            "released_commitments": released,
            "posting": result,
        }

    async def post_wip_transaction(
        self, wip_transaction_id: Any, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        payload = dict(payload or {})
        transaction = await self.get_wip_transaction(wip_transaction_id)
        require_transition("wip_transaction", transaction["status"], "POSTED")
        txn_type = str(transaction["wip_transaction_type"]).upper()
        if txn_type == "CLOSE":
            return await self._post_wip_close_transaction(transaction, payload)
        if not transaction["lines"]:
            raise ValidationFailed("WIP transaction has no lines to post")
        if txn_type not in {"ISSUE", "COMPLETION"}:
            raise ValidationFailed("unsupported WIP transaction type")
        await self._require_enabled(wip=True)
        header = await self._fetch("work_order", transaction["work_order_id"])
        if header is None:
            raise NotFoundError("work order not found")
        details = await self.get_work_order(header["id"])
        movements = []
        for line in transaction["lines"]:
            signed = dec(line["qty"]) if line["is_assembly_output"] else -dec(line["qty"])
            movement_type = (
                f"WIP_{txn_type}"
                if txn_type == "ISSUE" or line["is_assembly_output"]
                else "WIP_ISSUE"
            )
            movement = {
                "item_id": line["item_id"],
                "location_id": line["location_id"],
                "inventory_status_id": line["inventory_status_id"],
                "qty": str(signed),
                "movement_type": movement_type,
                "source_line_ref": str(line["line_number"]),
                "unit_cost": str(dec(line["unit_cost"])),
            }
            if dec(line.get("value_base") or 0) != 0:
                movement["value_base"] = str(dec(line["value_base"]))
            movements.append(movement)
        common = {
            "transaction_date": transaction["transaction_date"],
            "source_doc_type": "WIP_TRANSACTION",
            "source_doc_id": str(transaction["id"]),
            "idempotency_key": payload.get("idempotency_key") or f"wip-post:{transaction['id']}",
            "movements": movements,
        }
        if txn_type == "ISSUE":
            result = await self.posting.post_wip_issue(**common)
        else:
            result = await self.posting.post_wip_completion(**common)
        await self._update(
            "wip_transaction",
            transaction["id"],
            {"status": "POSTED", "posted_transaction_id": _uuid(result["transaction_id"], field="transaction_id")},
        )
        if txn_type == "ISSUE":
            consumed = await self._apply_generic_wip_issue(header, details, transaction, result, payload)
        else:
            consumed = await self._apply_generic_wip_completion(header, details, transaction, result, payload)
        return {
            **transaction,
            "status": "POSTED",
            "posted_transaction_id": str(result["transaction_id"]),
            "posting": result,
            "commitments_consumed": consumed,
        }

    async def mass_create_work_orders(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        requests = payload.get("work_orders") or payload.get("items") or []
        if not isinstance(requests, list) or not requests:
            raise ValidationFailed("work_orders must be a non-empty list")
        if len(requests) > 100:
            raise ValidationFailed("at most 100 work orders can be created per request")
        created = []
        for entry in requests:
            if not isinstance(entry, Mapping):
                raise ValidationFailed("work_orders entries must be objects")
            created.append(await self.create_work_order(entry))
        return {"items": created, "count": len(created)}


TABLES = TABLE_BY_NAME
