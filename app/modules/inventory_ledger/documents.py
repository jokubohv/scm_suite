"""FS-04 owned commands/documents: commitments, adjustments, worksheets, transfers, transfer orders,
distributions, imports and reason codes (all inside the caller's transaction; no cross-context writes)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core.outbox import emit
from app.core.pagination import PaginationError, clamp_limit, decode_offset_cursor, encode_offset_cursor
from app.modules.inventory_ledger.errors import (
    ApprovalRequesterRequired,
    ApprovalRequestMissing,
    ApprovalRequired,
    ApprovalTerminal,
    IdempotencyKeyRequired,
    InsufficientAvailable,
    InvalidStateTransition,
    StaleVersion,
    TransactionNotFound,
    ValidationFailed,
    WorksheetSnapshotDrift,
    ledger_error,
)
from app.modules.inventory_ledger.service import (
    QTY_ZERO,
    LedgerService,
    _as_date,
    _as_uuid,
    _jsonable,
    quantize,
    utc_now,
)
from app.modules.inventory_ledger.worksheet_approvals import (
    approval_ok_for_worksheet,
    complete_worksheet_request,
    find_linked_request,
    request_status,
    require_actor,
    submit_worksheet_request,
)
from app.modules.inventory_ledger.worksheet_rules import (
    assert_worksheet_line_allowed,
    assert_worksheet_line_limit,
    item_base_uom_id,
    normalise_worksheet_type,
    worksheet_require_approval,
    worksheet_snapshot_tolerance,
)

#: D-02: legacy ``SOURCE``/``DESTINATION`` and NetSuite-style ``EXW``/``DAP`` both map to the
#: canonical incoterm. ``DAP`` (source owns while in transit) is the default; ``EXW`` passes ownership
#: to the destination at shipping.
TRANSIT_OWNERSHIP: dict[str, str] = {
    "SOURCE": "DAP",
    "DAP": "DAP",
    "DESTINATION": "EXW",
    "EXW": "EXW",
}
COMMIT_MODES = ("AVAILABLE", "COMPLETE", "NONE")

#: D-10 import types the ledger import executes: both create + post one real T-07 adjustment per row.
#: The other DB-allowed types are explicitly rejected (never silently turned into generic adjustments).
IMPLEMENTED_IMPORT_TYPES: tuple[str, ...] = ("ADJUSTMENT", "OPENING_BALANCE")
UNSUPPORTED_IMPORT_TYPES: dict[str, str] = {
    "COUNT": "counts are posted through the count workflow (D-05/D-12), not inventory adjustments",
    "ITEM": "item-master imports belong to the item-master domain, not the ledger",
    "PRICE": "price imports belong to the pricing domain, not the ledger",
    "OPENING_SERIAL": "serial-number opening balances belong to the numbered-inventory import, not a generic adjustment",
}


def import_type_error(import_type: Any) -> str | None:
    """Return the explicit rejection reason for an import type (``None`` = supported by the ledger)."""
    normalised = str(import_type or "").strip().upper()
    if normalised in IMPLEMENTED_IMPORT_TYPES:
        return None
    supported = ", ".join(IMPLEMENTED_IMPORT_TYPES)
    if normalised in UNSUPPORTED_IMPORT_TYPES:
        return (
            f"import_type {normalised} is not supported by the inventory-ledger import: "
            f"{UNSUPPORTED_IMPORT_TYPES[normalised]}. Supported types: {supported}"
        )
    return f"import_type {normalised or '<empty>'} is not a supported import type. Supported types: {supported}"


def normalise_incoterm(value: Any) -> str:
    """Return the canonical ``EXW``/``DAP`` incoterm (accepts legacy SOURCE/DESTINATION)."""
    raw = str(value or "DAP").strip().upper()
    try:
        return TRANSIT_OWNERSHIP[raw]
    except KeyError as exc:
        raise ValidationFailed(
            "in_transit_ownership must be EXW or DAP (legacy SOURCE/DESTINATION accepted)"
        ) from exc


def outstanding_qty(qty_committed: Any, qty_fulfilled: Any = 0, released_qty: Any = 0) -> Decimal:
    """D-03 / C-06: outstanding reservation = ``qty_committed - qty_fulfilled - released_qty``."""
    return max(
        Decimal(str(qty_committed)) - Decimal(str(qty_fulfilled)) - Decimal(str(released_qty)), QTY_ZERO
    )


def commitment_status(qty_committed: Any, qty_fulfilled: Any = 0, released_qty: Any = 0) -> str:
    """Derive the commitment state from its quantities.

    No reopen edge: FULFILLED/RELEASED are terminal once the outstanding quantity reaches zero.
    """
    committed = Decimal(str(qty_committed))
    fulfilled = Decimal(str(qty_fulfilled))
    released = Decimal(str(released_qty))
    remaining = committed - fulfilled - released
    if remaining > 0:
        return "PARTIALLY_FULFILLED" if fulfilled > 0 else "ACTIVE"
    if fulfilled >= committed:
        return "FULFILLED"
    return "RELEASED"


def backordered_qty(qty_committed: Any, qty_fulfilled: Any, released_qty: Any, allocated_qty: Any) -> Decimal:
    """Outstanding commitment not covered by an active allocation (D-03); never negative."""
    return max(
        outstanding_qty(qty_committed, qty_fulfilled, released_qty) - Decimal(str(allocated_qty)), QTY_ZERO
    )


class LedgerDocuments:
    def __init__(self, ledger: LedgerService) -> None:
        self.ledger = ledger
        self.session = ledger.session
        self.tenant_id = ledger.tenant_id

    # -- generic helpers ----------------------------------------------------------------------
    async def _one(self, sql: str, **params: Any) -> dict[str, Any] | None:
        return await self.ledger._one(sql, **params)

    async def _all(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return await self.ledger._all(sql, **params)

    async def _exec(self, sql: str, **params: Any):
        return await self.ledger._exec(sql, **params)

    async def _scalar(self, sql: str, **params: Any) -> Any:
        return await self.ledger._scalar(sql, **params)

    async def _emit(self, event_type: str, *, aggregate_id: uuid.UUID | str, payload: Mapping[str, Any]) -> None:
        await emit(
            self.session,
            event_type=event_type,
            tenant_id=str(self.tenant_id),
            aggregate_type="inventory_document",
            aggregate_id=str(aggregate_id),
            payload=_jsonable(dict(payload)),
        )

    # -- derived balance + allocation writer (D-03 / M-10 / G-09 / G-10) -----------------------
    async def _sync_balance_committed(
        self, *, item_id: Any, location_id: Any, status_id: Any, ownership: str
    ) -> Decimal:
        """Derive ``inventory_balance.qty_committed`` from outstanding commitments (D-03).

        ``Σ (qty_committed − qty_fulfilled − released_qty)`` over ACTIVE/PARTIALLY_FULFILLED
        commitments at the (item, location, status, ownership) key. The balance column is never
        independently mutated; every commit/release/fulfil/reallocate path re-derives it here.
        ``inventory_balance.qty_backordered`` is re-derived from the same commitments (the
        ``qty_backordered`` of outstanding rows, i.e. outstanding not covered by an active allocation)
        so the balance/availability projection agrees with the commitment rows (M-08/D-03, review 11
        MAJOR-3); it is not an independently owned placeholder.
        """
        totals = await self._one(
            "SELECT COALESCE(SUM(GREATEST(qty_committed - qty_fulfilled - released_qty, 0)), 0) AS committed, "
            "COALESCE(SUM(qty_backordered), 0) AS backordered "
            "FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id "
            "AND item_id = :item AND location_id = :location AND inventory_status_id = :status "
            "AND ownership = :ownership AND status IN ('ACTIVE','PARTIALLY_FULFILLED')",
            item=item_id,
            location=location_id,
            status=status_id,
            ownership=ownership,
        ) or {"committed": 0, "backordered": 0}
        total = Decimal(str(totals["committed"] or 0))
        backordered = Decimal(str(totals["backordered"] or 0))
        updated = await self._exec(
            """
            UPDATE inventory_ledger.inventory_balance
               SET qty_committed = :total, qty_backordered = :backordered,
                   updated_at = now(), version = version + 1
             WHERE tenant_id = :tenant_id AND item_id = :item AND location_id = :location
               AND inventory_status_id = :status AND ownership = :ownership AND qty_class = 'ON_HAND'
               AND lot_id IS NULL AND serial_id IS NULL
            """,
            item=item_id,
            location=location_id,
            status=status_id,
            ownership=ownership,
            total=total,
            backordered=backordered,
        )
        if not int(getattr(updated, "rowcount", 0) or 0) and total > 0:
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_balance
                    (id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, lot_id, serial_id,
                     qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base, created_at, updated_at, version)
                VALUES (:id, :tenant_id, :item, :location, :status, :ownership, 'ON_HAND', NULL, NULL, 0, :total, 0, :backordered, 0, now(), now(), 1)
                ON CONFLICT ON CONSTRAINT uq_inventory_balance_key
                DO UPDATE SET qty_committed = EXCLUDED.qty_committed,
                              qty_backordered = EXCLUDED.qty_backordered, updated_at = now(),
                              version = inventory_ledger.inventory_balance.version + 1
                """,
                id=uuid.uuid4(),
                item=item_id,
                location=location_id,
                status=status_id,
                ownership=ownership,
                total=total,
                backordered=backordered,
            )
        return total

    async def _active_allocated(self, commitment_id: uuid.UUID) -> Decimal:
        value = await self._scalar(
            "SELECT COALESCE(SUM(qty), 0) FROM inventory_ledger.inventory_commitment_allocation "
            "WHERE tenant_id = :tenant_id AND commitment_id = :id AND released_at IS NULL",
            id=commitment_id,
        )
        return Decimal(str(value or 0))

    async def _free_positions(
        self, *, item_id: Any, location_id: Any, status_id: Any, ownership: str
    ) -> list[dict[str, Any]]:
        """On-hand positions at the key with their unallocated quantity (serial/lot grain first)."""
        rows = await self._all(
            """
            SELECT b.lot_id, b.serial_id, b.qty_on_hand,
                   COALESCE((
                       SELECT SUM(a.qty)
                         FROM inventory_ledger.inventory_commitment_allocation a
                         JOIN inventory_ledger.inventory_commitment c
                           ON c.tenant_id = a.tenant_id AND c.id = a.commitment_id
                        WHERE a.tenant_id = b.tenant_id AND a.released_at IS NULL
                          AND c.status IN ('ACTIVE','PARTIALLY_FULFILLED')
                          AND c.item_id = b.item_id AND c.location_id = b.location_id
                          AND c.inventory_status_id = b.inventory_status_id AND c.ownership = b.ownership
                          AND a.lot_id IS NOT DISTINCT FROM b.lot_id
                          AND a.serial_id IS NOT DISTINCT FROM b.serial_id
                   ), 0) AS allocated
              FROM inventory_ledger.inventory_balance b
             WHERE b.tenant_id = :tenant_id AND b.item_id = :item AND b.location_id = :location
               AND b.inventory_status_id = :status AND b.ownership = :ownership
               AND b.qty_class = 'ON_HAND' AND b.qty_on_hand > 0
             ORDER BY b.serial_id NULLS LAST, b.lot_id NULLS LAST, b.id
            """,
            item=item_id,
            location=location_id,
            status=status_id,
            ownership=ownership,
        )
        positions: list[dict[str, Any]] = []
        for row in rows:
            free = Decimal(str(row["qty_on_hand"])) - Decimal(str(row["allocated"] or 0))
            if free > 0:
                positions.append({"lot_id": row["lot_id"], "serial_id": row["serial_id"], "free": free})
        return positions

    async def _write_allocations(
        self,
        commitment_id: uuid.UUID,
        qty: Decimal,
        *,
        item_id: Any,
        location_id: Any,
        status_id: Any,
        ownership: str,
    ) -> Decimal:
        """G-09 allocation writer: allocate up to ``qty`` against currently free on-hand positions."""
        remaining = quantize(qty)
        allocated_now = QTY_ZERO
        if remaining <= 0:
            return allocated_now
        seq = int(
            await self._scalar(
                "SELECT COALESCE(MAX(allocation_seq), 0) FROM inventory_ledger.inventory_commitment_allocation "
                "WHERE tenant_id = :tenant_id AND commitment_id = :id",
                id=commitment_id,
            )
            or 0
        )
        for position in await self._free_positions(
            item_id=item_id, location_id=location_id, status_id=status_id, ownership=ownership
        ):
            if remaining <= 0:
                break
            take = min(remaining, position["free"])
            if take <= 0:
                continue
            seq += 1
            # bin_id stays NULL: D-06 makes bins picking hints, not availability/cost authority.
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_commitment_allocation
                    (tenant_id, commitment_id, bin_id, lot_id, serial_id, qty, allocation_seq, released_at,
                     created_at, updated_at, version)
                VALUES (:tenant_id, :commitment, NULL, :lot, :serial, :qty, :seq, NULL, now(), now(), 1)
                """,
                commitment=commitment_id,
                lot=position["lot_id"],
                serial=position["serial_id"],
                qty=take,
                seq=seq,
            )
            remaining -= take
            allocated_now += take
        return allocated_now

    async def _release_allocations(
        self,
        commitment_id: uuid.UUID,
        qty: Decimal,
        *,
        serial_ids: Sequence[Any] | None = None,
        strict: bool = True,
    ) -> Decimal:
        """Retire/reduce active allocation rows by ``qty`` (consume, release or reallocate).

        A fully consumed/released row keeps its quantity for audit and gets ``released_at``; a
        partially reduced row shrinks ``qty`` (``qty > 0`` CHECK holds). Serial-specific consumption
        releases allocations for the fulfilled serials first.
        """
        remaining = quantize(qty)
        if remaining <= 0:
            return QTY_ZERO
        rows = await self._all(
            "SELECT allocation_seq, qty, serial_id FROM inventory_ledger.inventory_commitment_allocation "
            "WHERE tenant_id = :tenant_id AND commitment_id = :id AND released_at IS NULL ORDER BY allocation_seq",
            id=commitment_id,
        )
        ordered = list(rows)
        if serial_ids:
            wanted = {str(value) for value in serial_ids}
            preferred = [row for row in rows if row["serial_id"] is not None and str(row["serial_id"]) in wanted]
            rest = [row for row in rows if not (row["serial_id"] is not None and str(row["serial_id"]) in wanted)]
            ordered = preferred + rest
        released_total = QTY_ZERO
        for row in ordered:
            if remaining <= 0:
                break
            row_qty = Decimal(str(row["qty"]))
            if row_qty <= 0:
                continue
            take = min(remaining, row_qty)
            if take >= row_qty:
                await self._exec(
                    "UPDATE inventory_ledger.inventory_commitment_allocation SET released_at = now(), "
                    "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND commitment_id = :id "
                    "AND allocation_seq = :seq AND released_at IS NULL",
                    id=commitment_id,
                    seq=row["allocation_seq"],
                )
            else:
                await self._exec(
                    "UPDATE inventory_ledger.inventory_commitment_allocation SET qty = qty - :take, "
                    "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND commitment_id = :id "
                    "AND allocation_seq = :seq AND released_at IS NULL",
                    id=commitment_id,
                    seq=row["allocation_seq"],
                    take=take,
                )
            remaining -= take
            released_total += take
        if remaining > 0 and strict:
            raise ledger_error(
                f"commitment allocation is short by {remaining}: cannot consume/release {qty}",
                code="INVALID_STATE_TRANSITION",
                http_status=409,
            )
        return released_total

    async def _recompute_commitment(self, commitment_id: uuid.UUID) -> dict[str, Any]:
        """Re-derive status + ``qty_backordered`` from the commitment's quantities and allocations."""
        row = await self._one(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=commitment_id,
        )
        if row is None:
            raise TransactionNotFound("commitment not found")
        allocated = await self._active_allocated(commitment_id)
        backordered = backordered_qty(row["qty_committed"], row["qty_fulfilled"], row["released_qty"], allocated)
        status = commitment_status(row["qty_committed"], row["qty_fulfilled"], row["released_qty"])
        await self._exec(
            "UPDATE inventory_ledger.inventory_commitment SET qty_backordered = :backordered, status = :status, "
            "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=commitment_id,
            backordered=backordered,
            status=status,
        )
        updated = await self._one(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id AND id = :id",
            id=commitment_id,
        )
        return {
            "row": updated,
            "allocated": allocated,
            "backordered": backordered,
            "status": status,
            "outstanding": outstanding_qty(row["qty_committed"], row["qty_fulfilled"], row["released_qty"]),
        }

    # -- commitments --------------------------------------------------------------------------
    async def _commit_response(self, row: Mapping[str, Any]) -> dict[str, Any]:
        allocated = await self._active_allocated(row["id"])
        return {
            "commitment_id": str(row["id"]),
            "status": str(row["status"]),
            "qty_committed": _jsonable(Decimal(str(row["qty_committed"]))),
            "qty_outstanding": _jsonable(
                outstanding_qty(row["qty_committed"], row["qty_fulfilled"], row["released_qty"])
            ),
            "qty_allocated": _jsonable(allocated),
            "qty_backordered": _jsonable(Decimal(str(row["qty_backordered"]))),
        }

    async def commit(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        item_id = _as_uuid(payload.get("item_id"), field="item_id")
        location_id = _as_uuid(payload.get("location_id"), field="location_id")
        status_id = _as_uuid(
            payload.get("inventory_status_id") or await self._default_status_id(), field="inventory_status_id"
        )
        ownership = str(payload.get("ownership") or "OWNED").upper()
        qty = quantize(payload.get("qty"))
        if qty <= 0:
            raise ValidationFailed("qty must be > 0")
        source_type = str(payload.get("source_type") or "OTHER").upper()
        if source_type not in {"SALES_ORDER", "WORK_ORDER", "TRANSFER_ORDER", "OTHER"}:
            # BUG-036: invalid commitment source_type is a client validation error (422), not 500.
            raise ValidationFailed(
                "source_type must be one of SALES_ORDER, WORK_ORDER, TRANSFER_ORDER, OTHER",
                details={"field": "source_type"},
            )
        source_ref = str(payload.get("source_line_ref") or "")
        if not source_ref:
            raise ValidationFailed("source_line_ref is required")
        mode = str(payload.get("commit_mode") or "AVAILABLE").strip().upper()
        if mode not in COMMIT_MODES:
            raise ValidationFailed(f"commit_mode must be one of {list(COMMIT_MODES)}")
        # Replay of an outstanding commitment for the same logical source line (idempotent commit).
        existing = await self._one(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id "
            "AND source_type = :source AND source_line_ref = :ref "
            "AND status IN ('ACTIVE','PARTIALLY_FULFILLED') ORDER BY committed_at DESC LIMIT 1",
            source=source_type,
            ref=source_ref,
        )
        if existing is not None:
            return await self._commit_response(existing)
        status = await self._one(
            "SELECT is_committable FROM traceability.inventory_status WHERE tenant_id = :tenant_id AND id = :id",
            id=status_id,
        )
        if status is not None and not status["is_committable"]:
            raise ledger_error("inventory status is not committable", code="STATUS_NOT_COMMITTABLE", http_status=409)
        if mode == "NONE":
            # NetSuite "Do Not Commit": no reservation row is created (nothing to release later).
            await self._emit(
                "inventory.committed.changed",
                aggregate_id=item_id,
                payload={
                    "commitment_id": None,
                    "item_id": str(item_id),
                    "location_id": str(location_id),
                    "qty_committed": "0",
                    "status": "NOT_COMMITTED",
                },
            )
            return {
                "commitment_id": None,
                "status": "NOT_COMMITTED",
                "qty_committed": "0",
                "qty_outstanding": "0",
                "qty_allocated": "0",
                "qty_backordered": "0",
            }
        available = (
            await self.ledger.availability_summary(
                item_id=str(item_id),
                location_id=str(location_id),
                inventory_status_id=str(status_id),
                ownership=ownership,
            )
        )["available"]
        # D-03 / NetSuite commit choices: AVAILABLE commits only backed stock (the default, and the
        # only mode transfer orders use); COMPLETE commits the full quantity and backorders whatever
        # the on-hand cannot cover.
        if mode == "AVAILABLE" and Decimal(str(available)) < qty:
            raise InsufficientAvailable("insufficient available quantity")
        commitment_id = uuid.uuid4()
        try:
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_commitment
                    (id, tenant_id, source_type, source_line_ref, external_ref, item_id, location_id, inventory_status_id,
                     ownership, qty_committed, qty_fulfilled, qty_backordered, status, priority, required_by_date,
                     committed_at, created_at, updated_at, version)
                VALUES (:id, :tenant_id, :source_type, :source_ref, :external_ref, :item, :location, :status, :ownership,
                        :qty, 0, 0, 'ACTIVE', :priority, :required_by, now(), now(), now(), 1)
                """,
                id=commitment_id,
                source_type=source_type,
                source_ref=source_ref,
                external_ref=payload.get("external_ref"),
                item=item_id,
                location=location_id,
                status=status_id,
                ownership=ownership,
                qty=qty,
                priority=int(payload.get("priority", 100)),
                required_by=_as_date(payload["required_by_date"]) if payload.get("required_by_date") else None,
            )
        except IntegrityError as exc:
            sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None) or getattr(
                getattr(exc, "orig", None), "pgcode", None
            )
            if sqlstate and sqlstate != "23505":
                raise ValidationFailed("commitment values violate a data constraint") from exc
            existing = await self._one(
                "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id AND source_type = :source AND source_line_ref = :ref AND status = 'ACTIVE'",
                source=source_type,
                ref=source_ref,
            )
            if existing is not None:
                return _jsonable(existing)
            raise ledger_error(
                "commitment source already active", code="INVALID_STATE_TRANSITION", http_status=409
            ) from exc
        # G-09: allocate against free on-hand positions (serial/lot grain first); the uncovered
        # remainder of a COMPLETE commit is recorded as backordered by _recompute_commitment.
        await self._write_allocations(
            commitment_id,
            qty,
            item_id=item_id,
            location_id=location_id,
            status_id=status_id,
            ownership=ownership,
        )
        state = await self._recompute_commitment(commitment_id)
        await self._sync_balance_committed(
            item_id=item_id, location_id=location_id, status_id=status_id, ownership=ownership
        )
        await self._emit(
            "inventory.committed.changed",
            aggregate_id=commitment_id,
            payload={
                "commitment_id": str(commitment_id),
                "item_id": str(item_id),
                "location_id": str(location_id),
                "qty_committed": _jsonable(qty),
                "qty_allocated": _jsonable(state["allocated"]),
                "qty_backordered": _jsonable(state["backordered"]),
                "commit_mode": mode,
                "status": state["status"],
            },
        )
        return await self._commit_response(state["row"])

    async def release_commitment(
        self, commitment_id: uuid.UUID | str, *, qty: Any = None, reason: str | None = None
    ) -> dict[str, Any]:
        commitment_uuid = _as_uuid(commitment_id, field="commitment_id")
        commitment = await self._one(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=commitment_uuid,
        )
        if commitment is None:
            raise TransactionNotFound("commitment not found")
        committed = Decimal(str(commitment["qty_committed"]))
        fulfilled = Decimal(str(commitment["qty_fulfilled"]))
        released = Decimal(str(commitment["released_qty"]))
        status = str(commitment["status"])
        outstanding = outstanding_qty(committed, fulfilled, released)
        # Terminal commitments are immutable and never reopened (G-10 / review 06 MAJ-4): a repeated
        # release is an idempotent no-op, not an over-release.
        if status in {"FULFILLED", "RELEASED"}:
            return {
                "commitment_id": str(commitment_uuid),
                "status": status,
                "qty_committed": _jsonable(outstanding),
                "qty_outstanding": _jsonable(outstanding),
                "released_qty": "0",
                "released_total": _jsonable(released),
                "qty_backordered": _jsonable(Decimal(str(commitment["qty_backordered"] or 0))),
                "replayed": True,
            }
        if qty is None:
            release_qty = outstanding
        else:
            release_qty = quantize(qty)
            if release_qty <= 0:
                raise ValidationFailed("release qty must be > 0")
            if release_qty > outstanding:
                raise ValidationFailed(
                    "release quantity exceeds outstanding commitment",
                    details={
                        "commitment_id": str(commitment_uuid),
                        "outstanding": format(outstanding, "f"),
                        "qty": format(release_qty, "f"),
                    },
                )
        if outstanding == 0:
            # Defensive: a fully consumed/released row that still says ACTIVE/PARTIALLY_FULFILLED is
            # re-derived to its terminal state without moving any quantity.
            terminal = commitment_status(committed, fulfilled, released)
            await self._exec(
                "UPDATE inventory_ledger.inventory_commitment SET status = :status, updated_at = now(), "
                "version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
                id=commitment_uuid,
                status=terminal,
            )
            state = await self._recompute_commitment(commitment_uuid)
            await self._sync_balance_committed(
                item_id=commitment["item_id"],
                location_id=commitment["location_id"],
                status_id=commitment["inventory_status_id"],
                ownership=str(commitment["ownership"]),
            )
            return {
                "commitment_id": str(commitment_uuid),
                "status": terminal,
                "qty_committed": "0",
                "qty_outstanding": "0",
                "released_qty": "0",
                "released_total": _jsonable(released),
                "qty_backordered": _jsonable(state["backordered"]),
                "replayed": True,
            }
        # G-10: release only the remaining outstanding qty, and shrink/retire active allocations by
        # the same amount (unallocated backordered qty has nothing to retire).
        await self._release_allocations(commitment_uuid, release_qty, strict=False)
        new_released = released + release_qty
        new_status = commitment_status(committed, fulfilled, new_released)
        await self._exec(
            "UPDATE inventory_ledger.inventory_commitment SET released_qty = :released, status = :status, "
            "released_at = CASE WHEN :status = 'RELEASED' THEN COALESCE(released_at, now()) ELSE released_at END, "
            "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=commitment_uuid,
            released=new_released,
            status=new_status,
        )
        state = await self._recompute_commitment(commitment_uuid)
        await self._sync_balance_committed(
            item_id=commitment["item_id"],
            location_id=commitment["location_id"],
            status_id=commitment["inventory_status_id"],
            ownership=str(commitment["ownership"]),
        )
        remaining = outstanding_qty(committed, fulfilled, new_released)
        await self._emit(
            "inventory.committed.changed",
            aggregate_id=commitment_uuid,
            payload={
                "commitment_id": str(commitment_uuid),
                "qty_committed": _jsonable(remaining),
                "released_qty": _jsonable(release_qty),
                "released_total": _jsonable(new_released),
                "qty_backordered": _jsonable(state["backordered"]),
                "status": new_status,
                "reason": reason,
            },
        )
        return {
            "commitment_id": str(commitment_uuid),
            "status": new_status,
            "qty_committed": _jsonable(remaining),
            "qty_outstanding": _jsonable(remaining),
            "released_qty": _jsonable(release_qty),
            "released_total": _jsonable(new_released),
            "qty_backordered": _jsonable(state["backordered"]),
        }

    async def _consume_commitment_row(
        self,
        row: Mapping[str, Any],
        qty: Decimal,
        *,
        transaction_id: Any = None,
        serial_ids: Sequence[Any] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Consume ``qty`` of a commitment (qty_fulfilled += qty, allocations retired, balance synced)."""
        commitment_uuid = row["id"]
        committed = Decimal(str(row["qty_committed"]))
        fulfilled = Decimal(str(row["qty_fulfilled"]))
        released = Decimal(str(row["released_qty"]))
        status = str(row["status"])
        if status in {"FULFILLED", "RELEASED"}:
            raise InvalidStateTransition(f"commitment is already {status}")
        outstanding = outstanding_qty(committed, fulfilled, released)
        qty = quantize(qty)
        if qty <= 0:
            raise ValidationFailed("fulfil qty must be > 0")
        if qty > outstanding:
            raise ValidationFailed(
                "fulfil quantity exceeds outstanding commitment",
                details={
                    "commitment_id": str(commitment_uuid),
                    "outstanding": format(outstanding, "f"),
                    "qty": format(qty, "f"),
                },
            )
        # Backordered demand may be fulfilled once stock exists. Top the allocation up opportunistically
        # (against whatever free stock is visible now), then consume: allocated units are retired,
        # while any still-unallocated remainder is consumed straight from the backorder. This makes
        # fulfilment independent of whether it runs before the stock posting (post_fulfillment tops up
        # against pre-posting on-hand) or after it (fulfill_commitment after a T-17), and never raises a
        # false "allocation short" 409 when the outstanding commitment + on-hand are sufficient
        # (review 11 MAJOR-1).
        allocated = await self._active_allocated(commitment_uuid)
        if allocated < qty:
            await self._write_allocations(
                commitment_uuid,
                qty - allocated,
                item_id=row["item_id"],
                location_id=row["location_id"],
                status_id=row["inventory_status_id"],
                ownership=str(row["ownership"]),
            )
            allocated = await self._active_allocated(commitment_uuid)
        release_qty = min(qty, allocated)
        if release_qty > 0:
            await self._release_allocations(
                commitment_uuid, release_qty, serial_ids=serial_ids, strict=False
            )
        new_fulfilled = fulfilled + qty
        new_status = commitment_status(committed, new_fulfilled, released)
        await self._exec(
            "UPDATE inventory_ledger.inventory_commitment SET qty_fulfilled = :fulfilled, status = :status, "
            "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=commitment_uuid,
            fulfilled=new_fulfilled,
            status=new_status,
        )
        state = await self._recompute_commitment(commitment_uuid)
        await self._sync_balance_committed(
            item_id=row["item_id"],
            location_id=row["location_id"],
            status_id=row["inventory_status_id"],
            ownership=str(row["ownership"]),
        )
        remaining = outstanding_qty(committed, new_fulfilled, released)
        await self._emit(
            "inventory.committed.changed",
            aggregate_id=commitment_uuid,
            payload={
                "commitment_id": str(commitment_uuid),
                "qty_committed": _jsonable(remaining),
                "qty_fulfilled": _jsonable(new_fulfilled),
                "qty_backordered": _jsonable(state["backordered"]),
                "status": state["status"],
                "transaction_id": str(transaction_id) if transaction_id else None,
                "reason": reason,
            },
        )
        return {
            "commitment_id": str(commitment_uuid),
            "status": state["status"],
            "qty_committed": _jsonable(remaining),
            "qty_outstanding": _jsonable(remaining),
            "qty_fulfilled": _jsonable(new_fulfilled),
            "qty_backordered": _jsonable(state["backordered"]),
            "transaction_id": str(transaction_id) if transaction_id else None,
        }

    async def fulfill_commitment(
        self,
        commitment_id: uuid.UUID | str,
        qty: Any,
        *,
        transaction_id: Any = None,
        serial_ids: Sequence[Any] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Consume a commitment for a caller that already posted the stock movement (e.g. WO issue).

        Idempotent only in the sense that terminal commitments are never reopened; callers that may
        retry must key their own posting first. Does not create a ledger transaction.
        """
        commitment_uuid = _as_uuid(commitment_id, field="commitment_id")
        row = await self._one(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=commitment_uuid,
        )
        if row is None:
            raise TransactionNotFound("commitment not found")
        return await self._consume_commitment_row(
            row, quantize(qty), transaction_id=transaction_id, serial_ids=serial_ids, reason=reason
        )

    async def list_commitments(
        self,
        *,
        item_id: str | None = None,
        location_id: str | None = None,
        source_type: str | None = None,
        source_line_ref: str | None = None,
        status: str | None = None,
        external_ref: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        clauses = ["tenant_id = :tenant_id"]
        cap = clamp_limit(limit)
        try:
            offset = decode_offset_cursor(cursor)
        except PaginationError as exc:
            raise ValidationFailed(str(exc)) from exc
        params: dict[str, Any] = {"limit": cap + 1, "offset": offset}
        for column, value in (("item_id", item_id), ("location_id", location_id)):
            if value:
                clauses.append(f"{column} = :{column}")
                params[column] = _as_uuid(value, field=column)
        if source_type:
            clauses.append("source_type = :source_type")
            params["source_type"] = source_type.upper()
        if source_line_ref:
            clauses.append("source_line_ref = :source_line_ref")
            params["source_line_ref"] = source_line_ref
        if status:
            clauses.append("status = :status")
            params["status"] = status.upper()
        if external_ref:
            clauses.append("external_ref = :external_ref")
            params["external_ref"] = external_ref
        rows = await self._all(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE "
            + " AND ".join(clauses)
            + " ORDER BY priority, required_by_date NULLS LAST, committed_at, id LIMIT :limit OFFSET :offset",
            **params,
        )
        return {
            "items": [_jsonable(row) for row in rows[:cap]],
            "next_cursor": encode_offset_cursor(offset + cap) if len(rows) > cap else None,
        }

    async def reallocate(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        """Re-run allocations for the item/location in priority order (G-09).

        All active allocations at the key are released and rebuilt against the current on-hand
        positions, highest priority first (priority, required_by_date, committed_at). Commitments
        keep their committed quantities; ``qty_backordered`` becomes the uncovered remainder.
        """
        item_id = _as_uuid(payload.get("item_id"), field="item_id")
        location_id = _as_uuid(payload.get("location_id"), field="location_id")
        status_filter = payload.get("inventory_status_id")
        ownership_filter = payload.get("ownership")
        key_clauses = ["tenant_id = :tenant_id", "item_id = :item", "location_id = :location"]
        key_params: dict[str, Any] = {"item": item_id, "location": location_id}
        if status_filter:
            key_clauses.append("inventory_status_id = :status")
            key_params["status"] = _as_uuid(status_filter, field="inventory_status_id")
        if ownership_filter:
            key_clauses.append("ownership = :ownership")
            key_params["ownership"] = str(ownership_filter).upper()
        key_sql = " AND ".join(key_clauses)

        async def _active_allocation_snapshot() -> dict[str, list[tuple[str, str, str]]]:
            rows = await self._all(
                "SELECT a.commitment_id, a.lot_id, a.serial_id, a.qty "
                "FROM inventory_ledger.inventory_commitment_allocation a "
                "JOIN inventory_ledger.inventory_commitment c "
                "  ON c.tenant_id = a.tenant_id AND c.id = a.commitment_id "
                f"WHERE c.{' AND c.'.join(key_clauses)} AND a.released_at IS NULL",
                **key_params,
            )
            snapshot: dict[str, list[tuple[str, str, str]]] = {}
            for row in rows:
                snapshot.setdefault(str(row["commitment_id"]), []).append(
                    (str(row["lot_id"]), str(row["serial_id"]), format(Decimal(str(row["qty"])), "f"))
                )
            return {key: sorted(value) for key, value in snapshot.items()}

        before = await _active_allocation_snapshot()
        # Release every live allocation at the key (including stale ones on terminal commitments)
        # before rebuilding in priority order; released rows keep their qty for audit.
        await self._exec(
            "UPDATE inventory_ledger.inventory_commitment_allocation a "
            "SET released_at = now(), updated_at = now(), version = a.version + 1 "
            "WHERE a.tenant_id = :tenant_id AND a.released_at IS NULL "
            f"AND a.commitment_id IN (SELECT c.id FROM inventory_ledger.inventory_commitment c WHERE c.{' AND c.'.join(key_clauses)})",
            **key_params,
        )
        rows = await self._all(
            f"SELECT * FROM inventory_ledger.inventory_commitment WHERE {key_sql} "
            "AND status IN ('ACTIVE','PARTIALLY_FULFILLED') "
            "ORDER BY priority, required_by_date NULLS LAST, committed_at, id FOR UPDATE",
            **key_params,
        )
        total_allocated = QTY_ZERO
        total_backordered = QTY_ZERO
        synced_keys: set[tuple[str, str]] = set()
        for row in rows:
            outstanding = outstanding_qty(row["qty_committed"], row["qty_fulfilled"], row["released_qty"])
            allocated = await self._write_allocations(
                row["id"],
                outstanding,
                item_id=row["item_id"],
                location_id=row["location_id"],
                status_id=row["inventory_status_id"],
                ownership=str(row["ownership"]),
            )
            backordered = max(outstanding - allocated, QTY_ZERO)
            await self._exec(
                "UPDATE inventory_ledger.inventory_commitment SET qty_backordered = :backordered, "
                "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
                id=row["id"],
                backordered=backordered,
            )
            total_allocated += allocated
            total_backordered += backordered
            synced_keys.add((str(row["inventory_status_id"]), str(row["ownership"])))
        for status_value, ownership_value in sorted(synced_keys):
            await self._sync_balance_committed(
                item_id=item_id,
                location_id=location_id,
                status_id=_as_uuid(status_value, field="inventory_status_id"),
                ownership=ownership_value,
            )
        after = await _active_allocation_snapshot()
        moved = sorted(
            commitment_id
            for commitment_id in set(before) | set(after)
            if before.get(commitment_id, []) != after.get(commitment_id, [])
        )
        await self._emit(
            "inventory.committed.changed",
            aggregate_id=item_id,
            payload={
                "item_id": str(item_id),
                "location_id": str(location_id),
                "reallocated": len(moved),
                "moved": moved,
                "allocated_qty": _jsonable(total_allocated),
                "backordered_qty": _jsonable(total_backordered),
            },
        )
        return {
            "moved": moved,
            "status": "OK",
            "allocated_qty": _jsonable(total_allocated),
            "backordered_qty": _jsonable(total_backordered),
        }

    async def get_commitment(self, commitment_id: uuid.UUID | str) -> dict[str, Any]:
        commitment_uuid = _as_uuid(commitment_id, field="commitment_id")
        row = await self._one(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id AND id = :id",
            id=commitment_uuid,
        )
        if row is None:
            raise TransactionNotFound("commitment not found")
        allocations = await self._all(
            "SELECT * FROM inventory_ledger.inventory_commitment_allocation "
            "WHERE tenant_id = :tenant_id AND commitment_id = :id ORDER BY allocation_seq",
            id=commitment_uuid,
        )
        result = _jsonable(row)
        result["allocations"] = [_jsonable(allocation) for allocation in allocations]
        return result

    async def _default_status_id(self) -> uuid.UUID:
        row = await self._one(
            "SELECT id FROM traceability.inventory_status WHERE tenant_id = :tenant_id AND code = 'AVAILABLE' AND is_active ORDER BY is_default DESC LIMIT 1"
        )
        if row is None:
            raise ValidationFailed("inventory_status_id is required")
        return row["id"]

    # -- document state helpers ---------------------------------------------------------------
    async def _transition(
        self, table: str, document_id: uuid.UUID, *, from_status: Sequence[str], to_status: str
    ) -> None:
        row = await self._one(
            f"SELECT status FROM inventory_ledger.{table} WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_id,
        )
        if row is None:
            raise TransactionNotFound("document not found")
        if str(row["status"]) not in from_status:
            raise InvalidStateTransition(f"document is {row['status']}, expected one of {list(from_status)}")
        await self._exec(
            f"UPDATE inventory_ledger.{table} SET status = :status, updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=document_id,
            status=to_status,
        )

    async def _doc_lines(self, table: str, header_col: str, document_id: uuid.UUID) -> list[dict[str, Any]]:
        return await self._all(
            f"SELECT * FROM inventory_ledger.{table} WHERE tenant_id = :tenant_id AND {header_col} = :id ORDER BY line_number",
            id=document_id,
        )

    # -- adjustments --------------------------------------------------------------------------
    async def create_adjustment(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        adjustment_id = uuid.uuid4()
        document_number = str(payload.get("document_number") or f"ADJ-{uuid.uuid4().hex[:12].upper()}")
        source = str(payload.get("adjustment_source") or "MANUAL").upper()
        raw_batch_id = payload.get("import_batch_id")
        raw_row_id = payload.get("import_batch_row_id")
        import_batch_uuid: uuid.UUID | None = None
        import_row_uuid: uuid.UUID | None = None
        if source == "IMPORT":
            # D-10 / M-21 identity: an IMPORT adjustment is bound to one existing import batch row
            # (and that row's batch); one adjustment per row is enforced by a partial unique index.
            if not raw_batch_id or not raw_row_id:
                raise ValidationFailed("IMPORT adjustments require import_batch_id and import_batch_row_id")
            import_batch_uuid = _as_uuid(raw_batch_id, field="import_batch_id")
            import_row_uuid = _as_uuid(raw_row_id, field="import_batch_row_id")
            batch_row = await self._one(
                "SELECT import_batch_id FROM inventory_ledger.import_batch_row "
                "WHERE tenant_id = :tenant_id AND id = :id",
                id=import_row_uuid,
            )
            if batch_row is None or batch_row["import_batch_id"] != import_batch_uuid:
                raise ValidationFailed("import_batch_row_id does not belong to import_batch_id")
            existing = await self._one(
                "SELECT id FROM inventory_ledger.inventory_adjustment "
                "WHERE tenant_id = :tenant_id AND import_batch_row_id = :row",
                row=import_row_uuid,
            )
            if existing is not None:
                # Per-row idempotency: the row already owns an adjustment; reuse it (never a second one).
                return await self.get_document("inventory_adjustment", existing["id"])
        elif raw_batch_id is not None or raw_row_id is not None:
            raise ValidationFailed("only IMPORT adjustments may carry import_batch_id/import_batch_row_id")
        # BUG-036: validate line quantity/identity before any write so zero-delta lines return a
        # stable 422 VALIDATION_FAILED instead of escalating a DB check constraint as a 500.
        for index, line in enumerate(payload.get("lines") or [], start=1):
            _as_uuid(line.get("item_id"), field="item_id")
            _as_uuid(line.get("location_id"), field="location_id")
            if quantize(line.get("qty_delta")) == 0:
                raise ValidationFailed(
                    f"line {index}: qty_delta must be non-zero",
                    details={"line_number": index, "field": "qty_delta"},
                )
        await self._exec(
            "INSERT INTO inventory_ledger.inventory_adjustment (id, tenant_id, document_number, status, transaction_date, memo, reason_code_id, adjustment_source, import_batch_id, import_batch_row_id, created_at, updated_at, created_by, version) "
            "VALUES (:id, :tenant_id, :number, 'DRAFT', :date, :memo, :reason, :source, :import_batch, :import_row, now(), now(), :actor, 1)",
            id=adjustment_id,
            number=document_number,
            date=_as_date(payload["transaction_date"]) if payload.get("transaction_date") else None,
            memo=payload.get("memo"),
            reason=payload.get("reason_code_id"),
            source=source,
            import_batch=import_batch_uuid,
            import_row=import_row_uuid,
            actor=payload.get("actor_id"),
        )
        expanded_lines: list[Mapping[str, Any]] = []
        for line in payload.get("lines") or []:
            serial_ids = list(line.get("serial_ids") or [])
            if not serial_ids:
                expanded_lines.append(line)
                continue
            qty = quantize(line.get("qty_delta"))
            if Decimal(len(serial_ids)) != abs(qty):
                raise ValidationFailed("adjustment qty_delta magnitude must equal the number of serial_ids")
            sign = Decimal("1") if qty > 0 else Decimal("-1")
            for serial_id in serial_ids:
                expanded_lines.append({**dict(line), "serial_id": serial_id, "qty_delta": sign, "serial_ids": None})
        for index, line in enumerate(expanded_lines, start=1):
            await self._exec(
                "INSERT INTO inventory_ledger.inventory_adjustment_line (id, tenant_id, inventory_adjustment_id, line_number, item_id, location_id, inventory_status_id, ownership, bin_id, lot_id, serial_id, uom_id, qty_delta, unit_cost, value_delta, reason_code_id, memo, created_at, updated_at, version) "
                "VALUES (:id, :tenant_id, :header, :line, :item, :location, :status, :ownership, :bin, :lot, :serial, :uom, :qty, :cost, :value, :reason, :memo, now(), now(), 1)",
                id=uuid.uuid4(),
                header=adjustment_id,
                line=index,
                item=_as_uuid(line.get("item_id"), field="item_id"),
                location=_as_uuid(line.get("location_id"), field="location_id"),
                status=_as_uuid(
                    line.get("inventory_status_id") or await self._default_status_id(), field="inventory_status_id"
                ),
                ownership=str(line.get("ownership") or "OWNED"),
                bin=_as_uuid(line["bin_id"], field="bin_id") if line.get("bin_id") else None,
                lot=_as_uuid(line["lot_id"], field="lot_id") if line.get("lot_id") else None,
                serial=_as_uuid(line["serial_id"], field="serial_id") if line.get("serial_id") else None,
                uom=_as_uuid(line["uom_id"], field="uom_id") if line.get("uom_id") else None,
                qty=quantize(line.get("qty_delta")),
                cost=quantize(line["unit_cost"]) if line.get("unit_cost") is not None else None,
                value=quantize(line["value_delta"]) if line.get("value_delta") is not None else None,
                reason=_as_uuid(line["reason_code_id"], field="reason_code_id") if line.get("reason_code_id") else None,
                memo=line.get("memo"),
            )
        return await self.get_document("inventory_adjustment", adjustment_id)

    async def get_document(self, table: str, document_id: uuid.UUID | str) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="id")
        header = await self._one(
            f"SELECT * FROM inventory_ledger.{table} WHERE tenant_id = :tenant_id AND id = :id", id=document_uuid
        )
        if header is None:
            raise TransactionNotFound("document not found")
        line_table = f"{table}_line"
        if table == "inventory_transfer":
            line_table = "inventory_transfer_line"
        elif table == "transfer_order":
            line_table = "transfer_order_line"
        lines = await self._doc_lines(line_table, table + "_id", document_uuid)
        details = _jsonable(header)
        details["lines"] = [_jsonable(line) for line in lines]
        if table == "inventory_worksheet":
            details["approval_request_id"] = await find_linked_request(
                self.session, self.tenant_id, document_uuid
            )
        if table == "transfer_order":
            # M-14: stage-link rows are the T-10/T-11 provenance authority (not posted_transaction_id).
            links = await self._all(
                "SELECT * FROM inventory_ledger.transfer_order_stage_link WHERE tenant_id = :tenant_id "
                "AND transfer_order_id = :order ORDER BY line_number, role, created_at",
                order=document_uuid,
            )
            details["stage_links"] = [_jsonable(link) for link in links]
        return details

    async def list_documents(self, table: str, *, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        clauses = ["tenant_id = :tenant_id"]
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 200))}
        if status:
            clauses.append("status = :status")
            params["status"] = status.upper()
        rows = await self._all(
            f"SELECT * FROM inventory_ledger.{table} WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at DESC LIMIT :limit",
            **params,
        )
        return {"items": [_jsonable(row) for row in rows], "next_cursor": None}

    async def submit_document(self, table: str, document_id: uuid.UUID | str) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="id")
        await self._exec(
            f"UPDATE inventory_ledger.{table} SET status = 'PENDING_APPROVAL', updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id AND status = 'DRAFT'",
            id=document_uuid,
        )
        return await self.get_document(table, document_uuid)

    async def post_adjustment(
        self, document_id: uuid.UUID | str, *, idempotency_key: str, transaction_date: str | None = None
    ) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="adjustment_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_adjustment WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("adjustment not found")
        if header["posted_transaction_id"] is not None:
            txn = await self.ledger.get_transaction(header["posted_transaction_id"])
            return {
                "transaction_id": str(txn["id"]),
                "ledger_sequence": txn["ledger_sequence"],
                "warnings": [],
                "replayed": True,
            }
        if str(header["status"]) not in {"APPROVED", "PENDING_APPROVAL", "DRAFT"}:
            raise InvalidStateTransition("adjustment cannot be posted from its current state")
        if str(header.get("adjustment_source") or "MANUAL").upper() == "IMPORT" and (
            header.get("import_batch_id") is None or header.get("import_batch_row_id") is None
        ):
            raise InvalidStateTransition("IMPORT adjustment is missing its import batch/row link")
        lines = await self._doc_lines("inventory_adjustment_line", "inventory_adjustment_id", document_uuid)
        movements = [
            {
                "item_id": line["item_id"],
                "location_id": line["location_id"],
                "inventory_status_id": line["inventory_status_id"],
                "ownership": line["ownership"],
                "bin_id": line["bin_id"],
                "lot_id": line["lot_id"],
                "serial_id": line["serial_id"],
                "uom_id": line["uom_id"],
                "qty": line["qty_delta"],
                "unit_cost": line["unit_cost"],
                "value_base": line["value_delta"]
                if line["value_delta"] is not None
                else (Decimal(str(line["qty_delta"])) * Decimal(str(line["unit_cost"] or 0))),
                "movement_type": "ADJUSTMENT",
                "reason_code_id": line["reason_code_id"],
                "source_line_ref": str(line["line_number"]),
            }
            for line in lines
        ]
        command = {
            "posting_type": "T-07",
            "transaction_date": transaction_date or header["transaction_date"] or utc_now().date().isoformat(),
            "source_doc_type": "INVENTORY_ADJUSTMENT",
            "source_doc_id": document_uuid,
            "idempotency_key": idempotency_key,
            "memo": header.get("memo"),
            # C-12 / M-21: the ledger transaction carries the import batch at INSERT time (the
            # transaction table is append-only, so the link cannot be written afterwards).
            "import_batch_id": header.get("import_batch_id"),
            "movements": movements,
        }
        result = await self.ledger.post(command)
        await self._exec(
            "UPDATE inventory_ledger.inventory_adjustment SET status = 'POSTED', posted_transaction_id = :txn, updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
            txn=result["transaction_id"],
        )
        await self._emit(
            "inventory.adjusted",
            aggregate_id=document_uuid,
            payload={"adjustment_id": str(document_uuid), "transaction_id": result["transaction_id"]},
        )
        return result

    async def void_document(self, table: str, document_id: uuid.UUID | str, *, reason: str) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="id")
        header = await self._one(
            f"SELECT status, posted_transaction_id FROM inventory_ledger.{table} WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("document not found")
        if header["posted_transaction_id"] is not None:
            raise InvalidStateTransition("posted documents cannot be voided; reverse instead")
        await self._exec(
            f"UPDATE inventory_ledger.{table} SET status = 'VOID', updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
        )
        return {"id": str(document_uuid), "status": "VOID"}

    async def reverse_document(
        self, table: str, document_id: uuid.UUID | str, *, reason: str, idempotency_key: str
    ) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="id")
        header = await self._one(
            f"SELECT status, posted_transaction_id FROM inventory_ledger.{table} "
            "WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("document not found")
        status = str(header.get("status") or "")
        if status == "REVERSED":
            # BUG-020: repeating reverse on an already-REVERSED document is an idempotent replay of
            # the existing reversal (no second ledger posting, no terminal-status update).
            existing = await self._one(
                "SELECT id, ledger_sequence FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant_id AND reversal_of_transaction_id = :original "
                "ORDER BY ledger_sequence LIMIT 1",
                original=header["posted_transaction_id"],
            )
            if existing is None:
                raise InvalidStateTransition("document is REVERSED but no reversal transaction exists")
            return {
                "reversal_transaction_id": str(existing["id"]),
                "ledger_sequence": int(existing["ledger_sequence"]),
                "replayed": True,
            }
        if header["posted_transaction_id"] is None:
            raise InvalidStateTransition("document has not been posted")
        if status and status != "POSTED":
            raise InvalidStateTransition(f"document is {status}; only POSTED documents can be reversed")
        reversal = await self.ledger.reverse(
            header["posted_transaction_id"], reason=reason, idempotency_key=idempotency_key
        )
        await self._exec(
            f"UPDATE inventory_ledger.{table} SET status = 'REVERSED', updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND id = :id AND status = 'POSTED'",
            id=document_uuid,
        )
        return {
            "reversal_transaction_id": reversal["transaction_id"],
            "ledger_sequence": reversal["ledger_sequence"],
            "replayed": False,
        }

    # -- worksheets ---------------------------------------------------------------------------
    async def _validated_worksheet_lines(
        self, lines: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """P4-5a: validate and normalise worksheet lines before any header/line write.

        Prohibits lot/serial lines and numbered items (item type ``requires_numbering``),
        consigned/non-OWNED ownership and inactive items, and enforces the 1,000-line cap.
        Every accepted line is ``OWNED``; ``uom_id`` comes from an explicit line value or the
        item's base UoM so the line DTO exposes it.
        """
        assert_worksheet_line_limit(len(lines))
        validated: list[dict[str, Any]] = []
        base_uom_cache: dict[uuid.UUID, uuid.UUID | None] = {}
        for index, line in enumerate(lines, start=1):
            item_id = _as_uuid(line.get("item_id"), field="item_id")
            location_id = _as_uuid(line.get("location_id"), field="location_id")
            status_id = _as_uuid(
                line.get("inventory_status_id") or await self._default_status_id(),
                field="inventory_status_id",
            )
            await assert_worksheet_line_allowed(
                self.session,
                self.tenant_id,
                item_id=item_id,
                lot_id=line.get("lot_id"),
                serial_id=line.get("serial_id"),
                ownership=line.get("ownership"),
                line_number=index,
            )
            raw_uom = line.get("uom_id")
            if raw_uom not in (None, ""):
                uom_id: uuid.UUID | None = _as_uuid(raw_uom, field="uom_id")
            else:
                if item_id not in base_uom_cache:
                    base_uom_cache[item_id] = await item_base_uom_id(
                        self.session, self.tenant_id, item_id
                    )
                uom_id = base_uom_cache[item_id]
            validated.append(
                {
                    "line_number": index,
                    "item_id": item_id,
                    "location_id": location_id,
                    "inventory_status_id": status_id,
                    "ownership": "OWNED",
                    "bin_id": _as_uuid(line["bin_id"], field="bin_id") if line.get("bin_id") else None,
                    "uom_id": uom_id,
                    "reason_code_id": _as_uuid(line["reason_code_id"], field="reason_code_id")
                    if line.get("reason_code_id")
                    else None,
                    "new_qty": quantize(line.get("new_qty")),
                    "unit_cost": quantize(line["unit_cost"]) if line.get("unit_cost") is not None else None,
                }
            )
            if validated[-1]["new_qty"] < 0:
                # BUG-036: worksheet new quantity cannot be negative (DB check would surface as 500).
                raise ValidationFailed(
                    f"line {index}: new_qty must be >= 0",
                    details={"line_number": index, "field": "new_qty"},
                )
        return validated

    async def _insert_validated_worksheet_line(
        self, worksheet_id: uuid.UUID, entry: Mapping[str, Any]
    ) -> None:
        system_qty = await self._system_qty(
            entry["item_id"], entry["location_id"], entry["inventory_status_id"]
        )
        await self._exec(
            "INSERT INTO inventory_ledger.inventory_worksheet_line (id, tenant_id, inventory_worksheet_id, line_number, item_id, location_id, inventory_status_id, ownership, bin_id, lot_id, serial_id, uom_id, system_qty, new_qty, variance_qty, unit_cost, reason_code_id, created_at, updated_at, version) "
            "VALUES (:id, :tenant_id, :header, :line, :item, :location, :status, :ownership, :bin, NULL, NULL, :uom, :system, :new_qty, :variance, :cost, :reason, now(), now(), 1)",
            id=uuid.uuid4(),
            header=worksheet_id,
            line=entry["line_number"],
            item=entry["item_id"],
            location=entry["location_id"],
            status=entry["inventory_status_id"],
            ownership=entry.get("ownership") or "OWNED",
            bin=entry["bin_id"],
            uom=entry.get("uom_id"),
            system=system_qty,
            new_qty=entry["new_qty"],
            variance=entry["new_qty"] - system_qty,
            cost=entry["unit_cost"],
            reason=entry["reason_code_id"],
        )

    async def create_worksheet(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        worksheet_id = uuid.uuid4()
        worksheet_type = normalise_worksheet_type(payload.get("worksheet_type"), default="ABSOLUTE")
        validated_lines = await self._validated_worksheet_lines(list(payload.get("lines") or []))
        await self._exec(
            "INSERT INTO inventory_ledger.inventory_worksheet (id, tenant_id, document_number, status, transaction_date, memo, worksheet_type, count_date, created_at, updated_at, version) "
            "VALUES (:id, :tenant_id, :number, 'DRAFT', :date, :memo, :worksheet_type, :count_date, now(), now(), 1)",
            id=worksheet_id,
            number=str(payload.get("document_number") or f"WS-{uuid.uuid4().hex[:12].upper()}"),
            date=_as_date(payload["transaction_date"]) if payload.get("transaction_date") else None,
            memo=payload.get("memo"),
            worksheet_type=worksheet_type,
            count_date=_as_date(payload["count_date"]) if payload.get("count_date") else None,
        )
        for entry in validated_lines:
            await self._insert_validated_worksheet_line(worksheet_id, entry)
        return await self.get_document("inventory_worksheet", worksheet_id)

    async def submit_worksheet(
        self, document_id: uuid.UUID | str, *, requested_by: str | None = None
    ) -> dict[str, Any]:
        """Submit a worksheet for approval (DRAFT → PENDING_APPROVAL).

        With ``inventory.worksheet.require_approval`` enabled (FS-04 default **true**) this creates
        or reuses the FS-00 approval request (document_type ``INVENTORY_WORKSHEET``) and links it
        through ``WORKSHEET_APPROVAL_REQUEST``. With the policy explicitly disabled the historical
        informational submit is preserved (no approval request is created).
        """
        document_uuid = _as_uuid(document_id, field="worksheet_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_worksheet WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("worksheet not found")
        status = str(header["status"])
        require_approval = await worksheet_require_approval(self.session, self.tenant_id)
        if not require_approval:
            if status != "DRAFT":
                return await self.get_document("inventory_worksheet", document_uuid)
            await self._exec(
                "UPDATE inventory_ledger.inventory_worksheet SET status = 'PENDING_APPROVAL', updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id AND status = 'DRAFT'",
                id=document_uuid,
            )
            await self._emit(
                "worksheet.submitted",
                aggregate_id=document_uuid,
                payload={
                    "worksheet_id": str(document_uuid),
                    "status": "PENDING_APPROVAL",
                    "approval_mode": "DIRECT",
                    "approval_request_id": None,
                },
            )
            return await self.get_document("inventory_worksheet", document_uuid)
        if status not in {"DRAFT", "PENDING_APPROVAL"}:
            raise InvalidStateTransition(
                f"worksheet is {status}; only DRAFT (or an already PENDING_APPROVAL) worksheet can be submitted"
            )
        linked_request = await find_linked_request(self.session, self.tenant_id, document_uuid)
        created_request = linked_request is None
        if linked_request is not None:
            linked_status = await request_status(self.session, self.tenant_id, linked_request)
            if linked_status in {"REJECTED", "CANCELLED", "APPROVED"}:
                raise ApprovalTerminal(
                    f"worksheet approval request is already {linked_status}; void and recreate the "
                    "worksheet to request approval again",
                    details={"approval_request_id": linked_request, "status": linked_status},
                )
            if linked_status != "PENDING":
                raise ApprovalRequestMissing(
                    "worksheet approval request is missing or not pending",
                    details={"approval_request_id": linked_request},
                )
        else:
            if requested_by is None or not str(requested_by).strip():
                raise ApprovalRequesterRequired(
                    "declarative worksheet approval requires an authenticated requester"
                )
            request_info = await submit_worksheet_request(
                self.session,
                self.tenant_id,
                worksheet=header,
                requested_by=str(requested_by),
            )
            linked_request = request_info["approval_request_id"]
        if status == "DRAFT":
            await self._exec(
                "UPDATE inventory_ledger.inventory_worksheet SET status = 'PENDING_APPROVAL', updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id AND status = 'DRAFT'",
                id=document_uuid,
            )
        if created_request or status == "DRAFT":
            await self._emit(
                "worksheet.submitted",
                aggregate_id=document_uuid,
                payload={
                    "worksheet_id": str(document_uuid),
                    "status": "PENDING_APPROVAL",
                    "approval_mode": "REQUEST",
                    "approval_request_id": linked_request,
                    "requested_by": str(requested_by) if requested_by is not None else None,
                },
            )
        return await self.get_document("inventory_worksheet", document_uuid)

    async def approve_worksheet(
        self,
        document_id: uuid.UUID | str,
        payload: Mapping[str, Any] | None = None,
        *,
        actor_id: str | None = None,
    ) -> dict[str, Any]:
        """Approve a PENDING_APPROVAL worksheet after completing its FS-00 approval request.

        Only once the linked request is APPROVED (and SoD/step authorization in FS-00 pass) does the
        worksheet transition to APPROVED. A multi-step request that remains PENDING returns
        ``approval_pending=true`` without changing the worksheet state. When
        ``inventory.worksheet.require_approval`` is true a missing linked request is rejected
        (``APPROVAL_REQUEST_MISSING``); when false a plain PENDING_APPROVAL→APPROVED transition is
        allowed without a request.

        The actor is always the authenticated ``actor_id`` supplied by the route (the caller's
        ``app_user_id``); request bodies cannot name a different approver, so requester≠approver
        HARD SoD cannot be bypassed by an unbound ``approved_by`` override.
        """
        document_uuid = _as_uuid(document_id, field="worksheet_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_worksheet WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("worksheet not found")
        status = str(header["status"])
        if status != "PENDING_APPROVAL":
            raise InvalidStateTransition(
                f"only a PENDING_APPROVAL worksheet can be approved; worksheet is {status}"
            )
        require_approval = await worksheet_require_approval(self.session, self.tenant_id)
        body = dict(payload or {})
        linked_request = await find_linked_request(self.session, self.tenant_id, document_uuid)
        approval_status: str | None = None
        if linked_request is not None:
            actor = require_actor(actor_id)
            actor_uuid: uuid.UUID | None = _as_uuid(actor, field="actor_id")
            completion = await complete_worksheet_request(
                self.session,
                self.tenant_id,
                worksheet_id=document_uuid,
                actor_id=str(actor_uuid),
                decision="APPROVE",
                comment=body.get("comment"),
            )
            approval_status = completion["status"]
            if not completion["approval_ok"]:
                return {
                    "id": str(document_uuid),
                    "status": status,
                    "approval_request_id": linked_request,
                    "approval_status": approval_status,
                    "approval_pending": True,
                    "approval_mode": "REQUEST",
                    "auto_posted": False,
                }
        elif require_approval:
            raise ApprovalRequestMissing(
                "worksheet has no linked approval request; submit it for approval first",
                details={"worksheet_id": str(document_uuid)},
            )
        actor_uuid = _as_uuid(actor_id, field="actor_id") if actor_id else None
        await self._exec(
            "UPDATE inventory_ledger.inventory_worksheet SET status = 'APPROVED', updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND id = :id AND status = 'PENDING_APPROVAL'",
            id=document_uuid,
        )
        await self._emit(
            "worksheet.approved",
            aggregate_id=document_uuid,
            payload={
                "worksheet_id": str(document_uuid),
                "status": "APPROVED",
                "approved_by": str(actor_uuid) if actor_uuid else None,
                "approval_request_id": linked_request,
                "approval_status": approval_status,
            },
        )
        response: dict[str, Any] = {
            "id": str(document_uuid),
            "status": "APPROVED",
            "approval_request_id": linked_request,
            "approval_status": approval_status,
            "approval_pending": False,
            "approval_mode": "REQUEST" if linked_request is not None else "DIRECT",
            "auto_posted": False,
        }
        if bool(body.get("auto_post")):
            posted = await self.post_worksheet(
                document_uuid, idempotency_key=f"worksheet-approve-post:{document_uuid}"
            )
            response.update(
                {
                    "status": "POSTED",
                    "auto_posted": True,
                    "transaction_id": posted.get("transaction_id"),
                    "posted_transaction_id": posted.get("transaction_id"),
                    "ledger_sequence": posted.get("ledger_sequence"),
                    "warnings": list(posted.get("warnings") or []),
                }
            )
        return response

    async def reject_worksheet(
        self,
        document_id: uuid.UUID | str,
        payload: Mapping[str, Any] | None = None,
        *,
        actor_id: str | None = None,
    ) -> dict[str, Any]:
        """Reject a PENDING_APPROVAL worksheet: complete the request REJECT and return to DRAFT.

        As with approve, the deciding actor is the authenticated ``actor_id`` only; no request
        body ``approved_by`` override is accepted.
        """
        document_uuid = _as_uuid(document_id, field="worksheet_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_worksheet WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("worksheet not found")
        status = str(header["status"])
        if status != "PENDING_APPROVAL":
            raise InvalidStateTransition(
                f"only a PENDING_APPROVAL worksheet can be rejected; worksheet is {status}"
            )
        body = dict(payload or {})
        reason = str(body.get("reason") or "").strip()
        if not reason:
            raise ValidationFailed("rejection reason is required")
        linked_request = await find_linked_request(self.session, self.tenant_id, document_uuid)
        approval_status: str | None = None
        if linked_request is not None:
            actor = require_actor(actor_id)
            actor_uuid: uuid.UUID | None = _as_uuid(actor, field="actor_id")
            completion = await complete_worksheet_request(
                self.session,
                self.tenant_id,
                worksheet_id=document_uuid,
                actor_id=str(actor_uuid),
                decision="REJECT",
                comment=reason,
            )
            approval_status = completion["status"]
            if approval_status != "REJECTED":
                raise ledger_error(
                    "worksheet approval request was not rejected",
                    code="APPROVAL_ERROR",
                    http_status=409,
                    details={"approval_request_id": linked_request, "status": approval_status},
                )
        actor_uuid = _as_uuid(actor_id, field="actor_id") if actor_id else None
        await self._exec(
            "UPDATE inventory_ledger.inventory_worksheet SET status = 'DRAFT', updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND id = :id AND status = 'PENDING_APPROVAL'",
            id=document_uuid,
        )
        await self._emit(
            "worksheet.rejected",
            aggregate_id=document_uuid,
            payload={
                "worksheet_id": str(document_uuid),
                "status": "DRAFT",
                "reason": reason,
                "rejected_by": str(actor_uuid) if actor_uuid else None,
                "approval_request_id": linked_request,
                "approval_status": approval_status,
            },
        )
        return {
            "id": str(document_uuid),
            "status": "DRAFT",
            "approval_request_id": linked_request,
            "approval_status": approval_status,
            "approval_pending": False,
            "approval_mode": "REQUEST" if linked_request is not None else "DIRECT",
            "reason": reason,
        }

    async def refresh_worksheet(
        self, document_id: uuid.UUID | str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        """Re-snapshot a DRAFT worksheet's ``system_qty``/``variance_qty`` from current on-hand.

        Only DRAFT worksheets may refresh; PENDING_APPROVAL/APPROVED (and other) states reject with
        ``409 INVALID_STATE_TRANSITION`` (rejected DRAFT returns here after reject; void/recreate for
        other pre-post stale states). Bumps the header and line versions and clears snapshot drift.
        """
        document_uuid = _as_uuid(document_id, field="worksheet_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_worksheet WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("worksheet not found")
        if expected_version is not None and int(header["version"]) != int(expected_version):
            raise StaleVersion(
                "worksheet version does not match If-Match",
                details={"current_version": header["version"], "expected_version": expected_version},
            )
        status = str(header["status"])
        if status != "DRAFT":
            raise InvalidStateTransition(
                f"only a DRAFT worksheet can be refreshed; worksheet is {status}"
            )
        lines = await self._doc_lines(
            "inventory_worksheet_line", "inventory_worksheet_id", document_uuid
        )
        for line in lines:
            system = await self._system_qty(
                line["item_id"], line["location_id"], line["inventory_status_id"]
            )
            await self._exec(
                "UPDATE inventory_ledger.inventory_worksheet_line "
                "   SET system_qty = :system, variance_qty = :variance, updated_at = now(), "
                "       version = version + 1 "
                " WHERE tenant_id = :tenant_id AND id = :id",
                id=line["id"],
                system=system,
                variance=Decimal(str(line["new_qty"])) - system,
            )
        await self._exec(
            "UPDATE inventory_ledger.inventory_worksheet SET updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
        )
        await self._emit(
            "worksheet.refreshed",
            aggregate_id=document_uuid,
            payload={"worksheet_id": str(document_uuid), "line_count": len(lines)},
        )
        return await self.get_document("inventory_worksheet", document_uuid)

    async def _system_qty(self, item_id: uuid.UUID, location_id: uuid.UUID, status_id: uuid.UUID) -> Decimal:
        row = await self._one(
            "SELECT qty_on_hand FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant_id AND item_id = :item AND location_id = :location AND inventory_status_id = :status AND ownership = 'OWNED' AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL",
            item=item_id,
            location=location_id,
            status=status_id,
        )
        return Decimal(str(row["qty_on_hand"])) if row else QTY_ZERO

    async def post_worksheet(self, document_id: uuid.UUID | str, *, idempotency_key: str) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="worksheet_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_worksheet WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("worksheet not found")
        status = str(header["status"])
        if status == "POSTED" and header["posted_transaction_id"] is not None:
            txn = await self.ledger.get_transaction(header["posted_transaction_id"])
            return {
                "transaction_id": str(txn["id"]),
                "ledger_sequence": txn["ledger_sequence"],
                "warnings": [],
                "replayed": True,
            }
        # FS-04 §5.14 approval policy: when inventory.worksheet.require_approval is enabled (default
        # true) only an APPROVED worksheet whose linked FS-00 request is APPROVED may post (DRAFT /
        # PENDING_APPROVAL / rejected DRAFT are rejected INVALID_STATE_TRANSITION; an APPROVED row
        # without an approved request is APPROVAL_REQUIRED). When the tenant opts out, the historical
        # direct post from DRAFT/PENDING_APPROVAL/APPROVED is preserved. VOID/REVERSED and a bogus
        # POSTED-without-transaction row can never post.
        if await worksheet_require_approval(self.session, self.tenant_id):
            if status != "APPROVED":
                raise InvalidStateTransition(
                    "worksheet must be APPROVED (and its approval request approved) before posting"
                )
            if not await approval_ok_for_worksheet(self.session, self.tenant_id, document_uuid):
                raise ApprovalRequired(
                    "worksheet approval request is not approved; approve the worksheet before posting",
                    details={"worksheet_id": str(document_uuid), "status": status},
                )
        elif status not in {"APPROVED", "PENDING_APPROVAL", "DRAFT"}:
            raise InvalidStateTransition("worksheet cannot be posted from its current state")
        # Direct-SQL rows are re-validated here so they cannot be silently misposted as OWNED/T-08.
        normalise_worksheet_type(header.get("worksheet_type"))
        lines = await self._doc_lines("inventory_worksheet_line", "inventory_worksheet_id", document_uuid)
        assert_worksheet_line_limit(len(lines))
        for line in lines:
            await assert_worksheet_line_allowed(
                self.session,
                self.tenant_id,
                item_id=line["item_id"],
                lot_id=line["lot_id"],
                serial_id=line["serial_id"],
                ownership=line["ownership"],
                line_number=line["line_number"],
                line_id=line["id"],
            )
        tolerance = await worksheet_snapshot_tolerance(self.session, self.tenant_id)
        live_system: dict[uuid.UUID, Decimal] = {}
        drift: list[dict[str, Any]] = []
        for line in lines:
            stored_system = Decimal(str(line["system_qty"]))
            system = await self._system_qty(line["item_id"], line["location_id"], line["inventory_status_id"])
            live_system[line["id"]] = system
            delta = system - stored_system
            if abs(delta) > tolerance:
                drift.append(
                    {
                        "line_id": str(line["id"]),
                        "line_number": line["line_number"],
                        "item_id": str(line["item_id"]),
                        "location_id": str(line["location_id"]),
                        "inventory_status_id": str(line["inventory_status_id"]),
                        "snapshot_qty": str(stored_system),
                        "current_qty": str(system),
                        "drift": str(delta),
                    }
                )
        if drift:
            # FS-04 §5.14 / 409 WORKSHEET_SNAPSHOT_DRIFT: do not silently re-base a stale snapshot.
            # Checked after the POSTED replay branch so idempotent replays keep returning the original
            # transaction even if stock moved afterwards; no T-08 is written on rejection.
            raise WorksheetSnapshotDrift(
                "worksheet system snapshot no longer matches current on-hand; refresh the snapshot "
                "before posting",
                details={"tolerance": format(tolerance, "f"), "lines": drift},
            )
        movements = []
        for line in lines:
            system = live_system[line["id"]]
            variance = Decimal(str(line["new_qty"])) - system
            if variance == 0:
                continue
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": line["location_id"],
                    "inventory_status_id": line["inventory_status_id"],
                    "ownership": "OWNED",
                    "bin_id": line["bin_id"],
                    "lot_id": None,
                    "serial_id": None,
                    "qty": variance,
                    "movement_type": "WORKSHEET",
                    "reason_code_id": line["reason_code_id"],
                }
            )
        if not movements:
            raise ValidationFailed("worksheet has no variance to post")
        result = await self.ledger.post(
            {
                "posting_type": "T-08",
                "transaction_date": header["transaction_date"] or utc_now().date().isoformat(),
                "source_doc_type": "INVENTORY_WORKSHEET",
                "source_doc_id": document_uuid,
                "idempotency_key": idempotency_key,
                "movements": movements,
            }
        )
        # Any accepted drift was within tolerance; align the stored snapshot/variance with the basis
        # actually posted (avoids stale display values without weakening the guard).
        for line in lines:
            system = live_system[line["id"]]
            if Decimal(str(line["system_qty"])) != system:
                await self._exec(
                    "UPDATE inventory_ledger.inventory_worksheet_line "
                    "   SET system_qty = :system, variance_qty = :variance, updated_at = now(), "
                    "       version = version + 1 "
                    " WHERE tenant_id = :tenant_id AND id = :id",
                    id=line["id"],
                    system=system,
                    variance=Decimal(str(line["new_qty"])) - system,
                )
        await self._exec(
            "UPDATE inventory_ledger.inventory_worksheet SET status = 'POSTED', posted_transaction_id = :txn, updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
            txn=result["transaction_id"],
        )
        return result

    # -- one-step transfers -------------------------------------------------------------------
    async def create_transfer(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        transfer_id = uuid.uuid4()
        await self._exec(
            "INSERT INTO inventory_ledger.inventory_transfer (id, tenant_id, document_number, status, transaction_date, memo, from_location_id, to_location_id, created_at, updated_at, version) "
            "VALUES (:id, :tenant_id, :number, 'DRAFT', :date, :memo, :from_location, :to_location, now(), now(), 1)",
            id=transfer_id,
            number=str(payload.get("document_number") or f"TRF-{uuid.uuid4().hex[:12].upper()}"),
            date=_as_date(payload["transaction_date"]) if payload.get("transaction_date") else None,
            memo=payload.get("memo"),
            from_location=_as_uuid(payload.get("from_location_id"), field="from_location_id"),
            to_location=_as_uuid(payload.get("to_location_id"), field="to_location_id"),
        )
        for index, line in enumerate(payload.get("lines") or [], start=1):
            await self._exec(
                "INSERT INTO inventory_ledger.inventory_transfer_line (id, tenant_id, inventory_transfer_id, line_number, item_id, uom_id, qty, bin_from_id, bin_to_id, lot_id, serial_ids, inventory_status_id, ownership, created_at, updated_at, version) "
                "VALUES (:id, :tenant_id, :header, :line, :item, :uom, :qty, :bin_from, :bin_to, :lot, :serials, :status, :ownership, now(), now(), 1)",
                id=uuid.uuid4(),
                header=transfer_id,
                line=index,
                item=_as_uuid(line.get("item_id"), field="item_id"),
                uom=_as_uuid(line["uom_id"], field="uom_id") if line.get("uom_id") else None,
                qty=quantize(line.get("qty")),
                bin_from=_as_uuid(line["bin_from_id"], field="bin_from_id") if line.get("bin_from_id") else None,
                bin_to=_as_uuid(line["bin_to_id"], field="bin_to_id") if line.get("bin_to_id") else None,
                lot=_as_uuid(line["lot_id"], field="lot_id") if line.get("lot_id") else None,
                serials=[_as_uuid(value, field="serial_id") for value in line.get("serial_ids") or []] or None,
                status=_as_uuid(line["inventory_status_id"], field="inventory_status_id")
                if line.get("inventory_status_id")
                else None,
                ownership=str(line.get("ownership") or "OWNED"),
            )
        return await self.get_document("inventory_transfer", transfer_id)

    async def post_transfer(self, document_id: uuid.UUID | str, *, idempotency_key: str) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="transfer_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_transfer WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer not found")
        if header["posted_transaction_id"] is not None:
            txn = await self.ledger.get_transaction(header["posted_transaction_id"])
            return {
                "transaction_id": str(txn["id"]),
                "ledger_sequence": txn["ledger_sequence"],
                "warnings": [],
                "replayed": True,
            }
        if header["status"] not in {"DRAFT", "PENDING_APPROVAL", "APPROVED"}:
            # BUG-036 / G2-W05-0005: a VOID/CANCELLED transfer can never be posted; guard explicitly
            # so the documented INVALID_STATE_TRANSITION is returned rather than the DB trigger error.
            raise InvalidStateTransition(
                f"transfer is {header['status']} and cannot be posted",
                details={"transfer_id": str(document_uuid), "status": header["status"]},
            )
        lines = await self._doc_lines("inventory_transfer_line", "inventory_transfer_id", document_uuid)
        status_id = await self._default_status_id()
        movements = []
        for line in lines:
            qty = Decimal(str(line["qty"]))
            status = line["inventory_status_id"] or status_id
            out_details: list[dict[str, Any]] | None
            in_details: list[dict[str, Any]] | None
            serial_ids = list(line.get("serial_ids") or [])
            if serial_ids:
                if qty != Decimal(len(serial_ids)):
                    raise ValidationFailed("serialized transfer qty must equal the number of serial_ids")
                out_details = [
                    {"bin_id": line["bin_from_id"], "lot_id": line["lot_id"], "serial_id": serial_id,
                     "inventory_status_id": status, "ownership": line["ownership"], "qty": "-1"}
                    for serial_id in serial_ids
                ]
                in_details = [
                    {"bin_id": line["bin_to_id"], "lot_id": line["lot_id"], "serial_id": serial_id,
                     "inventory_status_id": status, "ownership": line["ownership"], "qty": "1"}
                    for serial_id in serial_ids
                ]
            else:
                out_details = in_details = None
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": header["from_location_id"],
                    "inventory_status_id": status,
                    "ownership": line["ownership"],
                    "bin_id": line["bin_from_id"],
                    "lot_id": line["lot_id"],
                    "qty": -qty,
                    "movement_type": "TRANSFER",
                    "source_line_ref": str(line["line_number"]),
                    "details": out_details,
                }
            )
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": header["to_location_id"],
                    "inventory_status_id": status,
                    "ownership": line["ownership"],
                    "bin_id": line["bin_to_id"],
                    "lot_id": line["lot_id"],
                    "qty": qty,
                    "movement_type": "TRANSFER",
                    "source_line_ref": str(line["line_number"]),
                    "details": in_details,
                }
            )
        result = await self.ledger.post(
            {
                "posting_type": "T-09",
                "transaction_date": header["transaction_date"] or utc_now().date().isoformat(),
                "source_doc_type": "INVENTORY_TRANSFER",
                "source_doc_id": document_uuid,
                "idempotency_key": idempotency_key,
                "movements": movements,
            }
        )
        await self._exec(
            "UPDATE inventory_ledger.inventory_transfer SET status = 'POSTED', posted_transaction_id = :txn, updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
            txn=result["transaction_id"],
        )
        return result

    # -- transfer orders ----------------------------------------------------------------------
    # D-02/D-04/M-14/M-16/G-14: approved (source committed + destination on-order) -> whole-line
    # T-10 fulfilment (source on-hand out, IN_TRANSIT in, stage link) -> whole-line T-11 receipt
    # (IN_TRANSIT out, destination on-hand in, RECEIVED, stage link). No COGS; close/cancel release
    # commitments and on-order and never leave in-transit quantity behind.
    @staticmethod
    def _transit_mode(header: Mapping[str, Any]) -> str:
        return normalise_incoterm(header.get("in_transit_ownership"))

    @staticmethod
    def _transit_holder(header: Mapping[str, Any], line: Mapping[str, Any]) -> Any:
        """Location that carries the IN_TRANSIT balance (DAP -> source, EXW -> destination)."""
        return header["to_location_id"] if LedgerDocuments._transit_mode(header) == "EXW" else header["from_location_id"]

    @staticmethod
    def _movement_details(
        *,
        serial_ids: Sequence[Any],
        lot_id: Any,
        bin_id: Any,
        status_id: Any,
        ownership: str,
        qty: Decimal,
    ) -> list[dict[str, Any]]:
        qty = quantize(qty)
        if serial_ids:
            sign = Decimal("-1") if qty < 0 else Decimal("1")
            return [
                {
                    "bin_id": bin_id,
                    "lot_id": lot_id,
                    "serial_id": serial_id,
                    "inventory_status_id": status_id,
                    "ownership": ownership,
                    "qty": sign,
                }
                for serial_id in serial_ids
            ]
        return [
            {
                "bin_id": bin_id,
                "lot_id": lot_id,
                "serial_id": None,
                "inventory_status_id": status_id,
                "ownership": ownership,
                "qty": qty,
            }
        ]

    async def _adjust_on_order(
        self, *, item_id: Any, location_id: Any, status_id: Any, ownership: str, delta: Decimal
    ) -> Decimal:
        """D-02 on-order writer (aggregate ON_HAND position; qty_on_order never below zero)."""
        delta = quantize(delta)
        if delta == 0:
            return QTY_ZERO
        updated = await self._exec(
            """
            UPDATE inventory_ledger.inventory_balance
               SET qty_on_order = GREATEST(qty_on_order + :delta, 0), updated_at = now(), version = version + 1
             WHERE tenant_id = :tenant_id AND item_id = :item AND location_id = :location
               AND inventory_status_id = :status AND ownership = :ownership AND qty_class = 'ON_HAND'
               AND lot_id IS NULL AND serial_id IS NULL
            """,
            item=item_id,
            location=location_id,
            status=status_id,
            ownership=ownership,
            delta=delta,
        )
        if not int(getattr(updated, "rowcount", 0) or 0):
            if delta < 0:
                raise InvalidStateTransition("on-order position is missing")
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_balance
                    (id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, lot_id, serial_id,
                     qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base, created_at, updated_at, version)
                VALUES (:id, :tenant_id, :item, :location, :status, :ownership, 'ON_HAND', NULL, NULL,
                        0, 0, :delta, 0, 0, now(), now(), 1)
                ON CONFLICT ON CONSTRAINT uq_inventory_balance_key
                DO UPDATE SET qty_on_order = GREATEST(inventory_ledger.inventory_balance.qty_on_order + EXCLUDED.qty_on_order, 0),
                              updated_at = now(), version = inventory_ledger.inventory_balance.version + 1
                """,
                id=uuid.uuid4(),
                item=item_id,
                location=location_id,
                status=status_id,
                ownership=ownership,
                delta=delta,
            )
        row = await self._one(
            "SELECT qty_on_order FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant_id "
            "AND item_id = :item AND location_id = :location AND inventory_status_id = :status "
            "AND ownership = :ownership AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL",
            item=item_id,
            location=location_id,
            status=status_id,
            ownership=ownership,
        )
        return Decimal(str(row["qty_on_order"])) if row else QTY_ZERO

    async def _open_line_commitment(
        self, order_uuid: uuid.UUID, line: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        return await self._one(
            "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id "
            "AND source_type = 'TRANSFER_ORDER' AND source_line_ref = :ref "
            "AND status IN ('ACTIVE','PARTIALLY_FULFILLED') ORDER BY committed_at DESC LIMIT 1 FOR UPDATE",
            ref=f"{order_uuid}:{line['line_number']}",
        )

    async def _insert_stage_link(
        self, order_uuid: uuid.UUID, line: Mapping[str, Any], *, role: str, transaction_id: Any, qty: Decimal
    ) -> None:
        await self._exec(
            "INSERT INTO inventory_ledger.transfer_order_stage_link "
            "(id, tenant_id, transfer_order_id, transfer_order_line_id, line_number, role, inventory_transaction_id, qty, "
            "source_doc_type, source_doc_id, source_line_ref, created_at, updated_at, version) "
            "VALUES (:id, :tenant_id, :order, :line_id, :line_number, :role, :txn, :qty, 'TRANSFER_ORDER', :order, :ref, "
            "now(), now(), 1)",
            id=uuid.uuid4(),
            order=order_uuid,
            line_id=line["id"],
            line_number=int(line["line_number"]),
            role=role,
            txn=_as_uuid(transaction_id, field="transaction_id"),
            qty=qty,
            ref=str(line["line_number"]),
        )

    async def _line_counts(self, order_uuid: uuid.UUID) -> dict[str, int]:
        row = await self._one(
            "SELECT count(*) AS total, "
            "count(*) FILTER (WHERE qty_fulfilled = qty_requested) AS fulfilled, "
            "count(*) FILTER (WHERE qty_received = qty_requested) AS received, "
            "count(*) FILTER (WHERE qty_in_transit > 0) AS in_transit "
            "FROM inventory_ledger.transfer_order_line WHERE tenant_id = :tenant_id AND transfer_order_id = :id",
            id=order_uuid,
        )
        return {key: int(row[key]) for key in ("total", "fulfilled", "received", "in_transit")} if row else {
            "total": 0, "fulfilled": 0, "received": 0, "in_transit": 0
        }

    async def list_stage_links(self, order_id: uuid.UUID | str) -> dict[str, Any]:
        """M-14 provenance read: FULFILL/RECEIPT stage links for one transfer order."""
        order_uuid = _as_uuid(order_id, field="transfer_order_id")
        header = await self._one(
            "SELECT id FROM inventory_ledger.transfer_order WHERE tenant_id = :tenant_id AND id = :id",
            id=order_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer order not found")
        rows = await self._all(
            "SELECT * FROM inventory_ledger.transfer_order_stage_link WHERE tenant_id = :tenant_id "
            "AND transfer_order_id = :order ORDER BY line_number, role, created_at",
            order=order_uuid,
        )
        return {"items": [_jsonable(row) for row in rows], "next_cursor": None}

    async def create_transfer_order(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        order_id = uuid.uuid4()
        lines = payload.get("lines") or []
        if not lines:
            raise ValidationFailed("at least one transfer-order line is required")
        await self._exec(
            "INSERT INTO inventory_ledger.transfer_order (id, tenant_id, document_number, status, transaction_date, memo, from_location_id, to_location_id, in_transit_ownership, transfer_price, created_at, updated_at, version) "
            "VALUES (:id, :tenant_id, :number, 'DRAFT', :date, :memo, :from_location, :to_location, :ownership, :price, now(), now(), 1)",
            id=order_id,
            number=str(payload.get("document_number") or f"TO-{uuid.uuid4().hex[:12].upper()}"),
            date=_as_date(payload["transaction_date"]) if payload.get("transaction_date") else None,
            memo=payload.get("memo"),
            from_location=_as_uuid(payload.get("from_location_id"), field="from_location_id"),
            to_location=_as_uuid(payload.get("to_location_id"), field="to_location_id"),
            ownership=normalise_incoterm(payload.get("in_transit_ownership")),
            price=quantize(payload["transfer_price"]) if payload.get("transfer_price") is not None else None,
        )
        for index, line in enumerate(lines, start=1):
            await self._exec(
                "INSERT INTO inventory_ledger.transfer_order_line (id, tenant_id, transfer_order_id, line_number, item_id, uom_id, qty_requested, bin_from_id, bin_to_id, lot_id, serial_ids, required_by_date, created_at, updated_at, version) "
                "VALUES (:id, :tenant_id, :header, :line, :item, :uom, :qty, :bin_from, :bin_to, :lot, :serials, :required, now(), now(), 1)",
                id=uuid.uuid4(),
                header=order_id,
                line=index,
                item=_as_uuid(line.get("item_id"), field="item_id"),
                uom=_as_uuid(line["uom_id"], field="uom_id") if line.get("uom_id") else None,
                qty=quantize(line.get("qty_requested")),
                bin_from=_as_uuid(line["bin_from_id"], field="bin_from_id") if line.get("bin_from_id") else None,
                bin_to=_as_uuid(line["bin_to_id"], field="bin_to_id") if line.get("bin_to_id") else None,
                lot=_as_uuid(line["lot_id"], field="lot_id") if line.get("lot_id") else None,
                serials=[_as_uuid(value, field="serial_id") for value in line.get("serial_ids") or []] or None,
                required=_as_date(line["required_by_date"]) if line.get("required_by_date") else None,
            )
        return await self.get_document("transfer_order", order_id)

    async def submit_transfer_order(self, order_id: uuid.UUID | str) -> dict[str, Any]:
        order_uuid = _as_uuid(order_id, field="transfer_order_id")
        header = await self._one(
            "SELECT status FROM inventory_ledger.transfer_order WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=order_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer order not found")
        if header["status"] != "DRAFT":
            raise InvalidStateTransition("only a DRAFT transfer order can be submitted")
        await self._exec(
            "UPDATE inventory_ledger.transfer_order SET status = 'PENDING_APPROVAL', updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=order_uuid,
        )
        return await self.get_document("transfer_order", order_uuid)

    async def approve_transfer_order(self, order_id: uuid.UUID | str) -> dict[str, Any]:
        order_uuid = _as_uuid(order_id, field="transfer_order_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.transfer_order WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=order_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer order not found")
        if header["status"] not in {"DRAFT", "PENDING_APPROVAL"}:
            raise InvalidStateTransition("transfer order cannot be approved from its current state")
        lines = await self._doc_lines("transfer_order_line", "transfer_order_id", order_uuid)
        if not lines:
            raise ValidationFailed("transfer order has no lines")
        status_id = await self._default_status_id()
        commitment_ids: list[str] = []
        for line in lines:
            # D-04 / NetSuite: only available stock can be committed to a transfer order.
            commitment = await self.commit(
                {
                    "source_type": "TRANSFER_ORDER",
                    "source_line_ref": f"{order_uuid}:{line['line_number']}",
                    "item_id": line["item_id"],
                    "location_id": header["from_location_id"],
                    "inventory_status_id": status_id,
                    "ownership": "OWNED",
                    "qty": line["qty_requested"],
                    "required_by_date": line["required_by_date"],
                },
                idempotency_key=f"to-commit:{order_uuid}:{line['line_number']}",
            )
            commitment_ids.append(commitment["commitment_id"])
            # D-02: approval raises destination on-order by the full requested qty.
            await self._adjust_on_order(
                item_id=line["item_id"],
                location_id=header["to_location_id"],
                status_id=status_id,
                ownership="OWNED",
                delta=Decimal(str(line["qty_requested"])),
            )
        await self._exec(
            "UPDATE inventory_ledger.transfer_order SET status = 'APPROVED', fulfilment_status = 'PENDING', receipt_status = 'PENDING', approved_at = now(), updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=order_uuid,
        )
        await self._emit(
            "to.approved",
            aggregate_id=order_uuid,
            payload={"transfer_order_id": str(order_uuid), "commitment_ids": commitment_ids},
        )
        return {"status": "APPROVED", "commitment_ids": commitment_ids}

    async def fulfil_transfer_order(
        self, order_id: uuid.UUID | str, lines: Sequence[Mapping[str, Any]], *, idempotency_key: str
    ) -> dict[str, Any]:
        order_uuid = _as_uuid(order_id, field="transfer_order_id")
        if idempotency_key:
            existing_txn = await self._one(
                "SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND idempotency_key = :key",
                key=idempotency_key,
            )
            if existing_txn is not None:
                return {
                    "transaction_id": str(existing_txn["id"]),
                    "ledger_sequence": int(existing_txn["ledger_sequence"]),
                    "staged": [],
                    "replayed": True,
                }
        header = await self._one(
            "SELECT * FROM inventory_ledger.transfer_order WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=order_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer order not found")
        if header["status"] != "APPROVED":
            raise InvalidStateTransition(
                f"transfer order is {header['status']}; only an APPROVED order can be fulfilled"
            )
        if not lines:
            raise ValidationFailed("at least one transfer-order line is required for fulfilment")
        mode = self._transit_mode(header)
        status_id = await self._default_status_id()
        by_number = {
            int(line["line_number"]): line
            for line in await self._doc_lines("transfer_order_line", "transfer_order_id", order_uuid)
        }
        seen: set[int] = set()
        planned: list[tuple[int, Decimal, dict[str, Any]]] = []
        movements: list[dict[str, Any]] = []
        for requested in lines:
            line_number = int(requested.get("line_number") or 0)
            if line_number in seen:
                raise ValidationFailed(f"transfer-order line {line_number} was requested more than once")
            seen.add(line_number)
            line = by_number.get(line_number)
            if line is None:
                raise ValidationFailed(f"transfer order line {line_number} not found")
            requested_qty = Decimal(str(line["qty_requested"]))
            raw_qty = requested.get("qty")
            qty = requested_qty if raw_qty is None else quantize(raw_qty)
            # D-04: whole-line processing only — a line is fulfilled in full at one time.
            if qty != requested_qty:
                raise ValidationFailed(
                    f"transfer-order line {line_number} must be fulfilled in full: "
                    f"qty_requested={requested_qty}, requested={qty}",
                    details={
                        "line_number": line_number,
                        "qty_requested": format(requested_qty, "f"),
                        "qty": format(qty, "f"),
                    },
                )
            if (
                bool(line["is_closed"])
                or Decimal(str(line["qty_fulfilled"])) != 0
                or Decimal(str(line["qty_in_transit"])) != 0
                or Decimal(str(line["qty_received"])) != 0
            ):
                raise InvalidStateTransition(f"transfer-order line {line_number} is already fulfilled or closed")
            commitment = await self._open_line_commitment(order_uuid, line)
            if commitment is None:
                raise InvalidStateTransition(f"no open commitment for transfer-order line {line_number}")
            if (
                outstanding_qty(
                    commitment["qty_committed"], commitment["qty_fulfilled"], commitment["released_qty"]
                )
                < requested_qty
            ):
                raise InvalidStateTransition(
                    f"commitment for transfer-order line {line_number} is short of qty_requested"
                )
            serial_ids = list(line.get("serial_ids") or [])
            if serial_ids and Decimal(len(serial_ids)) != qty:
                raise ValidationFailed("serialized transfer-order qty must equal the number of serial_ids")
            holder = self._transit_holder(header, line)
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": header["from_location_id"],
                    "inventory_status_id": status_id,
                    "ownership": "OWNED",
                    "qty_class": "ON_HAND",
                    "lot_id": line["lot_id"],
                    "qty": -qty,
                    "movement_type": "TO_FULFILLMENT",
                    "source_line_ref": str(line_number),
                    "details": self._movement_details(
                        serial_ids=serial_ids,
                        lot_id=line["lot_id"],
                        bin_id=line["bin_from_id"],
                        status_id=status_id,
                        ownership="OWNED",
                        qty=-qty,
                    ),
                }
            )
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": holder,
                    "inventory_status_id": status_id,
                    "ownership": "OWNED",
                    "qty_class": "IN_TRANSIT",
                    "lot_id": line["lot_id"],
                    "qty": qty,
                    "movement_type": "TO_FULFILLMENT",
                    "source_line_ref": str(line_number),
                    "details": self._movement_details(
                        serial_ids=serial_ids,
                        lot_id=line["lot_id"],
                        bin_id=None,
                        status_id=status_id,
                        ownership="OWNED",
                        qty=qty,
                    ),
                }
            )
            planned.append((line_number, qty, line))
        result = await self.ledger.post(
            {
                "posting_type": "T-10",
                "transaction_date": header["transaction_date"] or utc_now().date().isoformat(),
                "source_doc_type": "TRANSFER_ORDER",
                "source_doc_id": order_uuid,
                "idempotency_key": idempotency_key,
                "movements": movements,
            }
        )
        txn_uuid = _as_uuid(result["transaction_id"], field="transaction_id")
        staged: list[dict[str, Any]] = []
        commitment_ids: list[str] = []
        for line_number, qty, line in planned:
            holder = self._transit_holder(header, line)
            commitment = await self._open_line_commitment(order_uuid, line)
            if commitment is None:
                raise InvalidStateTransition(f"no open commitment for transfer-order line {line_number}")
            value = Decimal(
                str(
                    await self._scalar(
                        "SELECT COALESCE(SUM(value_base), 0) FROM inventory_ledger.inventory_transaction_line "
                        "WHERE tenant_id = :tenant_id AND inventory_transaction_id = :txn "
                        "AND qty_class = 'IN_TRANSIT' AND source_line_ref = :ref",
                        txn=txn_uuid,
                        ref=str(line_number),
                    )
                    or 0
                )
            )
            updated = await self._exec(
                "UPDATE inventory_ledger.transfer_order_line SET qty_fulfilled = qty_requested, "
                "qty_in_transit = qty_requested, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id AND qty_fulfilled = 0 AND is_closed = false",
                id=line["id"],
            )
            if not int(getattr(updated, "rowcount", 0) or 0):
                raise InvalidStateTransition(
                    f"transfer-order line {line_number} changed while fulfilling the order"
                )
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_in_transit
                    (id, tenant_id, transfer_order_line_id, item_id, from_location_id, to_location_id,
                     qty_in_transit, value_base, fulfilled_at, expected_receipt_date, status,
                     in_transit_ownership, holder_location_id, created_at, updated_at, version)
                VALUES (:id, :tenant_id, :line, :item, :from_location, :to_location, :qty, :value, now(),
                        :expected, 'IN_TRANSIT', :ownership, :holder, now(), now(), 1)
                ON CONFLICT (tenant_id, transfer_order_line_id) DO UPDATE SET
                    qty_in_transit = EXCLUDED.qty_in_transit, value_base = EXCLUDED.value_base,
                    fulfilled_at = EXCLUDED.fulfilled_at, expected_receipt_date = EXCLUDED.expected_receipt_date,
                    status = 'IN_TRANSIT', in_transit_ownership = EXCLUDED.in_transit_ownership,
                    holder_location_id = EXCLUDED.holder_location_id, updated_at = now(),
                    version = inventory_ledger.inventory_in_transit.version + 1
                """,
                id=uuid.uuid4(),
                line=line["id"],
                item=line["item_id"],
                from_location=header["from_location_id"],
                to_location=header["to_location_id"],
                qty=qty,
                value=value,
                expected=line["required_by_date"],
                ownership=mode,
                holder=holder,
            )
            await self._insert_stage_link(
                order_uuid, line, role="FULFILL", transaction_id=txn_uuid, qty=qty
            )
            consumed = await self._consume_commitment_row(
                commitment,
                qty,
                transaction_id=txn_uuid,
                serial_ids=line.get("serial_ids") or None,
                reason="transfer order fulfilment",
            )
            commitment_ids.append(str(consumed["commitment_id"]))
            staged.append(
                {
                    "line_number": line_number,
                    "qty": _jsonable(qty),
                    "in_transit_location_id": str(holder),
                    "in_transit_value_base": _jsonable(value),
                    "stage_role": "FULFILL",
                }
            )
        counts = await self._line_counts(order_uuid)
        all_fulfilled = counts["total"] > 0 and counts["fulfilled"] == counts["total"]
        new_status = "FULFILLED" if all_fulfilled else "APPROVED"
        new_fulfilment = "FULFILLED" if all_fulfilled else "PARTIALLY_FULFILLED"
        await self._exec(
            "UPDATE inventory_ledger.transfer_order SET status = :status, fulfilment_status = :fulfilment, "
            "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=order_uuid,
            status=new_status,
            fulfilment=new_fulfilment,
        )
        await self._emit(
            "to.fulfilled",
            aggregate_id=order_uuid,
            payload={
                "transfer_order_id": str(order_uuid),
                "transaction_id": result["transaction_id"],
                "lines": staged,
            },
        )
        return {
            "transaction_id": result["transaction_id"],
            "ledger_sequence": result.get("ledger_sequence"),
            "staged": staged,
            "status": new_status,
            "fulfilment_status": new_fulfilment,
            "commitment_ids": commitment_ids,
        }

    async def receive_transfer_order(
        self, order_id: uuid.UUID | str, lines: Sequence[Mapping[str, Any]], *, idempotency_key: str
    ) -> dict[str, Any]:
        order_uuid = _as_uuid(order_id, field="transfer_order_id")
        if idempotency_key:
            existing_txn = await self._one(
                "SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND idempotency_key = :key",
                key=idempotency_key,
            )
            if existing_txn is not None:
                return {
                    "transaction_id": str(existing_txn["id"]),
                    "ledger_sequence": int(existing_txn["ledger_sequence"]),
                    "received": [],
                    "replayed": True,
                }
        header = await self._one(
            "SELECT * FROM inventory_ledger.transfer_order WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=order_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer order not found")
        if header["status"] not in {"APPROVED", "FULFILLED"}:
            raise InvalidStateTransition(
                f"transfer order is {header['status']}; a receipt needs an APPROVED or FULFILLED order"
            )
        if not lines:
            raise ValidationFailed("at least one transfer-order line is required for receipt")
        status_id = await self._default_status_id()
        by_number = {
            int(line["line_number"]): line
            for line in await self._doc_lines("transfer_order_line", "transfer_order_id", order_uuid)
        }
        seen: set[int] = set()
        planned: list[tuple[int, Decimal, dict[str, Any]]] = []
        movements: list[dict[str, Any]] = []
        for requested in lines:
            line_number = int(requested.get("line_number") or 0)
            if line_number in seen:
                raise ValidationFailed(f"transfer-order line {line_number} was requested more than once")
            seen.add(line_number)
            line = by_number.get(line_number)
            if line is None:
                raise ValidationFailed(f"transfer order line {line_number} not found")
            requested_qty = Decimal(str(line["qty_requested"]))
            raw_qty = requested.get("qty")
            qty = requested_qty if raw_qty is None else quantize(raw_qty)
            if qty != requested_qty:
                raise ValidationFailed(
                    f"transfer-order line {line_number} must be received in full: "
                    f"qty_requested={requested_qty}, requested={qty}",
                    details={
                        "line_number": line_number,
                        "qty_requested": format(requested_qty, "f"),
                        "qty": format(qty, "f"),
                    },
                )
            if bool(line["is_closed"]):
                raise InvalidStateTransition(f"transfer-order line {line_number} is closed")
            if (
                Decimal(str(line["qty_fulfilled"])) != requested_qty
                or Decimal(str(line["qty_received"])) != 0
                or Decimal(str(line["qty_in_transit"])) != requested_qty
            ):
                raise InvalidStateTransition(
                    f"transfer-order line {line_number} is not fully in transit and unreceived"
                )
            serial_ids = list(line.get("serial_ids") or [])
            if serial_ids and Decimal(len(serial_ids)) != qty:
                raise ValidationFailed("serialized transfer-order qty must equal the number of serial_ids")
            holder = self._transit_holder(header, line)
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": holder,
                    "inventory_status_id": status_id,
                    "ownership": "OWNED",
                    "qty_class": "IN_TRANSIT",
                    "lot_id": line["lot_id"],
                    "qty": -qty,
                    "movement_type": "TO_RECEIPT",
                    "source_line_ref": str(line_number),
                    "details": self._movement_details(
                        serial_ids=serial_ids,
                        lot_id=line["lot_id"],
                        bin_id=None,
                        status_id=status_id,
                        ownership="OWNED",
                        qty=-qty,
                    ),
                }
            )
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": header["to_location_id"],
                    "inventory_status_id": status_id,
                    "ownership": "OWNED",
                    "qty_class": "ON_HAND",
                    "lot_id": line["lot_id"],
                    "qty": qty,
                    "movement_type": "TO_RECEIPT",
                    "source_line_ref": str(line_number),
                    "details": self._movement_details(
                        serial_ids=serial_ids,
                        lot_id=line["lot_id"],
                        bin_id=line["bin_to_id"],
                        status_id=status_id,
                        ownership="OWNED",
                        qty=qty,
                    ),
                }
            )
            planned.append((line_number, qty, line))
        result = await self.ledger.post(
            {
                "posting_type": "T-11",
                "transaction_date": header["transaction_date"] or utc_now().date().isoformat(),
                "source_doc_type": "TRANSFER_ORDER",
                "source_doc_id": order_uuid,
                "idempotency_key": idempotency_key,
                "movements": movements,
            }
        )
        txn_uuid = _as_uuid(result["transaction_id"], field="transaction_id")
        received: list[dict[str, Any]] = []
        for line_number, qty, line in planned:
            updated = await self._exec(
                "UPDATE inventory_ledger.transfer_order_line SET qty_received = qty_requested, "
                "qty_in_transit = 0, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id AND qty_received = 0 "
                "AND qty_fulfilled = qty_requested AND qty_in_transit = qty_requested",
                id=line["id"],
            )
            if not int(getattr(updated, "rowcount", 0) or 0):
                raise InvalidStateTransition(
                    f"transfer-order line {line_number} changed while receiving the order"
                )
            # M-16: the last receipt moves the projection to RECEIVED (qty 0, value 0).
            await self._exec(
                "UPDATE inventory_ledger.inventory_in_transit SET qty_in_transit = 0, value_base = 0, "
                "status = 'RECEIVED', updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND transfer_order_line_id = :line",
                line=line["id"],
            )
            await self._insert_stage_link(
                order_uuid, line, role="RECEIPT", transaction_id=txn_uuid, qty=qty
            )
            # D-02: receipt adds destination on-hand and lowers destination on-order.
            await self._adjust_on_order(
                item_id=line["item_id"],
                location_id=header["to_location_id"],
                status_id=status_id,
                ownership="OWNED",
                delta=-qty,
            )
            received.append(
                {
                    "line_number": line_number,
                    "qty": _jsonable(qty),
                    "stage_role": "RECEIPT",
                }
            )
        counts = await self._line_counts(order_uuid)
        all_fulfilled = counts["total"] > 0 and counts["fulfilled"] == counts["total"]
        all_received = counts["total"] > 0 and counts["received"] == counts["total"]
        receipt_status = "RECEIVED" if all_received else "PARTIALLY_RECEIVED"
        new_status = "FULFILLED" if all_fulfilled else "APPROVED"
        new_fulfilment = "FULFILLED" if all_fulfilled else "PARTIALLY_FULFILLED"
        await self._exec(
            "UPDATE inventory_ledger.transfer_order SET status = :status, fulfilment_status = :fulfilment, "
            "receipt_status = :receipt, updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND id = :id",
            id=order_uuid,
            status=new_status,
            fulfilment=new_fulfilment,
            receipt=receipt_status,
        )
        await self._emit(
            "to.received",
            aggregate_id=order_uuid,
            payload={
                "transfer_order_id": str(order_uuid),
                "transaction_id": result["transaction_id"],
                "lines": received,
                "receipt_status": receipt_status,
            },
        )
        return {
            "transaction_id": result["transaction_id"],
            "ledger_sequence": result.get("ledger_sequence"),
            "received": received,
            "status": new_status,
            "receipt_status": receipt_status,
        }

    async def _release_open_order_side_effects(
        self, order_uuid: uuid.UUID, header: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], *, reason: str
    ) -> dict[str, Any]:
        """Shared close/cancel writer: qty_closed, commitment release and on-order release."""
        status_id = await self._default_status_id()
        total_closed = QTY_ZERO
        total_on_order = QTY_ZERO
        released: list[str] = []
        for line in lines:
            requested = Decimal(str(line["qty_requested"]))
            fulfilled = Decimal(str(line["qty_fulfilled"]))
            received = Decimal(str(line["qty_received"]))
            closed_qty = requested - fulfilled
            open_on_order = requested - received
            await self._exec(
                "UPDATE inventory_ledger.transfer_order_line SET qty_closed = :closed, is_closed = true, "
                "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
                id=line["id"],
                closed=closed_qty,
            )
            total_closed += closed_qty
            total_on_order += open_on_order
            if closed_qty > 0:
                commitment = await self._open_line_commitment(order_uuid, line)
                if commitment is not None:
                    outstanding = outstanding_qty(
                        commitment["qty_committed"], commitment["qty_fulfilled"], commitment["released_qty"]
                    )
                    if outstanding > 0:
                        await self.release_commitment(commitment["id"], qty=None, reason=reason)
                        released.append(str(commitment["id"]))
        if total_on_order > 0:
            # On-order sits at the destination for the default AVAILABLE/OWNED key (D-02).
            remaining = total_on_order
            for line in lines:
                open_qty = Decimal(str(line["qty_requested"])) - Decimal(str(line["qty_received"]))
                if open_qty <= 0:
                    continue
                await self._adjust_on_order(
                    item_id=line["item_id"],
                    location_id=header["to_location_id"],
                    status_id=status_id,
                    ownership="OWNED",
                    delta=-open_qty,
                )
                remaining -= open_qty
        return {
            "qty_closed": _jsonable(total_closed),
            "released_on_order": _jsonable(total_on_order),
            "released_commitments": released,
        }

    async def close_transfer_order(self, order_id: uuid.UUID | str, *, reason: str | None = None) -> dict[str, Any]:
        order_uuid = _as_uuid(order_id, field="transfer_order_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.transfer_order WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=order_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer order not found")
        if header["status"] == "CLOSED":
            return {"status": "CLOSED", "closed_at": _jsonable(header["closed_at"]), "replayed": True}
        if header["status"] not in {"APPROVED", "FULFILLED"}:
            raise InvalidStateTransition(
                f"transfer order is {header['status']}; only an APPROVED or FULFILLED order can be closed"
            )
        lines = await self._doc_lines("transfer_order_line", "transfer_order_id", order_uuid)
        in_transit_lines = [int(line["line_number"]) for line in lines if Decimal(str(line["qty_in_transit"])) > 0]
        if in_transit_lines:
            raise InvalidStateTransition(
                "cannot close a transfer order while quantity is in transit on lines "
                f"{in_transit_lines}; receive it first"
            )
        released = await self._release_open_order_side_effects(
            order_uuid, header, lines, reason=reason or "transfer order closed"
        )
        await self._exec(
            "UPDATE inventory_ledger.transfer_order SET status = 'CLOSED', receipt_status = 'CLOSED', "
            "closed_at = now(), updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=order_uuid,
        )
        await self._emit(
            "to.closed",
            aggregate_id=order_uuid,
            payload={
                "transfer_order_id": str(order_uuid),
                "reason": reason,
                "qty_closed": released["qty_closed"],
                "released_commitments": released["released_commitments"],
            },
        )
        return {"status": "CLOSED", **released}

    async def cancel_transfer_order(self, order_id: uuid.UUID | str, *, reason: str | None = None) -> dict[str, Any]:
        order_uuid = _as_uuid(order_id, field="transfer_order_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.transfer_order WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=order_uuid,
        )
        if header is None:
            raise TransactionNotFound("transfer order not found")
        if header["status"] == "CANCELLED":
            return {"status": "CANCELLED", "replayed": True}
        if header["status"] == "CLOSED":
            raise InvalidStateTransition("a closed transfer order cannot be cancelled")
        lines = await self._doc_lines("transfer_order_line", "transfer_order_id", order_uuid)
        if any(Decimal(str(line["qty_in_transit"])) > 0 for line in lines):
            raise InvalidStateTransition(
                "cannot cancel a transfer order while quantity is in transit; receive it first"
            )
        if any(Decimal(str(line["qty_received"])) > 0 for line in lines):
            raise InvalidStateTransition(
                "cannot cancel a transfer order after a receipt; close the remaining lines instead"
            )
        released: dict[str, Any] = {
            "qty_closed": "0",
            "released_on_order": "0",
            "released_commitments": [],
        }
        if header["status"] in {"APPROVED", "FULFILLED"}:
            released = await self._release_open_order_side_effects(
                order_uuid, header, lines, reason=reason or "transfer order cancelled"
            )
        else:
            await self._exec(
                "UPDATE inventory_ledger.transfer_order_line SET is_closed = true, updated_at = now(), "
                "version = version + 1 WHERE tenant_id = :tenant_id AND transfer_order_id = :id",
                id=order_uuid,
            )
        await self._exec(
            "UPDATE inventory_ledger.transfer_order SET status = 'CANCELLED', updated_at = now(), "
            "version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=order_uuid,
        )
        await self._emit(
            "to.cancelled",
            aggregate_id=order_uuid,
            payload={
                "transfer_order_id": str(order_uuid),
                "reason": reason,
                "qty_closed": released["qty_closed"],
                "released_commitments": released["released_commitments"],
            },
        )
        return {"status": "CANCELLED", **released}

    # -- fulfilments / returns ----------------------------------------------------------------
    async def post_fulfillment(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        """T-12 fulfilment: issue on-hand and consume any referenced commitments (D-03).

        A line may carry ``commitment_id``; its qty is validated against the outstanding commitment
        before anything is posted. After the posting the commitment's ``qty_fulfilled`` grows, its
        active allocations are retired/reduced, and ``inventory_balance.qty_committed`` is re-derived.
        """
        lines = list(payload.get("lines") or [])
        if not lines:
            raise ValidationFailed("at least one fulfilment line is required")
        # Replay safety: a retried request with the same Idempotency-Key returns the existing T-12
        # without topping up/consuming the commitments a second time.
        if idempotency_key:
            existing_txn = await self._one(
                "SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND idempotency_key = :key",
                key=idempotency_key,
            )
            if existing_txn is not None:
                return {
                    "transaction_id": str(existing_txn["id"]),
                    "fulfilled_qty": _jsonable(
                        sum((quantize(line.get("qty")) for line in lines), QTY_ZERO)
                    ),
                    "backordered_qty": "0",
                    "commitments": [],
                    "replayed": True,
                }
        movements: list[dict[str, Any]] = []
        status_id = await self._default_status_id()
        # (commitment row, qty, serial ids) in first-seen order, aggregated per commitment.
        pending: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for index, line in enumerate(lines, start=1):
            qty = quantize(line.get("qty"))
            if qty <= 0:
                raise ValidationFailed("fulfil qty must be > 0")
            item_id = _as_uuid(line.get("item_id"), field="item_id")
            location_id = _as_uuid(line.get("location_id"), field="location_id")
            line_status_id = _as_uuid(
                line.get("inventory_status_id") or status_id, field="inventory_status_id"
            )
            ownership = str(line.get("ownership") or "OWNED").upper()
            serial_ids = list(line.get("serial_ids") or [])
            commitment_key = None
            if line.get("commitment_id"):
                commitment_uuid = _as_uuid(line["commitment_id"], field="commitment_id")
                loaded = await self._one(
                    "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
                    id=commitment_uuid,
                )
                if loaded is None:
                    raise TransactionNotFound("commitment not found")
                if str(loaded["status"]) in {"FULFILLED", "RELEASED"}:
                    raise InvalidStateTransition(f"commitment is already {loaded['status']}")
                if (
                    str(loaded["item_id"]) != str(item_id)
                    or str(loaded["location_id"]) != str(location_id)
                    or str(loaded["inventory_status_id"]) != str(line_status_id)
                    or str(loaded["ownership"]).upper() != ownership
                ):
                    raise ValidationFailed(
                        "fulfilment line does not match the commitment's stock key (item/location/status/ownership)"
                    )
                commitment_key = str(commitment_uuid)
                if commitment_key not in pending:
                    pending[commitment_key] = {"row": loaded, "qty": QTY_ZERO, "serial_ids": []}
                    order.append(commitment_key)
                pending[commitment_key]["qty"] += qty
                pending[commitment_key]["serial_ids"].extend(serial_ids)
            if serial_ids:
                if qty != Decimal(len(serial_ids)):
                    raise ValidationFailed("serialized fulfillment qty must equal the number of serial_ids")
                details = [
                    {
                        "bin_id": line.get("bin_id"),
                        "lot_id": line.get("lot_id"),
                        "serial_id": serial_id,
                        "inventory_status_id": line_status_id,
                        "ownership": ownership,
                        "qty": "-1",
                    }
                    for serial_id in serial_ids
                ]
            else:
                details = None
            movements.append(
                {
                    "item_id": item_id,
                    "location_id": location_id,
                    "inventory_status_id": line_status_id,
                    "ownership": ownership,
                    "bin_id": line.get("bin_id"),
                    "lot_id": line.get("lot_id"),
                    "qty": -qty,
                    "movement_type": "FULFILLMENT",
                    "source_line_ref": str(index),
                    "details": details,
                }
            )
        # Validate commitment quantities before posting: over-fulfilment is rejected with no T-12.
        for key in order:
            entry = pending[key]
            row = entry["row"]
            outstanding = outstanding_qty(row["qty_committed"], row["qty_fulfilled"], row["released_qty"])
            if entry["qty"] > outstanding:
                raise ValidationFailed(
                    "fulfil quantity exceeds outstanding commitment",
                    details={
                        "commitment_id": key,
                        "outstanding": format(outstanding, "f"),
                        "qty": format(entry["qty"], "f"),
                    },
                )
        # Review 11 MAJOR-1: top up backordered allocations against the PRE-posting on-hand positions,
        # so a restocked backorder can be fulfilled without an explicit reallocate. The T-12 below then
        # decrements on-hand and _consume_commitment_row retires the (now sufficient) allocations; any
        # remainder the pre-posting free stock could not cover is consumed from the backorder itself.
        for key in order:
            entry = pending[key]
            row = entry["row"]
            allocated = await self._active_allocated(row["id"])
            if allocated < entry["qty"]:
                await self._write_allocations(
                    row["id"],
                    entry["qty"] - allocated,
                    item_id=row["item_id"],
                    location_id=row["location_id"],
                    status_id=row["inventory_status_id"],
                    ownership=str(row["ownership"]),
                )
        result = await self.ledger.post(
            {
                "posting_type": "T-12",
                "transaction_date": payload.get("transaction_date") or utc_now().date().isoformat(),
                "external_ref": payload.get("external_ref"),
                "source_doc_type": "ORDER_FULFILLMENT",
                "idempotency_key": idempotency_key,
                "movements": movements,
            }
        )
        backordered = QTY_ZERO
        consumed: list[dict[str, Any]] = []
        for key in order:
            entry = pending[key]
            consumed_row = await self._consume_commitment_row(
                entry["row"],
                entry["qty"],
                transaction_id=result["transaction_id"],
                serial_ids=entry["serial_ids"] or None,
                reason="fulfilment",
            )
            consumed.append(consumed_row)
            backordered += Decimal(str(consumed_row["qty_backordered"]))
        # R1 (OPEN-DECISIONS): an under-restocked backorder fulfilment can consume stock that was
        # allocated to a lower-priority commitment, leaving active allocations > on-hand and
        # qty_backordered under-reported until a manual reallocate. NetSuite: "The total Quantity
        # Committed of all orders cannot exceed the Quantity On Hand." Rebuild allocations for an
        # affected stock key in priority order when (and only when) it is over-allocated.
        seen_stock_keys: set[tuple[str, str, str, str]] = set()
        for key in order:
            entry = pending[key]
            srow = entry["row"]
            stock_key = (
                str(srow["item_id"]), str(srow["location_id"]),
                str(srow["inventory_status_id"]), str(srow["ownership"]).upper(),
            )
            if stock_key in seen_stock_keys:
                continue
            seen_stock_keys.add(stock_key)
            item_value, location_value, status_value, ownership_value = stock_key
            key_params = {
                "item": _as_uuid(item_value, field="item_id"),
                "location": _as_uuid(location_value, field="location_id"),
                "status": _as_uuid(status_value, field="inventory_status_id"),
                "ownership": ownership_value,
            }
            active_allocated = await self._scalar(
                "SELECT COALESCE(SUM(a.qty), 0) FROM inventory_ledger.inventory_commitment_allocation a "
                "JOIN inventory_ledger.inventory_commitment c ON c.tenant_id = a.tenant_id AND c.id = a.commitment_id "
                "WHERE a.tenant_id = :tenant_id AND a.released_at IS NULL AND c.item_id = :item "
                "AND c.location_id = :location AND c.inventory_status_id = :status AND c.ownership = :ownership",
                **key_params,
            )
            on_hand = await self._scalar(
                "SELECT COALESCE(SUM(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant_id AND item_id = :item AND location_id = :location "
                "AND inventory_status_id = :status AND ownership = :ownership AND qty_class = 'ON_HAND'",
                **key_params,
            )
            if Decimal(str(active_allocated)) > Decimal(str(on_hand)):
                await self.reallocate(
                    {
                        "item_id": item_value,
                        "location_id": location_value,
                        "inventory_status_id": status_value,
                        "ownership": ownership_value,
                    },
                    idempotency_key=(
                        f"auto-reallocate:{result['transaction_id']}:{item_value}:{location_value}:"
                        f"{status_value}:{ownership_value}"
                    ),
                )
        await self._emit(
            "inventory.fulfilled",
            aggregate_id=result["transaction_id"],
            payload={
                "transaction_id": result["transaction_id"],
                "backordered_qty": _jsonable(backordered),
                "commitments": [entry["commitment_id"] for entry in consumed],
            },
        )
        return {
            "transaction_id": result["transaction_id"],
            "fulfilled_qty": _jsonable(sum((quantize(line.get("qty")) for line in lines), QTY_ZERO)),
            "backordered_qty": _jsonable(backordered),
            "commitments": consumed,
        }

    async def post_return(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        lines = payload.get("lines") or []
        status_id = await self._default_status_id()
        # BUG-025: T-13 is a positive return receipt; reject zero/negative quantities before posting
        # so a negative return can never write stock out as a "return".
        for index, line in enumerate(lines, start=1):
            line_qty = quantize(line.get("qty"))
            if line_qty <= 0:
                raise ValidationFailed(
                    f"line {index}: return qty must be > 0",
                    details={"line_number": index, "field": "qty"},
                )
        movements = [
            {
                "item_id": _as_uuid(line.get("item_id"), field="item_id"),
                "location_id": _as_uuid(line.get("location_id"), field="location_id"),
                "inventory_status_id": _as_uuid(
                    line.get("inventory_status_id") or status_id, field="inventory_status_id"
                ),
                "ownership": str(line.get("ownership") or "OWNED"),
                "bin_id": line.get("bin_id"),
                "lot_id": line.get("lot_id"),
                "qty": quantize(line.get("qty")),
                "movement_type": "RETURN",
                "source_line_ref": str(index),
            }
            for index, line in enumerate(lines, start=1)
        ]
        result = await self.ledger.post(
            {
                "posting_type": "T-13",
                "transaction_date": payload.get("transaction_date") or utc_now().date().isoformat(),
                "external_ref": payload.get("external_ref"),
                "source_doc_type": "ORDER_RETURN",
                "idempotency_key": idempotency_key,
                "movements": movements,
            }
        )
        return {"transaction_id": result["transaction_id"]}

    # -- pre-post document edits (FS-04 PATCH operations) --------------------------------------
    DOCUMENT_EDIT_RULES: dict[str, dict[str, Any]] = {
        "inventory_adjustment": {
            "table": "inventory_adjustment",
            "line_table": "inventory_adjustment_line",
            "header_column": "inventory_adjustment_id",
            "allowed_statuses": ("DRAFT", "PENDING_APPROVAL", "APPROVED"),
            "field_whitelist": ("memo", "transaction_date", "reason_code_id", "adjustment_source"),
            "line_statuses": ("DRAFT",),
        },
        "inventory_worksheet": {
            "table": "inventory_worksheet",
            "line_table": "inventory_worksheet_line",
            "header_column": "inventory_worksheet_id",
            "allowed_statuses": ("DRAFT", "PENDING_APPROVAL", "APPROVED"),
            "field_whitelist": ("memo", "transaction_date", "worksheet_type", "count_date", "default_account_ref"),
            "line_statuses": ("DRAFT",),
        },
        "inventory_transfer": {
            "table": "inventory_transfer",
            "line_table": "inventory_transfer_line",
            "header_column": "inventory_transfer_id",
            "allowed_statuses": ("DRAFT", "PENDING_APPROVAL", "APPROVED"),
            "field_whitelist": ("memo", "transaction_date"),
            "line_statuses": ("DRAFT",),
        },
        "transfer_order": {
            "table": "transfer_order",
            "line_table": "transfer_order_line",
            "header_column": "transfer_order_id",
            "allowed_statuses": ("DRAFT",),
            "field_whitelist": ("memo", "transaction_date", "in_transit_ownership", "transfer_price"),
            "line_statuses": ("DRAFT",),
        },
    }

    async def update_document(
        self,
        document: str,
        document_id: uuid.UUID | str,
        payload: Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Edit a pre-post document header/lines (FS-04 PATCH semantics, If-Match version guarded)."""
        from app.modules.inventory_ledger.errors import StaleVersion, ValidationFailed

        rule = self.DOCUMENT_EDIT_RULES.get(document)
        if rule is None:
            raise ValidationFailed("document type is not editable", details={"document": document})
        document_uuid = _as_uuid(document_id, field="id")
        header = await self._one(
            f"SELECT * FROM inventory_ledger.{rule['table']} WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("document not found")
        if expected_version is not None and int(header["version"]) != int(expected_version):
            raise StaleVersion(
                "document version does not match If-Match",
                details={"current_version": header["version"], "expected_version": expected_version},
            )
        if str(header["status"]) not in rule["allowed_statuses"]:
            raise InvalidStateTransition(
                f"document is {header['status']}; editable states are {list(rule['allowed_statuses'])}"
            )
        updates: dict[str, Any] = {}
        for field in rule["field_whitelist"]:
            if field not in payload:
                continue
            value = payload[field]
            if field in {"transaction_date", "count_date"}:
                value = _as_date(value) if value is not None else None
            elif field == "transfer_price":
                value = quantize(value) if value is not None else None
            elif field == "reason_code_id":
                value = _as_uuid(value, field=field) if value is not None else None
            elif field == "in_transit_ownership":
                value = str(value).upper()
            elif field == "adjustment_source":
                value = str(value).upper()
            elif field == "worksheet_type":
                value = normalise_worksheet_type(value)
            updates[field] = value
        validated_worksheet_lines: list[dict[str, Any]] | None = None
        if payload.get("lines") is not None:
            if str(header["status"]) not in rule["line_statuses"]:
                raise InvalidStateTransition(
                    "document lines can only be replaced while the document is DRAFT",
                    details={"status": header["status"]},
                )
            lines = payload["lines"]
            if not isinstance(lines, list) or not lines:
                raise ValidationFailed("lines must be a non-empty list when supplied")
            if document == "inventory_worksheet":
                # P4-5a: validate every replacement line BEFORE deleting the existing lines so a
                # rejected PATCH never leaves the worksheet line-less (even on a caller-managed tx).
                validated_worksheet_lines = await self._validated_worksheet_lines(lines)
            await self._exec(
                f"DELETE FROM inventory_ledger.{rule['line_table']} WHERE tenant_id = :tenant_id AND {rule['header_column']} = :id",
                id=document_uuid,
            )
            await self._insert_document_lines(
                document, document_uuid, lines, validated_worksheet_lines=validated_worksheet_lines
            )
        if updates:
            assignments = ", ".join(f"{field} = :{field}" for field in updates)
            await self._exec(
                f"UPDATE inventory_ledger.{rule['table']} SET {assignments}, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                id=document_uuid,
                **updates,
            )
        else:
            await self._exec(
                f"UPDATE inventory_ledger.{rule['table']} SET updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                id=document_uuid,
            )
        return await self.get_document(document, document_uuid)

    async def _insert_document_lines(
        self,
        document: str,
        header_id: uuid.UUID,
        lines: Sequence[Mapping[str, Any]],
        *,
        validated_worksheet_lines: list[dict[str, Any]] | None = None,
    ) -> None:
        if document == "inventory_adjustment":
            for index, line in enumerate(lines, start=1):
                await self._exec(
                    "INSERT INTO inventory_ledger.inventory_adjustment_line (id, tenant_id, inventory_adjustment_id, line_number, item_id, location_id, inventory_status_id, ownership, bin_id, lot_id, serial_id, uom_id, qty_delta, unit_cost, value_delta, reason_code_id, memo, created_at, updated_at, version) "
                    "VALUES (:id, :tenant_id, :header, :line, :item, :location, :status, :ownership, :bin, :lot, :serial, :uom, :qty, :cost, :value, :reason, :memo, now(), now(), 1)",
                    id=uuid.uuid4(),
                    header=header_id,
                    line=index,
                    item=_as_uuid(line.get("item_id"), field="item_id"),
                    location=_as_uuid(line.get("location_id"), field="location_id"),
                    status=_as_uuid(
                        line.get("inventory_status_id") or await self._default_status_id(), field="inventory_status_id"
                    ),
                    ownership=str(line.get("ownership") or "OWNED"),
                    bin=_as_uuid(line["bin_id"], field="bin_id") if line.get("bin_id") else None,
                    lot=_as_uuid(line["lot_id"], field="lot_id") if line.get("lot_id") else None,
                    serial=_as_uuid(line["serial_id"], field="serial_id") if line.get("serial_id") else None,
                    uom=_as_uuid(line["uom_id"], field="uom_id") if line.get("uom_id") else None,
                    qty=quantize(line.get("qty_delta")),
                    cost=quantize(line["unit_cost"]) if line.get("unit_cost") is not None else None,
                    value=quantize(line["value_delta"]) if line.get("value_delta") is not None else None,
                    reason=_as_uuid(line["reason_code_id"], field="reason_code_id")
                    if line.get("reason_code_id")
                    else None,
                    memo=line.get("memo"),
                )
        elif document == "inventory_worksheet":
            entries = validated_worksheet_lines
            if entries is None:
                entries = await self._validated_worksheet_lines(lines)
            for entry in entries:
                await self._insert_validated_worksheet_line(header_id, entry)
        elif document == "inventory_transfer":
            for index, line in enumerate(lines, start=1):
                await self._exec(
                    "INSERT INTO inventory_ledger.inventory_transfer_line (id, tenant_id, inventory_transfer_id, line_number, item_id, uom_id, qty, bin_from_id, bin_to_id, lot_id, serial_ids, inventory_status_id, ownership, created_at, updated_at, version) "
                    "VALUES (:id, :tenant_id, :header, :line, :item, :uom, :qty, :bin_from, :bin_to, :lot, :serials, :status, :ownership, now(), now(), 1)",
                    id=uuid.uuid4(),
                    header=header_id,
                    line=index,
                    item=_as_uuid(line.get("item_id"), field="item_id"),
                    uom=_as_uuid(line["uom_id"], field="uom_id") if line.get("uom_id") else None,
                    qty=quantize(line.get("qty")),
                    bin_from=_as_uuid(line["bin_from_id"], field="bin_from_id") if line.get("bin_from_id") else None,
                    bin_to=_as_uuid(line["bin_to_id"], field="bin_to_id") if line.get("bin_to_id") else None,
                    lot=_as_uuid(line["lot_id"], field="lot_id") if line.get("lot_id") else None,
                    serials=[_as_uuid(value, field="serial_id") for value in line.get("serial_ids") or []] or None,
                    status=_as_uuid(line["inventory_status_id"], field="inventory_status_id")
                    if line.get("inventory_status_id")
                    else None,
                    ownership=str(line.get("ownership") or "OWNED"),
                )
        elif document == "transfer_order":
            for index, line in enumerate(lines, start=1):
                await self._exec(
                    "INSERT INTO inventory_ledger.transfer_order_line (id, tenant_id, transfer_order_id, line_number, item_id, uom_id, qty_requested, bin_from_id, bin_to_id, lot_id, serial_ids, required_by_date, created_at, updated_at, version) "
                    "VALUES (:id, :tenant_id, :header, :line, :item, :uom, :qty, :bin_from, :bin_to, :lot, :serials, :required, now(), now(), 1)",
                    id=uuid.uuid4(),
                    header=header_id,
                    line=index,
                    item=_as_uuid(line.get("item_id"), field="item_id"),
                    uom=_as_uuid(line["uom_id"], field="uom_id") if line.get("uom_id") else None,
                    qty=quantize(line.get("qty_requested")),
                    bin_from=_as_uuid(line["bin_from_id"], field="bin_from_id") if line.get("bin_from_id") else None,
                    bin_to=_as_uuid(line["bin_to_id"], field="bin_to_id") if line.get("bin_to_id") else None,
                    lot=_as_uuid(line["lot_id"], field="lot_id") if line.get("lot_id") else None,
                    serials=[_as_uuid(value, field="serial_id") for value in line.get("serial_ids") or []] or None,
                    required=_as_date(line["required_by_date"]) if line.get("required_by_date") else None,
                )
        else:  # pragma: no cover - rules are exhaustive above
            raise ValidationFailed("document type is not editable", details={"document": document})

    async def approve_distribution(self, document_id: uuid.UUID | str) -> dict[str, Any]:
        """Distribution DRAFT → APPROVED (C-06): FS-03 target validation hook, no ledger rows yet."""
        from app.contracts.traceability import LocationResolver
        from app.modules.inventory_ledger.errors import InvalidStateTransition
        from app.modules.inventory_ledger.errors import ValidationFailed as _ValidationFailed

        document_uuid = _as_uuid(document_id, field="distribution_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_distribution WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("distribution not found")
        if str(header["status"]) == "APPROVED":
            return await self.get_document("inventory_distribution", document_uuid)
        if str(header["status"]) != "DRAFT":
            raise InvalidStateTransition(f"distribution is {header['status']}, expected DRAFT")
        lines = await self._doc_lines("inventory_distribution_line", "inventory_distribution_id", document_uuid)
        if not lines:
            raise _ValidationFailed("distribution has no lines")
        resolver = LocationResolver(self.session)
        errors: list[dict[str, Any]] = []
        for line in lines:
            validation = await resolver.validate_posting_position(
                self.tenant_id,
                item_id=line["item_id"],
                location_id=line["to_location_id"],
                bin_id=line.get("bin_id"),
                inventory_status_id=line.get("inventory_status_id"),
                ownership="OWNED",
            )
            if not validation["ok"]:
                errors.append({"line_number": line["line_number"], "errors": validation["errors"]})
        if errors:
            raise _ValidationFailed("distribution target validation failed", details={"lines": errors})
        await self._exec(
            "UPDATE inventory_ledger.inventory_distribution SET status = 'APPROVED', updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
        )
        return await self.get_document("inventory_distribution", document_uuid)

    # -- distributions ------------------------------------------------------------------------
    async def create_distribution(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        distribution_id = uuid.uuid4()
        await self._exec(
            "INSERT INTO inventory_ledger.inventory_distribution (id, tenant_id, document_number, status, transaction_date, memo, distribution_mode, bootstrap_mode, created_at, updated_at, version) "
            "VALUES (:id, :tenant_id, :number, 'DRAFT', :date, :memo, :mode, :bootstrap, now(), now(), 1)",
            id=distribution_id,
            number=str(payload.get("document_number") or f"DIST-{uuid.uuid4().hex[:12].upper()}"),
            date=_as_date(payload["transaction_date"]) if payload.get("transaction_date") else None,
            memo=payload.get("memo"),
            mode=str(payload.get("distribution_mode") or "SIMPLE"),
            bootstrap=bool(payload.get("bootstrap_mode", True)),
        )
        for index, line in enumerate(payload.get("lines") or [], start=1):
            await self._exec(
                "INSERT INTO inventory_ledger.inventory_distribution_line (id, tenant_id, inventory_distribution_id, line_number, item_id, to_location_id, inventory_status_id, bin_id, lot_id, serial_id, qty, unit_cost, created_at, updated_at, version) "
                "VALUES (:id, :tenant_id, :header, :line, :item, :to_location, :status, :bin, :lot, :serial, :qty, :cost, now(), now(), 1)",
                id=uuid.uuid4(),
                header=distribution_id,
                line=index,
                item=_as_uuid(line.get("item_id"), field="item_id"),
                to_location=_as_uuid(line.get("to_location_id"), field="to_location_id"),
                status=_as_uuid(
                    line.get("inventory_status_id") or await self._default_status_id(), field="inventory_status_id"
                ),
                bin=_as_uuid(line["bin_id"], field="bin_id") if line.get("bin_id") else None,
                lot=_as_uuid(line["lot_id"], field="lot_id") if line.get("lot_id") else None,
                serial=_as_uuid(line["serial_id"], field="serial_id") if line.get("serial_id") else None,
                qty=quantize(line.get("qty")),
                cost=quantize(line["unit_cost"]) if line.get("unit_cost") is not None else None,
            )
        return await self.get_document("inventory_distribution", distribution_id)

    async def post_distribution(self, document_id: uuid.UUID | str, *, idempotency_key: str) -> dict[str, Any]:
        document_uuid = _as_uuid(document_id, field="distribution_id")
        header = await self._one(
            "SELECT * FROM inventory_ledger.inventory_distribution WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=document_uuid,
        )
        if header is None:
            raise TransactionNotFound("distribution not found")
        sentinel = await self._one(
            "SELECT id FROM traceability.location WHERE tenant_id = :tenant_id AND is_unallocated LIMIT 1"
        )
        if sentinel is None:
            raise ValidationFailed("UNALLOCATED sentinel location not configured")
        lines = await self._doc_lines("inventory_distribution_line", "inventory_distribution_id", document_uuid)
        movements = []
        for line in lines:
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": sentinel["id"],
                    "inventory_status_id": line["inventory_status_id"],
                    "qty": -Decimal(str(line["qty"])),
                    "movement_type": "BOOTSTRAP_DISTRIBUTION",
                    "source_line_ref": str(line["line_number"]),
                }
            )
            movements.append(
                {
                    "item_id": line["item_id"],
                    "location_id": line["to_location_id"],
                    "inventory_status_id": line["inventory_status_id"],
                    "qty": Decimal(str(line["qty"])),
                    "movement_type": "BOOTSTRAP_DISTRIBUTION",
                    "source_line_ref": str(line["line_number"]),
                }
            )
        result = await self.ledger.post(
            {
                "posting_type": "T-09",
                "transaction_date": header["transaction_date"] or utc_now().date().isoformat(),
                "source_doc_type": "INVENTORY_DISTRIBUTION",
                "source_doc_id": document_uuid,
                "idempotency_key": idempotency_key,
                "allow_unallocated": True,
                "movements": movements,
            }
        )
        await self._exec(
            "UPDATE inventory_ledger.inventory_distribution SET status = 'POSTED', posted_transaction_id = :txn, posted_at = now(), updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=document_uuid,
            txn=result["transaction_id"],
        )
        await self._emit(
            "inventory.distributed",
            aggregate_id=document_uuid,
            payload={"distribution_id": str(document_uuid), "transaction_id": result["transaction_id"]},
        )
        return result

    # -- imports ------------------------------------------------------------------------------
    # -- imports (D-10 / R-01 / R-08 / M-21 / C-12) --------------------------------------------
    #: Allowed values from ``ck_import_type``; only ``IMPLEMENTED_IMPORT_TYPES`` are executed by this
    #: ledger import. Everything else is rejected at create (422) and never silently becomes an adjustment.
    @staticmethod
    def _import_type_or_raise(import_type: Any) -> str:
        error = import_type_error(import_type)
        if error is not None:
            raise ValidationFailed(error, details={"supported_import_types": list(IMPLEMENTED_IMPORT_TYPES)})
        return str(import_type or "").strip().upper()

    async def _locked_import_batch(self, batch_uuid: uuid.UUID) -> dict[str, Any]:
        batch = await self._one(
            "SELECT * FROM inventory_ledger.import_batch WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
            id=batch_uuid,
        )
        if batch is None:
            raise TransactionNotFound("import batch not found")
        return batch

    async def _import_rows_for_batch(self, batch_uuid: uuid.UUID) -> list[dict[str, Any]]:
        """Import rows in row order (``import_batch_row`` has ``row_number``, not ``line_number``)."""
        return await self._all(
            "SELECT * FROM inventory_ledger.import_batch_row WHERE tenant_id = :tenant_id "
            "AND import_batch_id = :batch ORDER BY row_number",
            batch=batch_uuid,
        )

    async def _import_status_counts(self, batch_uuid: uuid.UUID) -> dict[str, int]:
        rows = await self._all(
            "SELECT status, count(*) AS n FROM inventory_ledger.import_batch_row "
            "WHERE tenant_id = :tenant_id AND import_batch_id = :batch GROUP BY status",
            batch=batch_uuid,
        )
        counts = {"PENDING": 0, "VALID": 0, "INVALID": 0, "POSTED": 0, "FAILED": 0}
        for row in rows:
            counts[str(row["status"])] = int(row["n"])
        counts["total"] = sum(counts.values())
        return counts

    async def _reset_unlinked_posted_rows(self, batch_uuid: uuid.UUID) -> int:
        """R-01 repair: reset legacy rows labelled POSTED that have no real batch-linked transaction.

        The old ``post_import`` marked rows POSTED with ``inventory_transaction_id = NULL``. No
        transaction is fabricated and no ambiguous legacy draft is auto-linked: the row is reset to
        FAILED and re-posted for real by the normal per-row path on this retry.
        """
        # N2: "linked" means the full C-12 chain, not merely a same-batch transaction: the row
        # must point at a T-07 transaction sourced from the row's own POSTED IMPORT adjustment,
        # itself batch+row linked back to this row. Anything weaker is reset and re-posted.
        stale = await self._all(
            "SELECT r.id, r.row_number FROM inventory_ledger.import_batch_row r "
            "WHERE r.tenant_id = :tenant_id AND r.import_batch_id = :batch AND r.status = 'POSTED' "
            "AND ("
            "  r.inventory_transaction_id IS NULL OR r.entity_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT' "
            "  OR r.entity_id IS NULL "
            "  OR NOT EXISTS ("
            "    SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "     WHERE t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id "
            "       AND t.import_batch_id = r.import_batch_id AND t.transaction_type = 'T-07' "
            "       AND t.source_doc_type = 'INVENTORY_ADJUSTMENT' AND t.source_doc_id = r.entity_id) "
            "  OR NOT EXISTS ("
            "    SELECT 1 FROM inventory_ledger.inventory_adjustment a "
            "     WHERE a.tenant_id = r.tenant_id AND a.id = r.entity_id "
            "       AND a.status = 'POSTED' AND a.adjustment_source = 'IMPORT' "
            "       AND a.import_batch_id = r.import_batch_id AND a.import_batch_row_id = r.id "
            "       AND a.posted_transaction_id = r.inventory_transaction_id)"
            ")"
            " ORDER BY r.row_number",
            batch=batch_uuid,
        )
        for row in stale:
            await self._exec(
                "UPDATE inventory_ledger.import_batch_row SET status = 'FAILED', inventory_transaction_id = NULL, "
                "error_code = 'UNLINKED_TRANSACTION', "
                "error_detail = 'legacy POSTED import row had no linked transaction; re-posting on retry', "
                "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
                id=row["id"],
            )
        return len(stale)

    async def _validate_import_row(
        self, import_type: str, raw: Any
    ) -> tuple[bool, str | None, str | None]:
        """Validation only (no writes): is this raw row structurally postable as an adjustment?"""
        if not isinstance(raw, Mapping):
            return False, "ROW_INVALID", "row must be an object"

        def _bad(detail: str, code: str = "ROW_INVALID") -> tuple[bool, str, str]:
            return False, code, detail

        for field in ("item_id", "location_id"):
            if not raw.get(field):
                return _bad(f"{field} is required", "MISSING_FIELD")
            try:
                _as_uuid(raw.get(field), field=field)
            except ValidationFailed:
                return _bad(f"{field} is not a valid UUID", "INVALID_FIELD")
        for field in ("inventory_status_id", "bin_id", "lot_id", "serial_id", "uom_id", "reason_code_id"):
            if raw.get(field):
                try:
                    _as_uuid(raw[field], field=field)
                except ValidationFailed:
                    return _bad(f"{field} is not a valid UUID", "INVALID_FIELD")
        qty_raw = raw.get("qty", raw.get("qty_delta"))
        if qty_raw is None:
            return _bad("qty is required", "MISSING_FIELD")
        try:
            qty = quantize(qty_raw)
        except ValidationFailed:
            return _bad("qty must be a finite number", "INVALID_QTY")
        if qty == 0:
            return _bad("qty must be non-zero", "INVALID_QTY")
        if import_type == "OPENING_BALANCE" and qty < 0:
            return _bad("OPENING_BALANCE qty must be positive", "INVALID_QTY")
        ownership = str(raw.get("ownership") or "OWNED").upper()
        if ownership not in {"OWNED", "CONSIGNED"}:
            return _bad("ownership must be OWNED or CONSIGNED", "INVALID_FIELD")
        for field in ("unit_cost", "value_delta"):
            if raw.get(field) is not None:
                try:
                    quantize(raw[field])
                except ValidationFailed:
                    return _bad(f"{field} must be a finite number", "INVALID_FIELD")
        if raw.get("transaction_date") is not None:
            try:
                _as_date(raw["transaction_date"])
            except ValidationFailed:
                return _bad("transaction_date must be an ISO date", "INVALID_FIELD")
        serial_ids = raw.get("serial_ids") or []
        if serial_ids:
            if not isinstance(serial_ids, list) or Decimal(len(serial_ids)) != abs(qty):
                return _bad("serial_ids length must equal |qty|", "INVALID_SERIALS")
            for serial_id in serial_ids:
                try:
                    _as_uuid(serial_id, field="serial_ids")
                except ValidationFailed:
                    return _bad("serial_ids must contain UUIDs", "INVALID_SERIALS")
        # Reference existence (clear row error instead of a late FK failure at post time).
        item = await self._one(
            "SELECT 1 AS ok FROM item_master.item WHERE tenant_id = :tenant_id AND id = :id",
            id=_as_uuid(raw["item_id"], field="item_id"),
        )
        if item is None:
            return _bad("item_id does not exist", "UNKNOWN_REFERENCE")
        location = await self._one(
            "SELECT 1 AS ok FROM traceability.location WHERE tenant_id = :tenant_id AND id = :id",
            id=_as_uuid(raw["location_id"], field="location_id"),
        )
        if location is None:
            return _bad("location_id does not exist", "UNKNOWN_REFERENCE")
        if raw.get("inventory_status_id"):
            status = await self._one(
                "SELECT 1 AS ok FROM traceability.inventory_status WHERE tenant_id = :tenant_id AND id = :id",
                id=_as_uuid(raw["inventory_status_id"], field="inventory_status_id"),
            )
            if status is None:
                return _bad("inventory_status_id does not exist", "UNKNOWN_REFERENCE")
        else:
            default_status = await self._one(
                "SELECT id FROM traceability.inventory_status WHERE tenant_id = :tenant_id AND code = 'AVAILABLE' "
                "AND is_active ORDER BY is_default DESC LIMIT 1"
            )
            if default_status is None:
                return _bad("no default AVAILABLE inventory status is configured", "UNKNOWN_REFERENCE")
        if raw.get("reason_code_id"):
            reason = await self._one(
                "SELECT 1 AS ok FROM inventory_ledger.inventory_reason_code WHERE tenant_id = :tenant_id AND id = :id",
                id=_as_uuid(raw["reason_code_id"], field="reason_code_id"),
            )
            if reason is None:
                return _bad("reason_code_id does not exist", "UNKNOWN_REFERENCE")
        return True, None, None

    def _import_adjustment_payload(self, batch: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
        """Map one import row to the adjustment create payload (one T-07 adjustment per row)."""
        raw = row["raw_row"] or {}
        options = batch.get("options") or {}
        batch_type = str(batch["import_type"])
        qty = quantize(raw.get("qty", raw.get("qty_delta")))
        line = {
            "item_id": raw.get("item_id"),
            "location_id": raw.get("location_id"),
            "inventory_status_id": raw.get("inventory_status_id"),
            "ownership": raw.get("ownership") or "OWNED",
            "bin_id": raw.get("bin_id"),
            "lot_id": raw.get("lot_id"),
            "serial_id": raw.get("serial_id"),
            "serial_ids": raw.get("serial_ids") or None,
            "uom_id": raw.get("uom_id"),
            "qty_delta": qty,
            "unit_cost": raw.get("unit_cost"),
            "value_delta": raw.get("value_delta"),
            "reason_code_id": raw.get("reason_code_id"),
            "memo": raw.get("memo"),
        }
        date_value = raw.get("transaction_date") or options.get("transaction_date")
        return {
            "document_number": f"IMP-{batch['id'].hex[:8].upper()}-{int(row['row_number']):04d}",
            "transaction_date": _as_date(date_value) if date_value else utc_now().date().isoformat(),
            "memo": (
                raw.get("memo")
                or options.get("memo")
                or f"import {batch_type.lower()} row {int(row['row_number'])}"
            ),
            "adjustment_source": "IMPORT",
            "import_batch_id": batch["id"],
            "import_batch_row_id": row["id"],
            "lines": [line],
        }

    async def _post_import_row(self, batch: Mapping[str, Any], row: Mapping[str, Any]) -> str:
        """Create (or resume) the row's IMPORT adjustment, post it for real and link the row.

        Runs inside a per-row savepoint (see ``post_import``): any failure rolls back the adjustment,
        its ledger transaction and the row link together, so a FAILED row can never leave a POSTED
        adjustment or a fake status behind.
        """
        batch_uuid = batch["id"]
        row_uuid = row["id"]
        row_key = f"import:{batch_uuid}:{int(row['row_number'])}"
        adjustment: dict[str, Any] | None = None
        if row.get("entity_type") == "INVENTORY_ADJUSTMENT" and row.get("entity_id"):
            adjustment = await self._one(
                "SELECT * FROM inventory_ledger.inventory_adjustment "
                "WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
                id=_as_uuid(row["entity_id"], field="entity_id"),
            )
            if adjustment is not None and (
                adjustment["import_batch_id"] != batch_uuid or adjustment["import_batch_row_id"] != row_uuid
            ):
                raise ValidationFailed("import row is linked to an adjustment of another import batch/row")
        if adjustment is None:
            created = await self.create_adjustment(
                self._import_adjustment_payload(batch, row), idempotency_key=row_key
            )
            adjustment = await self._one(
                "SELECT * FROM inventory_ledger.inventory_adjustment "
                "WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE",
                id=_as_uuid(created["id"], field="id"),
            )
            if adjustment is None:  # pragma: no cover - defensive
                raise ValidationFailed("import adjustment could not be created")
            await self._exec(
                "UPDATE inventory_ledger.import_batch_row SET entity_type = 'INVENTORY_ADJUSTMENT', "
                "entity_id = :adj, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :row",
                adj=adjustment["id"],
                row=row_uuid,
            )
        if adjustment["status"] == "POSTED" and adjustment["posted_transaction_id"] is not None:
            # post_adjustment replay path: the existing transaction is the row's real transaction.
            txn_id = _as_uuid(adjustment["posted_transaction_id"], field="posted_transaction_id")
        else:
            result = await self.post_adjustment(adjustment["id"], idempotency_key=row_key)
            txn_id = _as_uuid(result["transaction_id"], field="transaction_id")
        txn = await self._one(
            "SELECT id, import_batch_id, source_doc_type, source_doc_id FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :tenant_id AND id = :id",
            id=txn_id,
        )
        if txn is None:
            raise ValidationFailed("import row transaction does not exist after posting")
        if txn["import_batch_id"] != batch_uuid:
            raise ValidationFailed("import row transaction is not linked to this import batch")
        if txn["source_doc_type"] != "INVENTORY_ADJUSTMENT" or txn["source_doc_id"] != adjustment["id"]:
            raise ValidationFailed("import row transaction is not the posting of this row's adjustment")
        await self._exec(
            "UPDATE inventory_ledger.import_batch_row SET status = 'POSTED', inventory_transaction_id = :txn, "
            "entity_type = 'INVENTORY_ADJUSTMENT', entity_id = :adj, error_code = NULL, error_detail = NULL, "
            "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :row",
            txn=txn_id,
            adj=adjustment["id"],
            row=row_uuid,
        )
        return str(txn_id)

    async def _mark_import_row_failed(self, row: Mapping[str, Any], exc: Exception) -> None:
        """Record a row failure after its savepoint rolled back (no POSTED adjustment/txn remains)."""
        detail = f"{type(exc).__name__}: {exc}"[:1000]
        await self._exec(
            "UPDATE inventory_ledger.import_batch_row SET status = 'FAILED', error_code = 'POSTING_FAILED', "
            "error_detail = :detail, inventory_transaction_id = NULL, updated_at = now(), version = version + 1 "
            "WHERE tenant_id = :tenant_id AND id = :id",
            id=row["id"],
            detail=detail,
        )

    async def create_import(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        if not idempotency_key:
            raise IdempotencyKeyRequired("Idempotency-Key header is required to create an import batch")
        import_type = self._import_type_or_raise(payload.get("import_type"))
        rows = payload.get("rows") or []
        if not isinstance(rows, list) or not rows:
            raise ValidationFailed("at least one import row is required")
        if any(not isinstance(row, Mapping) for row in rows):
            raise ValidationFailed("every import row must be an object")
        # Idempotent create: the same tenant + Idempotency-Key replays the existing batch (no rows added).
        existing = await self._one(
            "SELECT id FROM inventory_ledger.import_batch WHERE tenant_id = :tenant_id AND idempotency_key = :key",
            key=idempotency_key,
        )
        if existing is not None:
            batch = await self.get_import(existing["id"])
            batch["replayed"] = True
            return batch
        batch_id = uuid.uuid4()
        options = dict(payload.get("options") or {})
        if payload.get("memo") and "memo" not in options:
            options["memo"] = str(payload["memo"])
        await self._exec(
            "INSERT INTO inventory_ledger.import_batch (id, tenant_id, import_type, status, filename, storage_key, row_count, success_count, error_count, idempotency_key, options, created_at, updated_at, version) "
            "VALUES (:id, :tenant_id, :type, 'UPLOADED', :filename, :storage_key, :row_count, 0, 0, :key, :options, now(), now(), 1)",
            id=batch_id,
            type=import_type,
            filename=payload.get("filename") or payload.get("file_name"),
            storage_key=payload.get("storage_key"),
            row_count=len(rows),
            key=idempotency_key,
            options=json.dumps(options),
        )
        for index, row in enumerate(rows, start=1):
            await self._exec(
                "INSERT INTO inventory_ledger.import_batch_row (id, tenant_id, import_batch_id, row_number, raw_row, status, created_at, updated_at, version) VALUES (:id, :tenant_id, :batch, :row, :raw, 'PENDING', now(), now(), 1)",
                id=uuid.uuid4(),
                batch=batch_id,
                row=index,
                raw=json.dumps(_jsonable(row)),
            )
        return await self.get_import(batch_id)

    async def get_import(self, batch_id: uuid.UUID | str) -> dict[str, Any]:
        batch_uuid = _as_uuid(batch_id, field="import_batch_id")
        batch = await self._one(
            "SELECT * FROM inventory_ledger.import_batch WHERE tenant_id = :tenant_id AND id = :id", id=batch_uuid
        )
        if batch is None:
            raise TransactionNotFound("import batch not found")
        return _jsonable(batch)

    async def validate_import(self, batch_id: uuid.UUID | str) -> dict[str, Any]:
        """Validate rows that are not already POSTED; never clobber a posted row or fake a status."""
        batch_uuid = _as_uuid(batch_id, field="import_batch_id")
        batch = await self._locked_import_batch(batch_uuid)
        import_type = self._import_type_or_raise(batch["import_type"])
        reset_rows = await self._reset_unlinked_posted_rows(batch_uuid)
        rows = await self._import_rows_for_batch(batch_uuid)
        for row in rows:
            # POSTED rows are final. FAILED rows failed at posting (the raw row may be structurally
            # valid); they stay FAILED until a retry actually posts them, so a PARTIAL batch keeps
            # error_count = INVALID + FAILED (N1: re-validating flipped FAILED->VALID and produced
            # PARTIAL with error_count=0, contradicting C-12's batch invariant).
            if str(row["status"]) in {"POSTED", "FAILED"}:
                continue
            ok, code, detail = await self._validate_import_row(import_type, row["raw_row"] or {})
            await self._exec(
                "UPDATE inventory_ledger.import_batch_row SET status = :status, error_code = :code, "
                "error_detail = :detail, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                id=row["id"],
                status="VALID" if ok else "INVALID",
                code=None if ok else code,
                detail=None if ok else detail,
            )
        counts = await self._import_status_counts(batch_uuid)
        posted, valid, invalid, total = counts["POSTED"], counts["VALID"], counts["INVALID"], counts["total"]
        if total > 0 and posted == total:
            status = "POSTED"
        elif posted == 0 and valid == 0 and invalid == total:
            status = "FAILED"
        elif posted == 0 and invalid == 0:
            status = "VALIDATED"
        else:
            status = "PARTIAL"
        errors = invalid + counts["FAILED"]
        await self._exec(
            "UPDATE inventory_ledger.import_batch SET status = :status, success_count = :success, error_count = :errors, "
            "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
            id=batch_uuid,
            status=status,
            success=posted,
            errors=errors,
        )
        return {
            "status": status,
            "valid_count": valid,
            "error_count": errors,
            "invalid_count": invalid,
            "posted_count": posted,
            "row_count": total,
            "reset_unlinked_rows": reset_rows,
        }

    async def post_import(self, batch_id: uuid.UUID | str, *, idempotency_key: str) -> dict[str, Any]:
        """Post every valid/unposted row as a real T-07 adjustment transaction (D-10 / R-01 / R-08).

        Each row runs in its own savepoint: success marks the row POSTED with the real transaction +
        adjustment links; a failure rolls the row's adjustment/transaction back and records FAILED.
        Batch: POSTED iff every row is POSTED with a real batch-linked transaction and
        ``success_count == row_count``; PARTIAL iff some rows posted and some did not; FAILED iff none
        posted. Retry/replay only attempts VALID/FAILED rows (POSTED rows are never re-posted) and
        recomputes counts from the rows, so a retry cannot double-post or overwrite the count down.
        """
        batch_uuid = _as_uuid(batch_id, field="import_batch_id")
        batch = await self._locked_import_batch(batch_uuid)
        import_type = self._import_type_or_raise(batch["import_type"])
        was_posted = str(batch["status"]) == "POSTED"
        reset_rows = await self._reset_unlinked_posted_rows(batch_uuid)
        if reset_rows:
            was_posted = False
        rows = await self._import_rows_for_batch(batch_uuid)
        # Rows never validated are validated on the fly (PENDING -> VALID/INVALID) before posting.
        for row in rows:
            if str(row["status"]) != "PENDING":
                continue
            ok, code, detail = await self._validate_import_row(import_type, row["raw_row"] or {})
            await self._exec(
                "UPDATE inventory_ledger.import_batch_row SET status = :status, error_code = :code, "
                "error_detail = :detail, updated_at = now(), version = version + 1 "
                "WHERE tenant_id = :tenant_id AND id = :id",
                id=row["id"],
                status="VALID" if ok else "INVALID",
                code=None if ok else code,
                detail=None if ok else detail,
            )
        rows = await self._import_rows_for_batch(batch_uuid)
        to_attempt = [row for row in rows if str(row["status"]) in {"VALID", "FAILED"}]
        posted_now = failed_now = 0
        for row in to_attempt:
            try:
                async with self.session.begin_nested():
                    await self._post_import_row(batch, row)
                posted_now += 1
            except Exception as exc:  # noqa: BLE001 - per-row isolation is the import contract
                await self._mark_import_row_failed(row, exc)
                failed_now += 1
        counts = await self._import_status_counts(batch_uuid)
        total = counts["total"]
        success = counts["POSTED"]
        errors = counts["INVALID"] + counts["FAILED"]
        if total > 0 and success == total:
            status = "POSTED"
        elif success > 0:
            status = "PARTIAL"
        else:
            status = "FAILED"
        # N3: a pure replay (already POSTED, nothing attempted, nothing reset) is a no-op: no
        # version bump and no duplicate ``import.posted`` event.
        replayed = (not to_attempt) and reset_rows == 0 and was_posted and status == "POSTED"
        if not replayed:
            await self._exec(
                "UPDATE inventory_ledger.import_batch SET status = :status, success_count = :success, "
                "error_count = :errors, started_at = COALESCE(started_at, now()), finished_at = now(), "
                "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
                id=batch_uuid,
                status=status,
                success=success,
                errors=errors,
            )
            event_type = {"POSTED": "import.posted", "PARTIAL": "import.partial"}.get(status, "import.failed")
            await self._emit(
                event_type,
                aggregate_id=batch_uuid,
                payload={
                    "import_batch_id": str(batch_uuid),
                    "posted": posted_now,
                    "failed": failed_now,
                    "success_count": success,
                    "error_count": errors,
                    "row_count": total,
                    "status": status,
                },
            )
        return {
            "status": status,
            "posted_count": posted_now,
            "failed_count": failed_now,
            "success_count": success,
            "error_count": errors,
            "row_count": total,
            "replayed": replayed,
            "reset_unlinked_rows": reset_rows,
        }

    async def import_rows(
        self, batch_id: uuid.UUID | str, *, status: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        batch_uuid = _as_uuid(batch_id, field="import_batch_id")
        clauses = ["tenant_id = :tenant_id", "import_batch_id = :batch"]
        params: dict[str, Any] = {"batch": batch_uuid, "limit": max(1, min(int(limit), 500))}
        if status:
            clauses.append("status = :status")
            params["status"] = status.upper()
        rows = await self._all(
            "SELECT * FROM inventory_ledger.import_batch_row WHERE "
            + " AND ".join(clauses)
            + " ORDER BY row_number LIMIT :limit",
            **params,
        )
        return {"items": [_jsonable(row) for row in rows], "next_cursor": None}

    # -- reason codes -------------------------------------------------------------------------
    async def list_reason_codes(self, *, reason_type: str | None = None, active: bool | None = None) -> dict[str, Any]:
        clauses = ["tenant_id = :tenant_id"]
        params: dict[str, Any] = {}
        if reason_type:
            clauses.append("reason_type = :type")
            params["type"] = reason_type.upper()
        if active is not None:
            clauses.append("is_active = :active")
            params["active"] = active
        rows = await self._all(
            "SELECT * FROM inventory_ledger.inventory_reason_code WHERE "
            + " AND ".join(clauses)
            + " ORDER BY reason_type, code",
            **params,
        )
        return {"items": [_jsonable(row) for row in rows]}

    async def create_reason_code(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        reason_id = uuid.uuid4()
        try:
            await self._exec(
                "INSERT INTO inventory_ledger.inventory_reason_code (id, tenant_id, code, name, reason_type, account_ref, is_system, is_active, created_at, updated_at, version) "
                "VALUES (:id, :tenant_id, :code, :name, :type, :account, false, true, now(), now(), 1)",
                id=reason_id,
                code=str(payload.get("code") or "").upper(),
                name=str(payload.get("name") or payload.get("code") or ""),
                type=str(payload.get("reason_type") or "ADJUSTMENT").upper(),
                account=payload.get("account_ref"),
            )
        except IntegrityError as exc:
            raise ledger_error("reason code already exists", code="INVALID_STATE_TRANSITION", http_status=409) from exc
        return {
            "id": str(reason_id),
            "code": str(payload.get("code") or "").upper(),
            "reason_type": str(payload.get("reason_type") or "ADJUSTMENT").upper(),
            "is_active": True,
        }

    async def update_reason_code(
        self,
        reason_id: uuid.UUID | str,
        payload: Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Update/inactivate a reason code with an optional optimistic ``If-Match`` precondition.

        With ``expected_version`` the write is one atomic ``UPDATE ... WHERE version = :expected``
        (version + 1); a stale row raises ``412 STALE_VERSION`` without modifying any column, and a
        missing row raises ``404``. Without the precondition the historical unguarded update is
        preserved.
        """
        reason_uuid = _as_uuid(reason_id, field="reason_code_id")
        values = {key: payload[key] for key in ("name", "account_ref", "is_active") if key in payload}
        if expected_version is not None:
            if values:
                assignments = ", ".join(f"{key} = :{key}" for key in values)
                result = await self._exec(
                    "UPDATE inventory_ledger.inventory_reason_code SET "
                    + assignments
                    + ", updated_at = now(), version = version + 1 "
                    "WHERE tenant_id = :tenant_id AND id = :id AND version = :expected_version",
                    id=reason_uuid,
                    expected_version=int(expected_version),
                    **values,
                )
                if int(getattr(result, "rowcount", 0) or 0) == 0:
                    current = await self._one(
                        "SELECT version FROM inventory_ledger.inventory_reason_code "
                        "WHERE tenant_id = :tenant_id AND id = :id",
                        id=reason_uuid,
                    )
                    if current is None:
                        raise TransactionNotFound("reason code not found")
                    raise StaleVersion(
                        "reason code version does not match If-Match",
                        details={
                            "current_version": current["version"],
                            "expected_version": int(expected_version),
                        },
                    )
            else:
                # Empty patch still validates the precondition (no write, no version bump).
                current = await self._one(
                    "SELECT * FROM inventory_ledger.inventory_reason_code WHERE tenant_id = :tenant_id AND id = :id",
                    id=reason_uuid,
                )
                if current is None:
                    raise TransactionNotFound("reason code not found")
                if int(current["version"]) != int(expected_version):
                    raise StaleVersion(
                        "reason code version does not match If-Match",
                        details={
                            "current_version": current["version"],
                            "expected_version": int(expected_version),
                        },
                    )
                return _jsonable(current)
        elif values:
            await self._exec(
                "UPDATE inventory_ledger.inventory_reason_code SET "
                + ", ".join(f"{key} = :{key}" for key in values)
                + ", updated_at = now(), version = version + 1 WHERE tenant_id = :tenant_id AND id = :id",
                id=reason_uuid,
                **values,
            )
        row = await self._one(
            "SELECT * FROM inventory_ledger.inventory_reason_code WHERE tenant_id = :tenant_id AND id = :id",
            id=reason_uuid,
        )
        if row is None:
            raise TransactionNotFound("reason code not found")
        return _jsonable(row)


__all__ = ["LedgerDocuments"]
