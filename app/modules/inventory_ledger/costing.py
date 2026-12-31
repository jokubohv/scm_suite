"""FS-04 ↔ FS-05 costing adapter (optional injection at the posting engine boundary).

The ledger calls the synchronous, pure ``CostingPort`` inside its own posting transaction and persists
the returned artefacts through FS-05's ``CostingWriter`` (same session, no commits). Costing writes stay
in ``costing.*``; the ledger never writes FS-05 tables directly. If the FS-05 modules are unavailable the
adapter is simply not constructed (ledger posting remains functional with command-supplied values).

Phase 3 (D-07 / R-02)
---------------------
* **Group average** — the item's method is ``GROUP_AVERAGE``; the *location* decides the costing group
  (``location_costing_group_member``). A location that belongs to an active group values group-average
  items on the canonical **group-level cost object** ``(item, group)`` (``item_cost.location_id IS NULL``)
  so total group value / total group qty is the one average cost shared by every location in the group.
  A location with no group falls back to the item's Average cost (DM-COST-08). IN_TRANSIT legs are held
  at a location-scoped staging cost object and therefore excluded from the group average unless the
  group flag or tenant preference ``costing.group_average.include_in_transit`` enables it.
* **Value documents** — ``record_value_document`` is called by ``LedgerService.post`` after the
  transaction/lines exist for value-only postings (T-19/T-24/T-25/T-26/T-27/T-28). It writes the
  ``cost_ledger_entry`` (and item_cost/layer effect) for the same transaction, so a value document is
  never POSTED without a real transaction and cost effect. It is idempotent per transaction line.

Transfers carry cost: for a paired transfer/fulfilment/receipt movement inside one transaction the
outbound leg's unit cost is remembered and used for the inbound leg (so T-09/T-10/T-11/T-29/T-30 and
ownership moves are value-neutral instead of re-estimating at last purchase price). The exact
outbound consumed value is carried alongside the weighted-average unit cost so a non-exact
multi-layer transfer/reversal does not re-derive ``q12(qty x unit_cost)`` and drift by 5e-12.
Review 20 residual: the outbound leg's ``estimated`` flag is remembered too and propagated to the
paired inbound leg (``ValueMovement.exact_inbound_estimated``), so the destination cost entry and
layer are marked ``estimated=true`` when the source cost was estimated.

Reversal scope (narrow): **reversal inbound legs** (``raw_type == "REVERSAL"``, qty > 0) carry the
exact reversed value but never set ``exact_inbound_estimated`` (scope: paired TRANSFER inbound only),
so they stay ``estimated=false``. This does not mean every reversal posting is non-estimated: an OUT
reversal leg that consumes an estimated layer (for example reversing a T-09 whose destination layer
inherited ``estimated=true`` from an estimated source outbound) is still marked ``estimated=true`` by
the engine's existing consumed-estimated-layer rule, so the reversal line/entry is estimated and the
ledger header ``cost_estimated`` (OR of its lines) is ``true``. Normal known-cost transfers, their
reversals and value-only postings stay ``false``.

Worksheets: a T-08 ``WORKSHEET`` movement on a FIFO/LIFO cost object sets the engine's
``worksheet_average_layers`` flag (NetSuite parity: worksheet cost is averaged and costing history
is lost); every other movement keeps normal layer costing.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory_ledger.finance_intents import (
    is_suppressed,
    resolve_gl_profile,
)

MOVEMENT_TYPE_MAP = {
    "RECEIPT": "IN", "VENDOR_RETURN": "OUT", "ADJUSTMENT": "ADJUST", "WORKSHEET": "ADJUST",
    "TRANSFER": "TRANSFER", "TO_FULFILLMENT": "TRANSFER", "TO_RECEIPT": "TRANSFER",
    "FULFILLMENT": "OUT", "RETURN": "IN", "KIT_FULFILLMENT": "OUT", "ASSEMBLY_BUILD": "IN",
    "ASSEMBLY_UNBUILD": "OUT", "WIP_ISSUE": "OUT", "WIP_COMPLETION": "IN", "COUNT_VARIANCE": "ADJUST",
    "CONSIGNED_RECEIPT": "IN", "CONSIGNED_OWNERSHIP": "TRANSFER", "CONSIGNED_ADJUST": "ADJUST",
    "STANDARD_REVALUATION": "REVALUE", "COGS_ADJUST": "COGS_ADJUST", "LANDED_COST": "LANDED",
    "LANDED_COST_EST": "LANDED", "DROP_SHIP": "OUT", "BIN_TRANSFER": "TRANSFER",
    "STATUS_CHANGE": "TRANSFER", "COST_ONLY": "VARIANCE", "REVALUATION": "REVALUE",
    "VARIANCE": "VARIANCE", "BOOTSTRAP_DISTRIBUTION": "IN", "REVERSAL": "ADJUST",
    "WIP_CLOSE": "COGS_ADJUST",
}

#: Ledger posting types handled by :meth:`LedgerCostingAdapter.record_value_document` and the
#: valuation movement applied for each. ``affects_inventory`` is explicit because a value-only ledger
#: line carries qty 0 and the engine cannot infer whether the value capitalises into inventory.
VALUE_DOCUMENT_MOVEMENTS: dict[str, tuple[str, bool]] = {
    # T-24 standard revaluation: revalue on-hand inventory value (and layers for layer methods).
    "T-24": ("REVALUE", False),
    # T-25 COGS true-up: value-only COGS adjustment, no inventory-state change.
    "T-25": ("COGS_ADJUST", False),
    # T-26 actual / T-27 estimated landed cost: capitalise into inventory value.
    "T-26": ("LANDED", False),
    "T-27": ("LANDED", False),
    # T-19 WIP close: value-only reclass/true-up entry; the item_cost state is owned by the
    # manufacturing workstream's WIP valuation, so the entry is recorded without mutating it here.
    "T-19": ("COGS_ADJUST", False),
    # T-28 drop-ship: COGS value only, never on-hand.
    "T-28": ("VARIANCE", False),
}


def _intent_dict(intent: Any) -> dict[str, Any]:
    """Serialize an engine ``GLIntent`` for in-posting finance-intent persistence."""
    return {
        "posting_rule_id": intent.posting_rule_id,
        "account_ref": intent.account_ref,
        "debit": Decimal(intent.debit),
        "credit": Decimal(intent.credit),
        "qty": Decimal(intent.qty),
        "cost_category_id": intent.cost_category_id,
        "dimensions": dict(intent.dimensions or {}),
    }


class LedgerCostingAdapter:
    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID | str) -> None:
        from app.contracts.costing import CostingPort
        from app.modules.costing.repository import CostingRepository
        from app.modules.costing.service import CostingService

        self.session = session
        self.tenant_id = uuid.UUID(str(tenant_id))
        self.port = CostingPort()
        self.repository = CostingRepository(session, tenant_id)
        self._costing_service = CostingService(session, tenant_id)
        self._settings: Any = None
        #: Paired transfer legs inside one posting transaction: (txn, item, lot, serial) ->
        #: (weighted-average unit cost, exact consumed value, estimated flag) of the preceding
        #: outbound leg. Cleared as the inbound leg consumes it.
        self._transfer_units: dict[tuple[str, str, str, str], tuple[Decimal, Decimal, bool]] = {}

    async def settings(self):
        if self._settings is None:
            self._settings = await self._costing_service.settings()
        return self._settings

    async def _cost_method(self, item_id: uuid.UUID) -> str:
        result = await self.session.execute(
            text("SELECT costing_method FROM item_master.item_inventory WHERE tenant_id = :tenant AND item_id = :item"),
            {"tenant": self.tenant_id, "item": item_id},
        )
        value = result.scalar_one_or_none()
        return str(value or "AVERAGE").upper()

    async def _include_in_transit(self, group: dict[str, Any]) -> bool:
        """D-07: in-transit value counts toward group average only when explicitly enabled."""
        if bool(group.get("include_in_transit_value")):
            return True
        try:
            settings = await self.settings()
        except Exception:  # noqa: BLE001 - default policy is exclusion
            return False
        return bool(getattr(settings, "group_average_include_in_transit", False))

    async def _cost_object(
        self,
        *,
        item_id: uuid.UUID,
        location_id: uuid.UUID | None,
        lot_id: uuid.UUID | None,
        serial_id: uuid.UUID | None,
        costing_method: str | None = None,
        qty_class: str | None = None,
    ):
        from app.modules.costing.engine import CostObject, group_fallback_method

        item_method = str(costing_method or await self._cost_method(item_id)).upper()
        group: dict[str, Any] | None = None
        object_location_id = str(location_id) if location_id else None
        group_id: str | None = None
        method = item_method
        if item_method == "GROUP_AVERAGE":
            group = (
                await self.repository.group_for_location(location_id) if location_id is not None else None
            )
            method = group_fallback_method(costing_method=item_method, location_in_group=group is not None)
            if group is not None and method == "GROUP_AVERAGE":
                group_id = str(group["id"])
                include_transit = await self._include_in_transit(group)
                transit_leg = str(qty_class or "ON_HAND").upper() == "IN_TRANSIT"
                if transit_leg and not include_transit:
                    # Excluded from the group average: stage the in-transit qty/value at a
                    # location-scoped cost object inside the group until it is received.
                    object_location_id = str(location_id) if location_id else None
                else:
                    # Canonical group-average cost object: (item, group), location is NULL.
                    object_location_id = None
            # No group: fall back to Average at location grain (method already set to AVERAGE).
        item_cost = await self.repository.get_or_create_item_cost(
            item_id=str(item_id),
            costing_method=method,
            location_id=object_location_id,
            location_costing_group_id=group_id,
            lot_id=str(lot_id) if lot_id else None,
            serial_id=str(serial_id) if serial_id else None,
        )
        item_cost_id = str(item_cost["id"])
        state, layers = await self.repository.item_cost_state(item_cost_id)
        ctx = CostObject(
            item_id=str(item_id),
            costing_method=method,
            location_id=object_location_id,
            location_costing_group_id=group_id,
            lot_id=str(lot_id) if lot_id else None,
            serial_id=str(serial_id) if serial_id else None,
            item_cost_id=item_cost_id,
        )
        return ctx, state, layers, item_cost_id

    async def assert_line_postable(
        self,
        *,
        item_id: uuid.UUID,
        location_id: uuid.UUID,
        transaction_date: date,
        lot_id: uuid.UUID | None = None,
        serial_id: uuid.UUID | None = None,
        qty_class: str | None = None,
    ) -> None:
        ctx, state, _layers, _item_cost_id = await self._cost_object(
            item_id=item_id, location_id=location_id, lot_id=lot_id, serial_id=serial_id, qty_class=qty_class
        )
        self.port.assert_postable(ctx, state, await self.settings(), as_of=transaction_date)

    async def value_line(
        self,
        *,
        item_id: uuid.UUID,
        location_id: uuid.UUID,
        qty: Decimal,
        movement_type: str,
        transaction_date: date,
        transaction_id: uuid.UUID,
        line_id: uuid.UUID,
        lot_id: uuid.UUID | None = None,
        serial_id: uuid.UUID | None = None,
        unit_cost: Decimal | None = None,
        value_delta: Decimal | None = None,
        reason: str | None = None,
        qty_class: str | None = None,
        fiscal_period_id: uuid.UUID | str | None = None,
        period_shifted: bool = False,
        reversal_of_transaction_id: uuid.UUID | str | None = None,
        reversal_of_line_id: uuid.UUID | str | None = None,
        posting_type: str | None = None,
        ownership: str | None = None,
        original_movement_type: str | None = None,
    ) -> dict[str, Any]:
        from app.modules.costing.engine import ValueMovement, assert_group_worksheet_allowed, q12

        raw_type = str(movement_type).upper()
        # F2/F7: resolve the canonical posting rule + opaque account refs for this posting line
        # (FS-04 §5.18) and hand them to the engine on the ValueMovement so ``result.gl_intents``
        # is already the canonical, balanced instruction set persisted in the posting transaction.
        profile = resolve_gl_profile(
            posting_type=posting_type,
            movement_type=raw_type,
            ownership=ownership,
            qty=qty,
            qty_class=qty_class,
            reversal_of_movement_type=original_movement_type,
        )
        # F2 T-10/T-11: only the ON_HAND leg emits the XFROUT/XFRIN reclassification; the paired
        # IN_TRANSIT leg is still valued by costing but emits no finance instruction (emit_gl=False
        # in the engine), so the posting nets Dr IN_TRANSIT/Cr ASSET (T-10) or Dr ASSET/Cr
        # IN_TRANSIT (T-11) once and engine instruction count still equals persisted rows.
        is_transit_leg_suppressed = (
            str(posting_type or "").strip().upper() in {"T-10", "T-11"}
            and str(qty_class or "").strip().upper() == "IN_TRANSIT"
        )
        gl_override: dict[str, Any] = {
            "posting_rule_id": (profile.posting_rule_id or "") if profile else "",
            "asset_account_ref": profile.asset_account_ref if profile else "ASSET",
            "offset_account_ref": profile.offset_account_ref if profile else "",
            "variance_account_ref": profile.variance_account_ref if profile else "VARIANCE",
            "emit_gl": not is_transit_leg_suppressed,
        }
        mapped_type = MOVEMENT_TYPE_MAP.get(raw_type)
        if mapped_type is None:
            mapped_type = "IN" if qty >= 0 else "OUT"
        if mapped_type in {"IN", "OUT"}:
            # Some posting paths use one source movement label for both legs (e.g. distribution uses
            # BOOTSTRAP_DISTRIBUTION for the unallocated -qty leg and the destination +qty leg). The
            # costing engine keys IN/OUT off the quantity sign, so normalise the mapped direction.
            mapped_type = "IN" if qty > 0 else "OUT"

        if raw_type == "WORKSHEET":
            # DM-COST-09 / NetSuite: Group Average items cannot use Inventory Adjustment Worksheets.
            item_method = await self._cost_method(item_id)
            if item_method == "GROUP_AVERAGE":
                assert_group_worksheet_allowed(costing_method=item_method, operation="WORKSHEET")

        ctx, state, layers, item_cost_id = await self._cost_object(
            item_id=item_id, location_id=location_id, lot_id=lot_id, serial_id=serial_id, qty_class=qty_class
        )
        settings = await self.settings()
        self.port.assert_postable(ctx, state, settings, as_of=transaction_date)
        # BUG-009: STANDARD-cost objects value every movement from the active standard-cost window
        # as of the transaction date; the ledger adapter must resolve it (the engine never reads
        # costing tables itself). F1 edge: a T-02 REVERSAL must instead use the *current* ACTIVE
        # standard (the carrying value after any T-24 revaluation), because the original receipt
        # date may lie inside a now-SUPERSEDED standard window.
        standard_unit_cost: Decimal | None = None
        is_standard = str(ctx.costing_method).upper() == "STANDARD"
        if is_standard:
            if raw_type == "REVERSAL":
                standard_unit_cost = await self._current_active_standard_cost(item_id)
            if standard_unit_cost is None:
                standard_unit_cost = await self._active_standard_cost(item_id, transaction_date)

        # Paired transfer legs: value the inbound leg at the outbound leg's cost (value conservation).
        transfer_key = (
            str(transaction_id), str(item_id), str(lot_id or ""), str(serial_id or ""),
        )
        exact_inbound_value: Decimal | None = None
        exact_inbound_estimated = False
        exact_outbound_value: Decimal | None = None
        actual_unit_cost: Decimal | None = None
        variance_override: Decimal | None = None
        reversal_layer_ids: tuple[str, ...] = ()
        if is_standard and raw_type == "RECEIPT" and mapped_type == "IN" and qty > 0 and unit_cost is not None:
            # BUG-009/F2: pass the actual receipt cost so the engine records PURCHASE_PRICE PPV
            # (actual - active standard) x qty while inventory is valued at standard.
            actual_unit_cost = q12(unit_cost)
        if raw_type == "REVERSAL" and qty < 0 and (reversal_of_line_id or reversal_of_transaction_id):
            # BUG-007 / T-02 value_reverse: replay the original receipt cost. The original line's
            # cost ledger entries identify the exact inbound value and any layers to restore.
            original_entries = await self._original_cost_entries(
                reversal_of_transaction_id=reversal_of_transaction_id,
                reversal_of_line_id=reversal_of_line_id,
                item_id=item_id,
                location_id=location_id,
                lot_id=lot_id,
                serial_id=serial_id,
            )
            if original_entries:
                inbound_value = sum(
                    (q12(entry["value_delta"]) for entry in original_entries if str(entry["movement_type"]) == "IN"),
                    Decimal("0"),
                )
                original_ppv = sum(
                    (
                        q12(entry["value_delta"])
                        for entry in original_entries
                        if str(entry["movement_type"]) == "VARIANCE"
                    ),
                    Decimal("0"),
                )
                if is_standard:
                    # F1: a STANDARD reversal is valued by the engine at the current standard
                    # (including any T-24 revaluation), so only the PPV variance is replayed here.
                    if original_ppv != 0:
                        variance_override = q12(-original_ppv)
                else:
                    if inbound_value > 0:
                        exact_outbound_value = q12(inbound_value)
                    elif value_delta is not None:
                        exact_outbound_value = q12(abs(value_delta))
                layer_ids: list[str] = []
                for entry in original_entries:
                    layer_id = entry.get("layer_id")
                    if layer_id is not None and str(layer_id) not in layer_ids:
                        layer_ids.append(str(layer_id))
                reversal_layer_ids = tuple(layer_ids)
            elif value_delta is not None and not is_standard:
                exact_outbound_value = q12(abs(value_delta))
        if mapped_type == "TRANSFER":
            if qty > 0 and unit_cost is None:
                paired = self._transfer_units.pop(transfer_key, None)
                if paired is not None:
                    unit_cost, exact_inbound_value, exact_inbound_estimated = paired
        if raw_type == "REVERSAL" and qty > 0 and value_delta is not None:
            # Review 19 M1: restore the exact reversed outbound value instead of value = q12(qty x
            # rounded unit_cost) (a non-exact weighted average drifted by 5e-12). Normal physical
            # inbound receipts deliberately do not honour arbitrary value_delta here.
            # Reversal inbound legs intentionally keep their prior estimated behavior: exact value
            # only, never exact_inbound_estimated propagation (scope: paired TRANSFER inbound only).
            # A reversal OUT leg consuming an estimated layer is still marked estimated by the
            # engine's existing layer-estimated rule (handled inside the costing engine, not here).
            exact_inbound_value = q12(abs(value_delta))
            unit_cost = q12(exact_inbound_value / qty)
        if mapped_type in {"REVALUE", "LANDED", "VARIANCE", "COGS_ADJUST"}:
            if value_delta is None:
                value_delta = Decimal("0")
            movement = ValueMovement(
                item_id=str(item_id), qty_delta=Decimal("0"), movement_type=mapped_type,
                transaction_date=transaction_date, location_id=str(location_id),
                lot_id=str(lot_id) if lot_id else None, serial_id=str(serial_id) if serial_id else None,
                source_line_id=str(line_id), value_delta=value_delta, unit_cost=unit_cost,
                affects_inventory=False, reason=reason,
                **gl_override,
            )
        else:
            movement = ValueMovement(
                item_id=str(item_id), qty_delta=qty, movement_type=mapped_type,
                transaction_date=transaction_date, location_id=str(location_id),
                lot_id=str(lot_id) if lot_id else None, serial_id=str(serial_id) if serial_id else None,
                source_line_id=str(line_id), unit_cost=unit_cost, value_delta=value_delta,
                standard_unit_cost=standard_unit_cost,
                actual_unit_cost=actual_unit_cost,
                exact_inbound_value=exact_inbound_value,
                exact_inbound_estimated=exact_inbound_estimated,
                exact_outbound_value=exact_outbound_value,
                reversal_layer_ids=reversal_layer_ids,
                variance_override=variance_override,
                worksheet_average_layers=(
                    raw_type == "WORKSHEET" and ctx.costing_method in {"FIFO", "LIFO"}
                ),
                affects_inventory=True, reason=reason,
                **gl_override,
            )
        result = self.port.value_movement(movement, ctx, state, layers, settings)
        persisted = await self.repository.persist_value_result(
            item_cost_id=item_cost_id, transaction_id=str(transaction_id),
            inventory_transaction_line_id=str(line_id), result=result, effective_date=transaction_date,
            fiscal_period_id=str(fiscal_period_id) if fiscal_period_id else None,
            period_shifted=bool(period_shifted),
            reversal_of_transaction_id=(
                str(reversal_of_transaction_id) if reversal_of_transaction_id is not None else None
            ),
            reversal_of_line_id=str(reversal_of_line_id) if reversal_of_line_id is not None else None,
        )
        if mapped_type == "TRANSFER" and qty < 0 and result.unit_cost > 0:
            self._transfer_units[transfer_key] = (
                Decimal(str(result.unit_cost)),
                abs(Decimal(str(result.value_delta))),
                bool(result.estimated),
            )
        gl_intents = (
            [] if is_suppressed(profile) else [_intent_dict(intent) for intent in result.gl_intents]
        )
        return {
            "unit_cost": result.unit_cost,
            "value_delta": result.value_delta,
            "persisted": persisted,
            "estimated": result.estimated,
            "gl_intents": gl_intents,
        }

    async def _current_active_standard_cost(self, item_id: uuid.UUID) -> Decimal | None:
        """Sum the latest ACTIVE cost version's standard costs, ignoring as-of windows.

        Used for STANDARD-cost REVERSALs: an item's carrying value after T-24 is
        ``qty × current active standard`` regardless of which historical window the original
        transaction date falls in. The latest ACTIVE version (by ``effective_from``) wins and
        its cost categories are summed.
        """
        result = await self.session.execute(
            text(
                "SELECT sc.cost_version_id, sc.unit_cost, sc.effective_from, cv.status "
                "FROM costing.standard_cost sc "
                "JOIN costing.cost_version cv "
                "  ON cv.tenant_id = sc.tenant_id AND cv.id = sc.cost_version_id "
                "WHERE sc.tenant_id = :tenant AND sc.item_id = :item "
                "  AND upper(cv.status) = 'ACTIVE' "
                "ORDER BY sc.effective_from DESC, sc.created_at DESC"
            ),
            {"tenant": self.tenant_id, "item": item_id},
        )
        rows = [dict(row) for row in result.mappings().all()]
        if not rows:
            return None
        version_id = rows[0]["cost_version_id"]
        total = sum(
            (Decimal(str(row["unit_cost"])) for row in rows if row["cost_version_id"] == version_id),
            Decimal("0"),
        )
        return total

    async def _active_standard_cost(self, item_id: uuid.UUID, as_of: date) -> Decimal | None:
        """Sum the effective standard costs of the active (or latest effective) cost version."""
        result = await self.session.execute(
            text(
                "SELECT sc.cost_version_id, sc.unit_cost, sc.effective_from, cv.status "
                "FROM costing.standard_cost sc "
                "JOIN costing.cost_version cv "
                "  ON cv.tenant_id = sc.tenant_id AND cv.id = sc.cost_version_id "
                "WHERE sc.tenant_id = :tenant AND sc.item_id = :item "
                "  AND sc.effective_from <= :as_of "
                "  AND (sc.effective_to IS NULL OR sc.effective_to >= :as_of) "
                "ORDER BY sc.effective_from DESC, sc.created_at DESC"
            ),
            {"tenant": self.tenant_id, "item": item_id, "as_of": as_of},
        )
        rows = [dict(row) for row in result.mappings().all()]
        if not rows:
            # Backdated postings: activation stamps standard_cost.effective_from = activation day
            # even when the version's effective_from is earlier, so fall back to the current ACTIVE
            # version's standard rows when no window covers the transaction date.
            fallback = await self.session.execute(
                text(
                    "SELECT sc.cost_version_id, sc.unit_cost, sc.effective_from, cv.status "
                    "FROM costing.standard_cost sc "
                    "JOIN costing.cost_version cv "
                    "  ON cv.tenant_id = sc.tenant_id AND cv.id = sc.cost_version_id "
                    "WHERE sc.tenant_id = :tenant AND sc.item_id = :item "
                    "  AND upper(cv.status) = 'ACTIVE' "
                    "ORDER BY sc.effective_from DESC, sc.created_at DESC"
                ),
                {"tenant": self.tenant_id, "item": item_id},
            )
            rows = [dict(row) for row in fallback.mappings().all()]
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

    async def _original_cost_entries(
        self,
        *,
        reversal_of_transaction_id: uuid.UUID | str | None,
        reversal_of_line_id: uuid.UUID | str | None,
        item_id: uuid.UUID,
        location_id: uuid.UUID,
        lot_id: uuid.UUID | None,
        serial_id: uuid.UUID | None,
    ) -> list[dict[str, Any]]:
        """Cost entries of the reversed line (T-02 ``value_reverse(original)`` replay)."""
        if reversal_of_line_id is not None:
            result = await self.session.execute(
                text(
                    "SELECT movement_type, qty_delta, unit_cost, value_delta, layer_id "
                    "FROM costing.cost_ledger_entry "
                    "WHERE tenant_id = :tenant AND inventory_transaction_line_id = :line "
                    "ORDER BY entry_seq"
                ),
                {"tenant": self.tenant_id, "line": uuid.UUID(str(reversal_of_line_id))},
            )
            rows = [dict(row) for row in result.mappings().all()]
            if rows:
                return rows
        # Fallback when only the original transaction id is known (e.g. generic PostingPort T-02):
        # match the original line by item/location/lot/serial.
        if reversal_of_transaction_id is None:
            return []
        result = await self.session.execute(
            text(
                "SELECT e.movement_type, e.qty_delta, e.unit_cost, e.value_delta, e.layer_id "
                "FROM costing.cost_ledger_entry e "
                "JOIN inventory_ledger.inventory_transaction_line l "
                "  ON l.tenant_id = e.tenant_id AND l.id = e.inventory_transaction_line_id "
                "WHERE e.tenant_id = :tenant AND l.inventory_transaction_id = :txn "
                "  AND l.item_id = :item AND l.location_id = :location "
                "  AND l.lot_id IS NOT DISTINCT FROM :lot AND l.serial_id IS NOT DISTINCT FROM :serial "
                "ORDER BY e.entry_seq"
            ),
            {
                "tenant": self.tenant_id,
                "txn": uuid.UUID(str(reversal_of_transaction_id)),
                "item": item_id,
                "location": location_id,
                "lot": lot_id,
                "serial": serial_id,
            },
        )
        return [dict(row) for row in result.mappings().all()]

    # ------------------------------------------------------------------ value documents -------
    async def record_value_document(
        self,
        *,
        transaction_id: uuid.UUID | str,
        posting_type: str,
        transaction_date: date | None = None,
        source_doc_type: str | None = None,
        source_doc_id: Any = None,
        movements: Any = None,
    ) -> dict[str, Any]:
        """Record the costing effect of a **value-only** ledger transaction (R-02 / D-07).

        Called by ``LedgerService.post`` after the transaction and its lines exist (same session,
        same transaction). For each value-only line of T-19/T-24/T-25/T-26/T-27/T-28 this writes the
        ``cost_ledger_entry`` (and item_cost/layer effect) through the pure engine, so one value
        document ⇒ one real inventory transaction ⇒ one cost ledger entry with no orphan POSTED state.
        Idempotent per transaction line: re-entry skips lines that already have an entry.
        """
        from app.modules.costing.engine import ValueMovement
        from app.modules.costing.errors import CostingConflict

        txn_uuid = uuid.UUID(str(transaction_id))
        posting = str(posting_type).upper()
        if posting not in VALUE_DOCUMENT_MOVEMENTS:
            return {"recorded": 0, "skipped": True, "reason": "posting type has no inventory cost effect"}

        txn = (
            await self.session.execute(
                text(
                    "SELECT id, transaction_type, transaction_date, source_doc_type, source_doc_id, fiscal_period_id, "
                    "period_shifted "
                    "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant AND id = :id"
                ),
                {"tenant": self.tenant_id, "id": txn_uuid},
            )
        ).mappings().first()
        if txn is None:
            raise ValueError(f"inventory transaction {txn_uuid} not found for costing")
        effective_date = transaction_date or txn["transaction_date"]
        if not isinstance(effective_date, date):
            effective_date = date.fromisoformat(str(effective_date))

        lines = (
            await self.session.execute(
                text(
                    "SELECT id, line_number, item_id, location_id, inventory_status_id, qty_class, "
                    "qty_base, value_base, movement_type, lot_id, serial_id, ownership "
                    "FROM inventory_ledger.inventory_transaction_line "
                    "WHERE tenant_id = :tenant AND inventory_transaction_id = :txn ORDER BY line_number, id"
                ),
                {"tenant": self.tenant_id, "txn": txn_uuid},
            )
        ).mappings().all()
        if not lines:
            raise ValueError(f"inventory transaction {txn_uuid} has no lines to cost")

        already = {
            str(row[0])
            for row in (
                await self.session.execute(
                    text(
                        "SELECT inventory_transaction_line_id FROM costing.cost_ledger_entry "
                        "WHERE tenant_id = :tenant AND inventory_transaction_id = :txn "
                        "AND inventory_transaction_line_id IS NOT NULL"
                    ),
                    {"tenant": self.tenant_id, "txn": txn_uuid},
                )
            ).all()
        }

        movement_kind, affects_inventory = VALUE_DOCUMENT_MOVEMENTS[posting]
        recorded: list[dict[str, Any]] = []
        skipped: list[str] = []
        settings = await self.settings()
        profile = resolve_gl_profile(
            posting_type=posting,
            movement_type=movement_kind,
            ownership="OWNED",
        )
        gl_override: dict[str, Any] = {
            "posting_rule_id": (profile.posting_rule_id or "") if profile else "",
            "asset_account_ref": profile.asset_account_ref if profile else "ASSET",
            "offset_account_ref": profile.offset_account_ref if profile else "",
            "variance_account_ref": profile.variance_account_ref if profile else "VARIANCE",
        }
        for line in lines:
            line_id = str(line["id"])
            if line_id in already:
                skipped.append(line_id)
                continue
            value_delta = Decimal(str(line["value_base"]))
            if value_delta == 0:
                skipped.append(line_id)
                continue
            location_id = line["location_id"]
            if location_id is None:
                raise ValueError(f"value-only {posting} line {line['line_number']} has no location_id")
            ctx, state, layers, item_cost_id = await self._cost_object(
                item_id=line["item_id"],
                location_id=location_id,
                lot_id=line["lot_id"],
                serial_id=line["serial_id"],
                qty_class=line["qty_class"],
            )
            self.port.assert_postable(ctx, state, settings, as_of=effective_date)
            line_kind = movement_kind
            line_affects_inventory = affects_inventory
            if movement_kind in {"REVALUE", "LANDED"} and state.qty_on_hand <= 0:
                if value_delta > 0:
                    raise CostingConflict(
                        f"{movement_kind.lower()} cannot be applied to a cost object with no on-hand quantity",
                        code="REVALUATION_NO_ON_HAND" if movement_kind == "REVALUE" else "LANDED_COST_NO_ON_HAND",
                        details={"item_id": str(line["item_id"]), "location_id": str(location_id)},
                    )
                # Negative value with no on-hand is the reversal of an earlier capitalisation whose
                # value already left inventory through a physical reversal at current average cost.
                # Record it as a COGS-only cost entry instead of driving item_cost value negative at
                # qty 0 (which DM-COST-01 forbids); the inventory value reconciliation stays zero.
                line_kind = "COGS_ADJUST"
                line_affects_inventory = False
            movement = ValueMovement(
                item_id=str(line["item_id"]),
                qty_delta=Decimal("0"),
                movement_type=line_kind,
                transaction_date=effective_date,
                location_id=str(location_id),
                lot_id=str(line["lot_id"]) if line["lot_id"] else None,
                serial_id=str(line["serial_id"]) if line["serial_id"] else None,
                source_line_id=line_id,
                value_delta=value_delta,
                affects_inventory=line_affects_inventory,
                reason=f"{posting} {txn['source_doc_type'] or ''}".strip(),
                **gl_override,
            )
            result = self.port.value_movement(movement, ctx, state, layers, settings)
            persisted = await self.repository.persist_value_result(
                item_cost_id=item_cost_id,
                transaction_id=str(txn_uuid),
                inventory_transaction_line_id=line_id,
                result=result,
                effective_date=effective_date,
                fiscal_period_id=(
                    str(txn["fiscal_period_id"]) if txn.get("fiscal_period_id") else None
                ),
                period_shifted=bool(txn.get("period_shifted", False)),
            )
            recorded.append(
                {
                    "line_id": line_id,
                    "item_cost_id": item_cost_id,
                    "value_delta": format(Decimal(str(result.value_delta)), "f"),
                    "entries": persisted.get("entry_count", 0),
                    "gl_intents": (
                        []
                        if is_suppressed(profile)
                        else [_intent_dict(intent) for intent in result.gl_intents]
                    ),
                }
            )
        return {
            "posting_type": posting,
            "transaction_id": str(txn_uuid),
            "recorded": len(recorded),
            "skipped": len(skipped),
            "items": recorded,
            "source_doc_type": txn["source_doc_type"] or source_doc_type,
            "source_doc_id": str(txn["source_doc_id"] or source_doc_id) if (txn["source_doc_id"] or source_doc_id) else None,
        }


__all__ = ["LedgerCostingAdapter", "VALUE_DOCUMENT_MOVEMENTS", "MOVEMENT_TYPE_MAP"]
