"""Read-side helpers of the ``costing.engine@1.0.0`` contract (FS-05 reads for dependants).

Dependants (e.g. FS-09 costed BOM inquiry) must not import ``app.modules.costing`` directly; they
call these typed functions from the costing contract package instead. Values come from the
published costing read models: the active ``standard_cost`` window (summed across cost categories
for the active cost version) or the current ``item_cost`` rows (on-hand-weighted ``value_base /
qty_on_hand``). The helpers never mutate costing state.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CONTRACT_VERSION = "1.0.0"


async def resolve_item_unit_costs(
    session: AsyncSession,
    tenant_id: UUID | str,
    item_ids: list[str] | tuple[str, ...],
    *,
    as_of: date,
) -> dict[str, dict[str, Any]]:
    """Return per-item cost basis ``{item_id: {unit_cost, costing_method, source}}``.

    ``unit_cost`` is a :class:`~decimal.Decimal` (quantized to 12 dp). ``source`` is one of
    ``STANDARD_COST``, ``ITEM_COST`` or ``NONE``. Missing item ids are returned with method
    ``AVERAGE``, zero cost and ``NONE`` so callers can report gaps explicitly.
    """

    tenant = str(UUID(str(tenant_id)))
    ids = [UUID(str(item_id)) for item_id in item_ids]
    if not ids:
        return {}

    method_rows = await session.execute(
        text(
            "SELECT item_id, costing_method FROM item_master.item_inventory "
            "WHERE tenant_id = :tenant AND item_id = ANY(:ids)"
        ),
        {"tenant": tenant, "ids": ids},
    )
    methods = {str(row["item_id"]): str(row["costing_method"] or "AVERAGE").upper() for row in method_rows.mappings()}

    standard_rows = await session.execute(
        text(
            "SELECT sc.item_id, sc.cost_version_id, sc.unit_cost, sc.effective_from, cv.status "
            "FROM costing.standard_cost sc "
            "JOIN costing.cost_version cv ON cv.tenant_id = sc.tenant_id AND cv.id = sc.cost_version_id "
            "WHERE sc.tenant_id = :tenant AND sc.item_id = ANY(:ids) "
            "  AND sc.effective_from <= :as_of "
            "  AND (sc.effective_to IS NULL OR sc.effective_to >= :as_of) "
            "ORDER BY sc.effective_from DESC, sc.created_at DESC"
        ),
        {"tenant": tenant, "ids": ids, "as_of": as_of},
    )
    standards: dict[str, list[dict[str, Any]]] = {}
    for row in standard_rows.mappings():
        standards.setdefault(str(row["item_id"]), []).append(dict(row))

    cost_rows = await session.execute(
        text(
            "SELECT item_id, costing_method, qty_on_hand, value_base, avg_cost, last_purchase_price "
            "FROM costing.item_cost WHERE tenant_id = :tenant AND item_id = ANY(:ids)"
        ),
        {"tenant": tenant, "ids": ids},
    )
    costs: dict[str, list[dict[str, Any]]] = {}
    for row in cost_rows.mappings():
        costs.setdefault(str(row["item_id"]), []).append(dict(row))

    result: dict[str, dict[str, Any]] = {}
    for item_id in (str(value) for value in ids):
        method = methods.get(item_id, "AVERAGE")
        item_costs = costs.get(item_id, [])
        if not methods.get(item_id) and item_costs:
            method = str(item_costs[0].get("costing_method") or "AVERAGE").upper()
        qty = sum((Decimal(str(row["qty_on_hand"] or 0)) for row in item_costs), Decimal("0"))
        value = sum((Decimal(str(row["value_base"] or 0)) for row in item_costs), Decimal("0"))
        weighted = value / qty if qty > 0 else Decimal("0")

        unit_cost = Decimal("0")
        source = "NONE"
        standard = _select_standard(standards.get(item_id, []))
        if method == "STANDARD" and standard is not None:
            unit_cost, source = standard, "STANDARD_COST"
        elif weighted > 0:
            unit_cost, source = weighted, "ITEM_COST"
        elif standard is not None:
            unit_cost, source = standard, "STANDARD_COST"
        else:
            fallback = max(
                (
                    Decimal(str(row.get("avg_cost") or row.get("last_purchase_price") or 0))
                    for row in item_costs
                ),
                default=Decimal("0"),
            )
            if fallback > 0:
                unit_cost, source = fallback, "ITEM_COST"
        result[item_id] = {
            "unit_cost": unit_cost.quantize(Decimal("0.000000000001")),
            "costing_method": method,
            "source": source,
        }
    return result


def _select_standard(rows: list[dict[str, Any]]) -> Decimal | None:
    """Sum the effective standard-cost lines of the active (else latest effective) version."""

    if not rows:
        return None
    active = [row for row in rows if str(row.get("status") or "").upper() == "ACTIVE"]
    chosen_pool = active or rows
    chosen = chosen_pool[0]
    version_id = chosen["cost_version_id"]
    total = sum(
        (Decimal(str(row["unit_cost"])) for row in rows if row["cost_version_id"] == version_id),
        Decimal("0"),
    )
    return total


__all__ = ["CONTRACT_VERSION", "resolve_item_unit_costs"]
