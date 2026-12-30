"""FS-05 costing persistence (async SQLAlchemy Core; no ORM cross-imports).

Owns every write to the ``costing`` tables. FS-04 calls :class:`CostingWriter` in step 13 of its posting
transaction so cost artefacts commit atomically with the ledger; the API service calls the higher-level
repository helpers. No commits here — callers own the transaction boundary.

Read helpers return JSON-safe dicts (UUID/date/Decimal serialised) for the API/contract layers.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.outbox import emit as emit_outbox
from app.modules.costing import tables as t
from app.modules.costing.engine import (
    ItemCostState,
    LayerState,
    ValueResult,
)
from app.modules.costing.errors import CostingNotFound, CostingStaleVersion, CostingValidationError

TWELVE = Decimal("0.000000000001")


def _q(value: Decimal | int | str | None) -> Decimal:
    if value is None:
        return Decimal("0")
    return Decimal(str(value)).quantize(TWELVE)


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value.quantize(TWELVE), "f")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json(item) for item in value]
    return value


def _row(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): _json(value) for key, value in mapping.items()}


def _one_or_none(mapping: Any) -> dict[str, Any] | None:
    return _row(dict(mapping)) if mapping is not None else None


def _filter_present(value: Any) -> bool:
    """Optional UUID filters treat ``None`` and empty/whitespace strings as absent."""
    return value is not None and not (isinstance(value, str) and not value.strip())


class CostingRepository:
    """Read/write repository for the 25 costing tables (tenant-scoped)."""

    def __init__(self, session: AsyncSession, tenant_id: UUID | str) -> None:
        self.session = session
        self.tenant_id = UUID(str(tenant_id))

    # ------------------------------------------------------------------ generic helpers ------
    async def _select(self, table: Any, *conditions: Any, limit: int | None = None) -> list[dict[str, Any]]:
        statement = select(table).where(table.c.tenant_id == self.tenant_id, *conditions)
        if limit is not None:
            statement = statement.limit(limit)
        result = await self.session.execute(statement)
        return [_row(dict(mapping)) for mapping in result.mappings().all()]

    async def _get(self, table: Any, row_id: UUID | str) -> dict[str, Any] | None:
        result = await self.session.execute(
            select(table).where(table.c.tenant_id == self.tenant_id, table.c.id == UUID(str(row_id)))
        )
        mapping = result.mappings().first()
        return _one_or_none(mapping)

    async def _insert(self, table: Any, values: Mapping[str, Any]) -> dict[str, Any]:
        row_id = uuid4()
        payload = {"id": row_id, "tenant_id": self.tenant_id, **dict(values)}
        await self.session.execute(insert(table).values(**payload))
        await self.session.flush()
        row = await self._get(table, row_id)
        if row is None:  # pragma: no cover - insert/read race only
            raise CostingValidationError("inserted row could not be read back")
        return row

    async def _update(
        self,
        table: Any,
        row_id: UUID | str,
        values: Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        payload = dict(values)
        if "version" in table.c and "version" not in payload:
            payload["version"] = table.c.version + 1
        statement = update(table).where(table.c.tenant_id == self.tenant_id, table.c.id == UUID(str(row_id)))
        if expected_version is not None:
            statement = statement.where(table.c.version == int(expected_version))
        result = await self.session.execute(statement.values(**payload).returning(table))
        mapping = result.mappings().first()
        if mapping is None:
            if expected_version is not None:
                current = await self._get(table, row_id)
                if current is not None:
                    raise CostingStaleVersion(
                        f"{table.name} version does not match If-Match",
                        details={"expected_version": expected_version, "current_version": current["version"]},
                    )
            raise CostingNotFound(f"{table.name} row not found", code=f"{table.name.upper()}_NOT_FOUND")
        return _row(dict(mapping))

    async def _count(self, table: Any, *conditions: Any) -> int:
        result = await self.session.execute(
            select(func.count()).select_from(table).where(table.c.tenant_id == self.tenant_id, *conditions)
        )
        return int(result.scalar_one())

    # ------------------------------------------------------------- item costs / layers ------
    async def list_item_costs(
        self,
        *,
        item_id: str | None = None,
        location_id: str | None = None,
        location_costing_group_id: str | None = None,
        lot_id: str | None = None,
        serial_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        conditions = []
        for column, value in (
            (t.item_cost.c.item_id, item_id),
            (t.item_cost.c.location_id, location_id),
            (t.item_cost.c.location_costing_group_id, location_costing_group_id),
            (t.item_cost.c.lot_id, lot_id),
            (t.item_cost.c.serial_id, serial_id),
        ):
            if _filter_present(value):
                conditions.append(column == UUID(str(value)))
        if status is not None:
            conditions.append(t.item_cost.c.status == status.upper())
        return await self._select(t.item_cost, *conditions, limit=max(1, min(limit, 500)))

    async def get_item_cost(self, item_cost_id: str) -> dict[str, Any] | None:
        row = await self._get(t.item_cost, item_cost_id)
        if row is None:
            return None
        row["layer_count"] = await self._count(t.cost_layer, t.cost_layer.c.item_cost_id == UUID(item_cost_id))
        row["ledger_entry_count"] = await self._count(
            t.cost_ledger_entry, t.cost_ledger_entry.c.item_cost_id == UUID(item_cost_id)
        )
        return row

    async def item_cost_state(self, item_cost_id: str) -> tuple[ItemCostState, list[LayerState]]:
        row = await self._get(t.item_cost, item_cost_id)
        if row is None:
            raise CostingNotFound("item cost not found", code="ITEM_COST_NOT_FOUND")
        state = ItemCostState(
            qty_on_hand=Decimal(row["qty_on_hand"]),
            value_base=Decimal(row["value_base"]),
            avg_cost=Decimal(row["avg_cost"]),
            last_purchase_price=(
                None if row["last_purchase_price"] is None else Decimal(row["last_purchase_price"])
            ),
            status=row["status"],
            cost_provisional=bool(row["cost_provisional"]),
            last_cost_ledger_seq=row["last_cost_ledger_seq"],
            item_cost_id=str(row["id"]),
        )
        layers = [
            LayerState(
                layer_id=str(layer["id"]),
                layer_seq=int(layer["layer_seq"]),
                layer_date=date.fromisoformat(layer["layer_date"]),
                qty_original=Decimal(layer["qty_original"]),
                qty_remaining=Decimal(layer["qty_remaining"]),
                unit_cost=Decimal(layer["unit_cost"]),
                value_remaining=Decimal(layer["value_remaining"]),
                status=layer["status"],
                estimated=bool(layer["estimated"]),
                derived_from_layer_id=layer["derived_from_layer_id"],
            )
            for layer in await self.list_layers(item_cost_id)
        ]
        return state, layers

    async def get_or_create_item_cost(
        self,
        *,
        item_id: str,
        costing_method: str,
        location_id: str | None = None,
        location_costing_group_id: str | None = None,
        lot_id: str | None = None,
        serial_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the cost object for a posting, inserting a zero CURRENT row when absent."""
        conditions = [
            t.item_cost.c.item_id == UUID(str(item_id)),
            t.item_cost.c.location_id.is_(None) if location_id is None else t.item_cost.c.location_id == UUID(str(location_id)),
            t.item_cost.c.location_costing_group_id.is_(None)
            if location_costing_group_id is None
            else t.item_cost.c.location_costing_group_id == UUID(str(location_costing_group_id)),
            t.item_cost.c.lot_id.is_(None) if lot_id is None else t.item_cost.c.lot_id == UUID(str(lot_id)),
            t.item_cost.c.serial_id.is_(None) if serial_id is None else t.item_cost.c.serial_id == UUID(str(serial_id)),
        ]
        statement = select(t.item_cost).where(t.item_cost.c.tenant_id == self.tenant_id, *conditions)
        mapping = (await self.session.execute(statement)).mappings().first()
        if mapping is not None:
            return _row(dict(mapping))
        return await self._insert(
            t.item_cost,
            {
                "item_id": UUID(str(item_id)),
                "location_id": UUID(str(location_id)) if location_id else None,
                "location_costing_group_id": UUID(str(location_costing_group_id)) if location_costing_group_id else None,
                "lot_id": UUID(str(lot_id)) if lot_id else None,
                "serial_id": UUID(str(serial_id)) if serial_id else None,
                "costing_method": str(costing_method).upper(),
                "qty_on_hand": Decimal("0"),
                "value_base": Decimal("0"),
                "avg_cost": Decimal("0"),
                "status": "CURRENT",
                "cost_provisional": False,
            },
        )

    async def list_layers(
        self, item_cost_id: str, *, status: str | None = None, limit: int = 500
    ) -> list[dict[str, Any]]:
        conditions = [t.cost_layer.c.item_cost_id == UUID(str(item_cost_id))]
        if status is not None:
            conditions.append(t.cost_layer.c.status == status.upper())
        statement = (
            select(t.cost_layer)
            .where(t.cost_layer.c.tenant_id == self.tenant_id, *conditions)
            .order_by(t.cost_layer.c.layer_date, t.cost_layer.c.layer_seq)
            .limit(max(1, min(limit, 1000)))
        )
        result = await self.session.execute(statement)
        return [_row(dict(mapping)) for mapping in result.mappings().all()]

    async def consumption_trail(self, layer_id: str) -> list[dict[str, Any]]:
        statement = select(t.cost_layer_consumption).where(
            t.cost_layer_consumption.c.tenant_id == self.tenant_id,
            t.cost_layer_consumption.c.cost_layer_id == UUID(str(layer_id)),
        ).order_by(t.cost_layer_consumption.c.consumption_seq)
        result = await self.session.execute(statement)
        return [_row(dict(mapping)) for mapping in result.mappings().all()]

    async def valuation_summary(self, *, item_id: str | None = None, location_id: str | None = None) -> dict[str, Any]:
        conditions = []
        if _filter_present(item_id):
            conditions.append(t.item_cost.c.item_id == UUID(str(item_id)))
        if _filter_present(location_id):
            conditions.append(t.item_cost.c.location_id == UUID(str(location_id)))
        rows = await self._select(t.item_cost, *conditions)
        items = [
            {
                "item_id": row["item_id"],
                "location_id": row["location_id"],
                "location_costing_group_id": row["location_costing_group_id"],
                "qty": row["qty_on_hand"],
                "value_base": row["value_base"],
                "avg_or_standard_cost": row["avg_cost"],
                "method": row["costing_method"],
                "status": row["status"],
            }
            for row in rows
        ]
        total_qty = _q(sum((Decimal(item["qty"]) for item in items), Decimal("0")))
        total_value = _q(sum((Decimal(item["value_base"]) for item in items), Decimal("0")))
        return {"items": items, "totals": {"qty": format(total_qty, "f"), "value_base": format(total_value, "f")}}

    async def valuation_by_layer(self, *, item_id: str | None = None, location_id: str | None = None) -> dict[str, Any]:
        conditions = []
        if _filter_present(item_id):
            conditions.append(t.item_cost.c.item_id == UUID(str(item_id)))
        if _filter_present(location_id):
            conditions.append(t.item_cost.c.location_id == UUID(str(location_id)))
        costs = await self._select(t.item_cost, *conditions)
        items: list[dict[str, Any]] = []
        for cost in costs:
            for layer in await self.list_layers(cost["id"]):
                items.append(
                    {
                        "item_id": cost["item_id"],
                        "location_id": cost["location_id"],
                        "layer_id": layer["id"],
                        "layer_seq": layer["layer_seq"],
                        "layer_date": layer["layer_date"],
                        "qty_remaining": layer["qty_remaining"],
                        "unit_cost": layer["unit_cost"],
                        "value_remaining": layer["value_remaining"],
                        "status": layer["status"],
                    }
                )
        return {"items": items}

    async def pending_recalculations(self, *, item_id: str | None = None) -> dict[str, Any]:
        conditions = [t.item_cost.c.status == "PENDING_RECALC"]
        if _filter_present(item_id):
            conditions.append(t.item_cost.c.item_id == UUID(str(item_id)))
        rows = await self._select(t.item_cost, *conditions)
        return {"items": rows, "counts": {"PENDING_RECALC": len(rows)}}

    # ------------------------------------------------------------------ categories ----------
    async def list_categories(self, *, active: bool | None = None) -> list[dict[str, Any]]:
        conditions = []
        if active is not None:
            conditions.append(t.cost_category.c.is_active.is_(active))
        return await self._select(t.cost_category, *conditions)

    async def get_category(self, category_id: str) -> dict[str, Any] | None:
        return await self._get(t.cost_category, category_id)

    async def create_category(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._insert(t.cost_category, values)

    async def update_category(
        self, category_id: str, values: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        return await self._update(t.cost_category, category_id, values, expected_version=expected_version)

    # ------------------------------------------------------------------ templates -----------
    async def list_templates(self, *, inactive: bool | None = None) -> list[dict[str, Any]]:
        conditions = []
        if inactive is not None:
            conditions.append(t.cost_template.c.is_inactive.is_(inactive))
        return await self._select(t.cost_template, *conditions)

    async def get_template(self, template_id: str) -> dict[str, Any] | None:
        template = await self._get(t.cost_template, template_id)
        if template is not None:
            template["lines"] = await self._select(
                t.cost_template_line, t.cost_template_line.c.cost_template_id == UUID(str(template_id))
            )
        return template

    async def create_template(self, values: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        template = await self._insert(t.cost_template, values)
        for line in lines:
            await self._insert(t.cost_template_line, {"cost_template_id": template["id"], **dict(line)})
        return await self.get_template(template["id"]) or template

    async def update_template(
        self,
        template_id: str,
        values: Mapping[str, Any],
        lines: Sequence[Mapping[str, Any]] | None = None,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        await self._update(t.cost_template, template_id, values, expected_version=expected_version)
        if lines is not None:
            await self.session.execute(
                delete(t.cost_template_line).where(
                    t.cost_template_line.c.tenant_id == self.tenant_id,
                    t.cost_template_line.c.cost_template_id == UUID(str(template_id)),
                )
            )
            for line in lines:
                await self._insert(t.cost_template_line, {"cost_template_id": template_id, **dict(line)})
        return await self.get_template(template_id) or {}

    # ------------------------------------------------------------------ versions ------------
    async def list_versions(self, *, status: str | None = None) -> list[dict[str, Any]]:
        conditions = []
        if status is not None:
            conditions.append(t.cost_version.c.status == status.upper())
        return await self._select(t.cost_version, *conditions)

    async def get_version(self, version_id: str) -> dict[str, Any] | None:
        return await self._get(t.cost_version, version_id)

    async def create_version(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._insert(t.cost_version, values)

    async def update_version(self, version_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._update(t.cost_version, version_id, values)

    async def list_planned_standards(self, version_id: str, *, item_id: str | None = None, approved: bool | None = None) -> list[dict[str, Any]]:
        conditions = [t.planned_standard_cost.c.cost_version_id == UUID(str(version_id))]
        if _filter_present(item_id):
            conditions.append(t.planned_standard_cost.c.item_id == UUID(str(item_id)))
        if approved is not None:
            conditions.append(t.planned_standard_cost.c.is_approved.is_(approved))
        return await self._select(t.planned_standard_cost, *conditions)

    async def upsert_planned_standard(self, version_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        existing = await self.session.execute(
            select(t.planned_standard_cost).where(
                t.planned_standard_cost.c.tenant_id == self.tenant_id,
                t.planned_standard_cost.c.cost_version_id == UUID(str(version_id)),
                t.planned_standard_cost.c.item_id == UUID(str(values["item_id"])),
                t.planned_standard_cost.c.cost_category_id == UUID(str(values["cost_category_id"])),
            )
        )
        mapping = existing.mappings().first()
        if mapping is not None:
            return await self._update(t.planned_standard_cost, mapping["id"], {"unit_cost": values["unit_cost"]})
        return await self._insert(t.planned_standard_cost, {"cost_version_id": version_id, **dict(values)})

    async def approve_planned_standards(self, version_id: str, *, item_ids: Sequence[str] | None = None) -> int:
        statement = (
            update(t.planned_standard_cost)
            .where(
                t.planned_standard_cost.c.tenant_id == self.tenant_id,
                t.planned_standard_cost.c.cost_version_id == UUID(str(version_id)),
                t.planned_standard_cost.c.is_approved.is_(False),
            )
            .values(is_approved=True, approved_at=datetime.now(UTC))
        )
        if item_ids:
            statement = statement.where(
                t.planned_standard_cost.c.item_id.in_([UUID(str(item)) for item in item_ids])
            )
        result = await self.session.execute(statement)
        return int(getattr(result, "rowcount", 0) or 0)

    async def list_standard_costs(self, *, item_id: str | None = None, cost_category_id: str | None = None, as_of: date | None = None) -> list[dict[str, Any]]:
        conditions = []
        if _filter_present(item_id):
            conditions.append(t.standard_cost.c.item_id == UUID(str(item_id)))
        if _filter_present(cost_category_id):
            conditions.append(t.standard_cost.c.cost_category_id == UUID(str(cost_category_id)))
        if as_of is not None:
            conditions.append(t.standard_cost.c.effective_from <= as_of)
            conditions.append((t.standard_cost.c.effective_to.is_(None)) | (t.standard_cost.c.effective_to >= as_of))
        return await self._select(t.standard_cost, *conditions)

    async def create_standard_cost(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._insert(t.standard_cost, values)

    async def update_standard_cost(self, standard_cost_id: str | UUID, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._update(t.standard_cost, standard_cost_id, values)

    async def close_standard_cost_window(self, standard_cost_id: str | UUID, *, effective_to: date, effective_from: date | None = None) -> dict[str, Any]:
        """End an existing standard-cost window before a superseding version takes effect (M-24)."""
        values: dict[str, Any] = {"effective_to": effective_to}
        if effective_from is not None:
            values["effective_from"] = effective_from
        return await self._update(t.standard_cost, standard_cost_id, values)

    # ------------------------------------------------------------------ rollups -------------
    async def create_rollup_run(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._insert(t.cost_rollup_run, values)

    async def list_rollup_runs(self, *, status: str | None = None, cost_version_id: str | None = None) -> list[dict[str, Any]]:
        conditions = []
        if status is not None:
            conditions.append(t.cost_rollup_run.c.status == status.upper())
        if _filter_present(cost_version_id):
            conditions.append(t.cost_rollup_run.c.cost_version_id == UUID(str(cost_version_id)))
        return await self._select(t.cost_rollup_run, *conditions)

    async def get_rollup_run(self, run_id: str) -> dict[str, Any] | None:
        return await self._get(t.cost_rollup_run, run_id)

    async def update_rollup_run(self, run_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._update(t.cost_rollup_run, run_id, values)

    async def list_rollup_lines(self, run_id: str, *, item_id: str | None = None, cost_category_id: str | None = None, bom_level: int | None = None) -> list[dict[str, Any]]:
        conditions = [t.cost_rollup_line.c.cost_rollup_run_id == UUID(str(run_id))]
        if _filter_present(item_id):
            conditions.append(t.cost_rollup_line.c.item_id == UUID(str(item_id)))
        if _filter_present(cost_category_id):
            conditions.append(t.cost_rollup_line.c.cost_category_id == UUID(str(cost_category_id)))
        if bom_level is not None:
            conditions.append(t.cost_rollup_line.c.bom_level == bom_level)
        return await self._select(t.cost_rollup_line, *conditions)

    async def insert_rollup_lines(self, run_id: str, lines: Sequence[Mapping[str, Any]]) -> int:
        for line in lines:
            await self._insert(t.cost_rollup_line, {"cost_rollup_run_id": run_id, **dict(line)})
        return len(lines)

    # ---------------------------------------------------------------- revaluations ----------
    async def create_revaluation(self, values: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        document = await self._insert(t.cost_revaluation, values)
        for line in lines:
            await self._insert(t.cost_revaluation_line, {"cost_revaluation_id": document["id"], **dict(line)})
        return await self.get_revaluation(document["id"]) or document

    async def list_revaluations(self, *, status: str | None = None) -> list[dict[str, Any]]:
        conditions = []
        if status is not None:
            conditions.append(t.cost_revaluation.c.status == status.upper())
        return await self._select(t.cost_revaluation, *conditions)

    async def get_revaluation(self, revaluation_id: str) -> dict[str, Any] | None:
        document = await self._get(t.cost_revaluation, revaluation_id)
        if document is not None:
            document["lines"] = await self._select(
                t.cost_revaluation_line,
                t.cost_revaluation_line.c.cost_revaluation_id == UUID(str(revaluation_id)),
            )
        return document

    async def update_revaluation(self, revaluation_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._update(t.cost_revaluation, revaluation_id, values)

    async def stamp_revaluation_lines(self, revaluation_id: str, transaction_id: str | UUID) -> int:
        """Link revaluation lines to the T-24 inventory transaction that posted their value."""
        result = await self.session.execute(
            update(t.cost_revaluation_line)
            .where(
                t.cost_revaluation_line.c.tenant_id == self.tenant_id,
                t.cost_revaluation_line.c.cost_revaluation_id == UUID(str(revaluation_id)),
            )
            .values(inventory_transaction_id=UUID(str(transaction_id)))
        )
        return int(getattr(result, "rowcount", 0) or 0)

    # ---------------------------------------------------------------- landed cost ------------
    async def create_landed_cost(self, values: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        document = await self._insert(t.landed_cost, values)
        for line in lines:
            await self._insert(t.landed_cost_line, {"landed_cost_id": document["id"], **dict(line)})
        return await self.get_landed_cost(document["id"]) or document

    async def list_landed_costs(self, *, status: str | None = None) -> list[dict[str, Any]]:
        conditions = []
        if status is not None:
            conditions.append(t.landed_cost.c.status == status.upper())
        return await self._select(t.landed_cost, *conditions)

    async def get_landed_cost(self, landed_cost_id: str) -> dict[str, Any] | None:
        document = await self._get(t.landed_cost, landed_cost_id)
        if document is not None:
            document["lines"] = await self._select(
                t.landed_cost_line, t.landed_cost_line.c.landed_cost_id == UUID(str(landed_cost_id))
            )
            document["allocations"] = await self._select(
                t.landed_cost_allocation,
                t.landed_cost_allocation.c.landed_cost_id == UUID(str(landed_cost_id)),
            )
        return document

    async def update_landed_cost(self, landed_cost_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._update(t.landed_cost, landed_cost_id, values)

    async def insert_allocations(self, allocations: Sequence[Mapping[str, Any]]) -> int:
        for allocation in allocations:
            await self._insert(t.landed_cost_allocation, dict(allocation))
        return len(allocations)

    async def list_allocations(self, landed_cost_id: str, *, line_id: str | None = None) -> list[dict[str, Any]]:
        conditions = [t.landed_cost_allocation.c.landed_cost_id == UUID(str(landed_cost_id))]
        if _filter_present(line_id):
            conditions.append(t.landed_cost_allocation.c.landed_cost_line_id == UUID(str(line_id)))
        return await self._select(t.landed_cost_allocation, *conditions)

    # ------------------------------------------------------------- ELC templates -------------
    async def list_elc_templates(self) -> list[dict[str, Any]]:
        return await self._select(t.estimated_landed_cost_template)

    async def get_elc_template(self, template_id: str) -> dict[str, Any] | None:
        template = await self._get(t.estimated_landed_cost_template, template_id)
        if template is not None:
            template["lines"] = await self._select(
                t.estimated_landed_cost_template_line,
                t.estimated_landed_cost_template_line.c.template_id == UUID(str(template_id)),
            )
        return template

    async def create_elc_template(self, values: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        template = await self._insert(t.estimated_landed_cost_template, values)
        for line in lines:
            await self._insert(t.estimated_landed_cost_template_line, {"template_id": template["id"], **dict(line)})
        return await self.get_elc_template(template["id"]) or template

    async def update_elc_template(
        self,
        template_id: str,
        values: Mapping[str, Any],
        lines: Sequence[Mapping[str, Any]] | None = None,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        await self._update(t.estimated_landed_cost_template, template_id, values, expected_version=expected_version)
        if lines is not None:
            await self.session.execute(
                delete(t.estimated_landed_cost_template_line).where(
                    t.estimated_landed_cost_template_line.c.tenant_id == self.tenant_id,
                    t.estimated_landed_cost_template_line.c.template_id == UUID(str(template_id)),
                )
            )
            for line in lines:
                await self._insert(
                    t.estimated_landed_cost_template_line, {"template_id": template_id, **dict(line)}
                )
        return await self.get_elc_template(template_id) or {}

    # ------------------------------------------------------------- COGS adjustment -----------
    async def create_cogs_adjustment(self, values: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        document = await self._insert(t.cogs_adjustment, values)
        for line in lines:
            await self._insert(t.cogs_adjustment_line, {"cogs_adjustment_id": document["id"], **dict(line)})
        return await self.get_cogs_adjustment(document["id"]) or document

    async def list_cogs_adjustments(self, *, status: str | None = None) -> list[dict[str, Any]]:
        conditions = []
        if status is not None:
            conditions.append(t.cogs_adjustment.c.status == status.upper())
        return await self._select(t.cogs_adjustment, *conditions)

    async def get_cogs_adjustment(self, adjustment_id: str) -> dict[str, Any] | None:
        document = await self._get(t.cogs_adjustment, adjustment_id)
        if document is not None:
            document["lines"] = await self._select(
                t.cogs_adjustment_line,
                t.cogs_adjustment_line.c.cogs_adjustment_id == UUID(str(adjustment_id)),
            )
        return document

    async def update_cogs_adjustment(self, adjustment_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._update(t.cogs_adjustment, adjustment_id, values)

    # ------------------------------------------------------------------ variances ------------
    async def list_variances(
        self,
        *,
        variance_type: str | None = None,
        item_id: str | None = None,
        fiscal_period_id: str | None = None,
        work_order_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        conditions = []
        if variance_type is not None:
            conditions.append(t.cost_variance.c.variance_type == variance_type)
        for column, value in (
            (t.cost_variance.c.item_id, item_id),
            (t.cost_variance.c.fiscal_period_id, fiscal_period_id),
            (t.cost_variance.c.work_order_id, work_order_id),
        ):
            if _filter_present(value):
                conditions.append(column == UUID(str(value)))
        if status is not None:
            conditions.append(t.cost_variance.c.status == status.upper())
        items = await self._select(t.cost_variance, *conditions, limit=max(1, min(limit, 500)))
        total = _q(sum((Decimal(item["amount_base"]) for item in items), Decimal("0")))
        return {"items": items, "totals": {"amount_base": format(total, "f"), "count": len(items)}}

    async def create_variance(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._insert(t.cost_variance, values)

    async def update_variance(self, variance_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._update(t.cost_variance, variance_id, values)

    # ------------------------------------------------------------- costing groups -------------
    async def list_groups(self, *, active: bool | None = None) -> list[dict[str, Any]]:
        conditions = []
        if active is not None:
            conditions.append(t.location_costing_group.c.is_active.is_(active))
        groups = await self._select(t.location_costing_group, *conditions)
        for group in groups:
            group["members"] = await self._select(
                t.location_costing_group_member,
                t.location_costing_group_member.c.location_costing_group_id == UUID(str(group["id"])),
            )
        return groups

    async def get_group(self, group_id: str) -> dict[str, Any] | None:
        group = await self._get(t.location_costing_group, group_id)
        if group is not None:
            group["members"] = await self._select(
                t.location_costing_group_member,
                t.location_costing_group_member.c.location_costing_group_id == UUID(str(group_id)),
            )
        return group

    async def create_group(self, values: Mapping[str, Any], member_location_ids: Sequence[str]) -> dict[str, Any]:
        group = await self._insert(t.location_costing_group, values)
        for location_id in member_location_ids:
            await self._insert(
                t.location_costing_group_member,
                {"location_costing_group_id": group["id"], "location_id": location_id},
            )
        return await self.get_group(group["id"]) or group

    async def update_group(
        self, group_id: str, values: Mapping[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        return await self._update(t.location_costing_group, group_id, values, expected_version=expected_version)

    async def add_group_member(self, group_id: str, location_id: str) -> dict[str, Any]:
        await self._insert(t.location_costing_group_member, {"location_costing_group_id": group_id, "location_id": location_id})
        return await self.get_group(group_id) or {}

    async def remove_group_member(self, group_id: str, location_id: str) -> dict[str, Any]:
        await self.session.execute(
            delete(t.location_costing_group_member).where(
                t.location_costing_group_member.c.tenant_id == self.tenant_id,
                t.location_costing_group_member.c.location_costing_group_id == UUID(str(group_id)),
                t.location_costing_group_member.c.location_id == UUID(str(location_id)),
            )
        )
        return await self.get_group(group_id) or {}

    async def group_for_location(self, location_id: str | UUID) -> dict[str, Any] | None:
        """Resolve the active location-costing group for a location (D-07 / M-20).

        NetSuite assigns costing groups to **locations**, never to items; a location is a member of at
        most one group (``uq_group_member_location``). The item's method decides whether the group is
        used (a GROUP_AVERAGE item at a location with no group falls back to Average).
        """
        group = t.location_costing_group
        member = t.location_costing_group_member
        statement = (
            select(group)
            .join(
                member,
                (member.c.tenant_id == group.c.tenant_id)
                & (member.c.location_costing_group_id == group.c.id),
            )
            .where(
                group.c.tenant_id == self.tenant_id,
                member.c.location_id == UUID(str(location_id)),
                group.c.is_active.is_(True),
            )
            .limit(1)
        )
        mapping = (await self.session.execute(statement)).mappings().first()
        return _row(dict(mapping)) if mapping is not None else None

    async def list_group_member_location_ids(self, group_id: str | UUID) -> list[UUID]:
        rows = await self._select(
            t.location_costing_group_member,
            t.location_costing_group_member.c.location_costing_group_id == UUID(str(group_id)),
        )
        return [UUID(str(row["location_id"])) for row in rows]

    async def list_group_average_balances(
        self, *, item_id: str | None = None, group_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Read the group-average projection **derived from canonical ``item_cost``** (D-07 / P4-1).

        The group-average cost object is the ``(item, location_costing_group)`` ``item_cost`` row
        (``location_id IS NULL``); its qty/value are the group totals and ``avg_cost = value / qty``.
        There is no separate group-average balance store (NetSuite Group Average Costing keeps one
        average cost per item across the group locations; ``group_average_balance`` was removed by
        migration ``0041_group_average_consolidation``).
        """
        conditions = [
            t.item_cost.c.costing_method == "GROUP_AVERAGE",
            t.item_cost.c.location_id.is_(None),
            t.item_cost.c.location_costing_group_id.is_not(None),
        ]
        if _filter_present(item_id):
            conditions.append(t.item_cost.c.item_id == UUID(str(item_id)))
        if _filter_present(group_id):
            conditions.append(t.item_cost.c.location_costing_group_id == UUID(str(group_id)))
        rows = await self._select(t.item_cost, *conditions)
        items: list[dict[str, Any]] = []
        for row in rows:
            qty = _q(row["qty_on_hand"])
            value = _q(row["value_base"])
            avg = _q(value / qty) if qty > 0 else _q(row["avg_cost"])
            status = {"UNDERWATER": "UNDERWATER", "PENDING_RECALC": "BALANCING"}.get(row["status"], "CURRENT")
            items.append(
                {
                    "item_id": row["item_id"],
                    "location_costing_group_id": row["location_costing_group_id"],
                    "qty_on_hand": row["qty_on_hand"],
                    "value_base": row["value_base"],
                    "avg_cost": format(avg, "f"),
                    "last_cost_ledger_seq": row["last_cost_ledger_seq"],
                    "status": status,
                }
            )
        return items

    async def lock_cost_version_activation(self) -> None:
        """Serialise cost-version activations per tenant (one ACTIVE version even under concurrency)."""
        from sqlalchemy import text as sa_text

        await self.session.execute(
            sa_text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"cost-version-activate:{self.tenant_id}"},
        )

    async def lock_active_versions(self) -> list[dict[str, Any]]:
        """Lock the tenant's ACTIVE cost versions (M-24 supersede runs under this lock)."""
        statement = (
            select(t.cost_version)
            .where(t.cost_version.c.tenant_id == self.tenant_id, t.cost_version.c.status == "ACTIVE")
            .with_for_update()
        )
        result = await self.session.execute(statement)
        return [_row(dict(mapping)) for mapping in result.mappings().all()]

    async def resolve_inventory_status_id(self, *, item_id: str | UUID | None = None, location_id: str | UUID | None = None) -> UUID | None:
        """Pick a real inventory status for a value-only T-24/T-25 line.

        Prefer the status of the largest ON_HAND balance at (item, location) so a revaluation is
        attributed to the position it revalues; fall back to the tenant's default status.
        """
        from sqlalchemy import text as sa_text

        if item_id is not None and location_id is not None:
            status_row = (
                await self.session.execute(
                    sa_text(
                        "SELECT inventory_status_id FROM inventory_ledger.inventory_balance "
                        "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :loc "
                        "AND qty_class = 'ON_HAND' AND qty_on_hand > 0 "
                        "ORDER BY qty_on_hand DESC, inventory_status_id LIMIT 1"
                    ),
                    {"tenant": self.tenant_id, "item": UUID(str(item_id)), "loc": UUID(str(location_id))},
                )
            ).first()
            if status_row is not None:
                return UUID(str(status_row[0]))
        row = (
            await self.session.execute(
                sa_text(
                    "SELECT id FROM traceability.inventory_status "
                    "WHERE tenant_id = :tenant AND is_active AND is_default AND NOT is_consigned "
                    "ORDER BY created_at, id LIMIT 1"
                ),
                {"tenant": self.tenant_id},
            )
        ).first()
        return UUID(str(row[0])) if row is not None else None

    async def cost_object_on_hand(self, *, item_id: str | UUID, location_id: str | UUID) -> Decimal:
        """On-hand qty of the effective cost object for (item, location) — used to guard T-24 posting.

        Mirrors the adapter's D-07 resolution: a GROUP_AVERAGE item at a grouped location uses the
        canonical group cost object (location NULL); an ungrouped location or any other method uses
        the location cost object.
        """
        from sqlalchemy import text as sa_text

        method = (
            await self.session.execute(
                sa_text(
                    "SELECT costing_method FROM item_master.item_inventory "
                    "WHERE tenant_id = :tenant AND item_id = :item"
                ),
                {"tenant": self.tenant_id, "item": UUID(str(item_id))},
            )
        ).scalar_one_or_none()
        method = str(method or "AVERAGE").upper()
        item_uuid, loc_uuid = UUID(str(item_id)), UUID(str(location_id))
        group_id: UUID | None = None
        if method == "GROUP_AVERAGE":
            group = await self.group_for_location(loc_uuid)
            group_id = UUID(str(group["id"])) if group is not None else None
        if method == "GROUP_AVERAGE" and group_id is not None:
            conditions = [
                t.item_cost.c.item_id == item_uuid,
                t.item_cost.c.location_id.is_(None),
                t.item_cost.c.location_costing_group_id == group_id,
            ]
        else:
            conditions = [
                t.item_cost.c.item_id == item_uuid,
                t.item_cost.c.location_id == loc_uuid,
                t.item_cost.c.location_costing_group_id.is_(None),
            ]
        rows = [
            row
            for row in await self._select(t.item_cost, *conditions)
            if not row.get("lot_id") and not row.get("serial_id")
        ]
        return sum((Decimal(str(row["qty_on_hand"])) for row in rows), Decimal("0"))

    async def resolve_location_for_item_cost(self, item_cost_id: str | UUID) -> UUID | None:
        """Location a value-only COGS adjustment should reference for a cost object line."""
        row = await self._get(t.item_cost, item_cost_id)
        if row is None:
            return None
        if row.get("location_id"):
            return UUID(str(row["location_id"]))
        if row.get("location_costing_group_id"):
            members = await self.list_group_member_location_ids(row["location_costing_group_id"])
            if members:
                return sorted(members, key=str)[0]
        return None

    # ------------------------------------------------------------------ writes (posting) ----
    async def load_state(self, item_cost_id: str) -> tuple[ItemCostState, list[LayerState]]:
        return await self.item_cost_state(item_cost_id)

    async def persist_value_result(
        self,
        *,
        item_cost_id: str,
        transaction_id: str | None,
        inventory_transaction_line_id: str | None,
        result: ValueResult,
        effective_date: date,
        fiscal_period_id: str | None = None,
        period_shifted: bool = False,
        reversal_of_transaction_id: str | None = None,
        reversal_of_line_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist one valuation result inside the caller's transaction (FS-04 step 13).

        Layer state is persisted from ``ValueResult.new_layers`` (the engine's final state): newly
        created layers are inserted with that final state, and existing layers touched by a
        CONSUME/REVALUE/CLOSE action are updated to it. ``cost_layer_consumption`` is append-only:
        one row per CONSUME action with a per-layer monotonic ``consumption_seq`` and a link to the
        movement's single aggregate cost ledger entry (INV-17): the negative OUT/ADJUST/TRANSFER
        entry for layered outbounds, or the single positive IN rollover entry that the FIFO/LIFO
        worksheet averaging consumes all old layers into.
        """

        item_cost_row = await self._get(t.item_cost, item_cost_id)
        if item_cost_row is None:
            raise CostingNotFound("item cost not found", code="ITEM_COST_NOT_FOUND")
        method = str(item_cost_row["costing_method"])
        entry_seq_result = await self.session.execute(
            select(func.coalesce(func.max(t.cost_ledger_entry.c.entry_seq), 0)).where(
                t.cost_ledger_entry.c.tenant_id == self.tenant_id
            )
        )
        entry_seq = int(entry_seq_result.scalar_one()) + 1
        new_layers_by_id = {layer.layer_id: layer for layer in result.new_layers}
        layer_ids: dict[str, str] = {}
        # 1. Create new layers first (using their final state when the engine supplied it) so cost
        #    entries and consumption rows can reference the persisted ids.
        for action in result.layer_actions:
            if action.action != "CREATE":
                continue
            layer = new_layers_by_id.get(action.layer_id)
            derived = layer.derived_from_layer_id if layer is not None else action.derived_from_layer_id
            values = {
                "item_cost_id": item_cost_id,
                "layer_seq": layer.layer_seq if layer is not None else action.layer_seq,
                "layer_date": (layer.layer_date if layer is not None else action.layer_date) or effective_date,
                "qty_original": layer.qty_original if layer is not None else action.qty,
                "qty_remaining": layer.qty_remaining if layer is not None else action.qty,
                "unit_cost": layer.unit_cost if layer is not None else action.unit_cost,
                "value_remaining": layer.value_remaining if layer is not None else action.value,
                "status": layer.status if layer is not None else "OPEN",
                "estimated": layer.estimated if layer is not None else action.estimated,
                "derived_from_layer_id": layer_ids.get(derived, derived) if derived is not None else None,
            }
            row = await self._insert(t.cost_layer, values)
            # CostEntryDraft.layer_id is the engine's in-memory UUID; the database assigns the
            # persisted layer id. Entries must reference the persisted id or fk_entry_layer fails.
            layer_ids[action.layer_id] = row["id"]

        # 2. Update existing layers touched by a layer action to their final state. Untouched layers
        #    are not rewritten; created layers were already inserted with their final state.
        touched_layer_ids: list[str] = []
        for action in result.layer_actions:
            if action.action in {"CONSUME", "REVALUE", "CLOSE"} and action.layer_id not in touched_layer_ids:
                touched_layer_ids.append(action.layer_id)
        for layer_id in touched_layer_ids:
            if layer_id in layer_ids:
                continue
            layer = new_layers_by_id.get(layer_id)
            if layer is None:
                raise CostingValidationError(
                    "valuation result is missing final state for a touched layer",
                    details={"layer_id": layer_id, "item_cost_id": item_cost_id},
                )
            updated = await self.session.execute(
                update(t.cost_layer)
                .where(
                    t.cost_layer.c.tenant_id == self.tenant_id,
                    t.cost_layer.c.id == UUID(str(layer_ids.get(layer_id, layer_id))),
                )
                .values(
                    qty_remaining=layer.qty_remaining,
                    value_remaining=layer.value_remaining,
                    unit_cost=layer.unit_cost,
                    status=layer.status,
                    version=t.cost_layer.c.version + 1,
                )
                .returning(t.cost_layer.c.id)
            )
            if updated.first() is None:
                raise CostingValidationError(
                    "layer to update does not exist for the cost object",
                    details={"layer_id": layer_id, "item_cost_id": item_cost_id},
                )

        # 3. Append the cost ledger entries.
        entries: list[dict[str, Any]] = []
        for draft in result.cost_entries:
            row = await self._insert(
                t.cost_ledger_entry,
                {
                    "entry_seq": entry_seq,
                    "inventory_transaction_id": transaction_id,
                    "inventory_transaction_line_id": inventory_transaction_line_id,
                    "item_cost_id": item_cost_id,
                    "movement_type": draft.movement_type,
                    "qty_delta": draft.qty_delta,
                    "unit_cost": draft.unit_cost,
                    "value_delta": draft.value_delta,
                    "costing_method": method,
                    "layer_id": layer_ids.get(draft.layer_id, draft.layer_id) if draft.layer_id is not None else None,
                    "estimated": draft.estimated,
                    "rounding_residual": draft.rounding_residual,
                    "effective_date": effective_date,
                    "fiscal_period_id": fiscal_period_id,
                    "period_shifted": bool(period_shifted),
                },
            )
            entries.append(row)
            entry_seq += 1

        # 3b. Standard purchase-price variance (FS-05 §5.4 / T-01): every PPV VARIANCE cost entry
        # persists a cost_variance fact (OPEN on receipt). A reversal (T-02) reverses the VARIANCE
        # cost entry and CLOSES the original OPEN fact rather than creating a second fact, mirroring
        # the landed-cost absorption-variance reversal convention.
        variance_entries = [
            (index, draft)
            for index, draft in enumerate(result.cost_entries)
            if draft.movement_type == "VARIANCE"
            and draft.variance_type == "PURCHASE_PRICE"
            and draft.value_delta != 0
        ]
        if variance_entries:
            account_ref = next(
                (intent.account_ref for intent in result.gl_intents if intent.posting_rule_id == "BILLVAR"),
                "PURCHASE_PRICE",
            )
            for index, draft in variance_entries:
                if reversal_of_transaction_id is None:
                    await self._insert(
                        t.cost_variance,
                        {
                            "variance_type": "PURCHASE_PRICE",
                            "item_id": UUID(str(item_cost_row["item_id"])),
                            "inventory_transaction_id": UUID(str(transaction_id)) if transaction_id else None,
                            "inventory_transaction_line_id": (
                                UUID(str(inventory_transaction_line_id)) if inventory_transaction_line_id else None
                            ),
                            "amount_base": draft.value_delta,
                            "account_ref": account_ref,
                            "fiscal_period_id": UUID(str(fiscal_period_id)) if fiscal_period_id else None,
                            "status": "OPEN",
                            "detail": {
                                "status": "OPEN",
                                "posting_type": "T-01",
                                "source": "STANDARD_RECEIPT_PPV",
                                "variance_unit_cost": format(draft.unit_cost, "f"),
                                "variance_amount": format(draft.value_delta, "f"),
                            },
                        },
                    )
                    continue
                conditions = [
                    t.cost_variance.c.tenant_id == self.tenant_id,
                    t.cost_variance.c.variance_type == "PURCHASE_PRICE",
                    t.cost_variance.c.status == "OPEN",
                ]
                if reversal_of_line_id:
                    conditions.append(
                        t.cost_variance.c.inventory_transaction_line_id == UUID(str(reversal_of_line_id))
                    )
                else:
                    conditions.append(
                        t.cost_variance.c.inventory_transaction_id == UUID(str(reversal_of_transaction_id))
                    )
                original_rows = (
                    await self.session.execute(select(t.cost_variance).where(*conditions))
                ).mappings().all()
                detail_patch = {
                    "status": "CLOSED",
                    "processed_at": datetime.now(UTC).isoformat(),
                    "reversal_transaction_id": str(transaction_id) if transaction_id else None,
                    "reversal_cost_entry_id": str(entries[index]["id"]),
                    "reversal_amount": format(draft.value_delta, "f"),
                }
                if not original_rows:
                    await self._insert(
                        t.cost_variance,
                        {
                            "variance_type": "PURCHASE_PRICE",
                            "item_id": UUID(str(item_cost_row["item_id"])),
                            "inventory_transaction_id": UUID(str(transaction_id)) if transaction_id else None,
                            "inventory_transaction_line_id": (
                                UUID(str(inventory_transaction_line_id)) if inventory_transaction_line_id else None
                            ),
                            "amount_base": draft.value_delta,
                            "account_ref": account_ref,
                            "fiscal_period_id": UUID(str(fiscal_period_id)) if fiscal_period_id else None,
                            "status": "CLOSED",
                            "detail": detail_patch,
                        },
                    )
                    continue
                for original in original_rows:
                    detail = dict(original.get("detail") or {})
                    detail.update(detail_patch)
                    await self._update(t.cost_variance, original["id"], {"status": "CLOSED", "detail": detail})

        # 4. Append the layer consumption trail (never update/delete), one row per CONSUME action,
        #    linked to the aggregate outbound cost entry. ``consumption_seq`` is the next per-layer
        #    sequence (independent of the layer's own ``layer_seq``).
        consume_actions = [action for action in result.layer_actions if action.action == "CONSUME"]
        if consume_actions:
            if inventory_transaction_line_id is None:
                raise CostingValidationError("layer consumption requires an inventory transaction line")
            outbound_entry_ids = [
                entries[index]["id"]
                for index, draft in enumerate(result.cost_entries)
                if draft.qty_delta < 0 and draft.movement_type in {"OUT", "ADJUST", "TRANSFER"}
            ]
            single_draft = result.cost_entries[0] if len(result.cost_entries) == 1 else None
            if len(outbound_entry_ids) == 1:
                consumption_entry_id = outbound_entry_ids[0]
            elif (
                single_draft is not None
                and single_draft.movement_type == "IN"
                and single_draft.qty_delta > 0
            ):
                # FIFO/LIFO worksheet averaging rollover when the target is above current on-hand:
                # all old layers are consumed and one aggregate positive IN entry carries the net
                # delta. Normal layered outbounds still require exactly one negative entry.
                consumption_entry_id = entries[0]["id"]
            else:
                raise CostingValidationError(
                    "a layered outbound must persist exactly one negative-quantity cost entry (INV-17)",
                    details={"outbound_entry_count": len(outbound_entry_ids)},
                )
            next_seq_by_layer: dict[str, int] = {}
            for action in consume_actions:
                db_layer_id = str(layer_ids.get(action.layer_id, action.layer_id))
                if db_layer_id not in next_seq_by_layer:
                    current_max = await self.session.execute(
                        select(func.coalesce(func.max(t.cost_layer_consumption.c.consumption_seq), 0)).where(
                            t.cost_layer_consumption.c.tenant_id == self.tenant_id,
                            t.cost_layer_consumption.c.cost_layer_id == UUID(db_layer_id),
                        )
                    )
                    next_seq_by_layer[db_layer_id] = int(current_max.scalar_one()) + 1
                consumption_seq = next_seq_by_layer[db_layer_id]
                next_seq_by_layer[db_layer_id] = consumption_seq + 1
                await self._insert(
                    t.cost_layer_consumption,
                    {
                        "cost_layer_id": db_layer_id,
                        "consuming_transaction_line_id": inventory_transaction_line_id,
                        "qty": action.qty,
                        "value": action.value,
                        "consumption_seq": consumption_seq,
                        "cost_ledger_entry_id": consumption_entry_id,
                    },
                )

        if result.new_state is not None:
            await self.session.execute(
                update(t.item_cost)
                .where(t.item_cost.c.tenant_id == self.tenant_id, t.item_cost.c.id == UUID(str(item_cost_id)))
                .values(
                    qty_on_hand=result.new_state.qty_on_hand,
                    value_base=result.new_state.value_base,
                    avg_cost=result.new_state.avg_cost,
                    last_purchase_price=result.new_state.last_purchase_price,
                    status=result.new_state.status,
                    cost_provisional=result.new_state.cost_provisional,
                    last_cost_ledger_seq=entry_seq - 1,
                    version=t.item_cost.c.version + 1,
                )
            )
        for event in result.events:
            await emit_outbox(
                self.session,
                event_type=event.event_type,
                tenant_id=str(self.tenant_id),
                aggregate_type=event.aggregate_type,
                aggregate_id=event.aggregate_id,
                payload=dict(event.payload),
                aggregate_version=event.aggregate_version,
            )
        return {"entries": entries, "entry_count": len(entries), "last_entry_seq": entry_seq - 1}

    async def persist_reversal(self, *, item_cost_id: str, transaction_id: str, result: ValueResult, effective_date: date) -> dict[str, Any]:
        return await self.persist_value_result(
            item_cost_id=item_cost_id,
            transaction_id=transaction_id,
            inventory_transaction_line_id=None,
            result=result,
            effective_date=effective_date,
        )


# Convenience alias used by the contract documentation/FS-04 adapter.
CostingWriter = CostingRepository


__all__ = ["CostingRepository", "CostingWriter"]
