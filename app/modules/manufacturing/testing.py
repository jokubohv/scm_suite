"""Deterministic FS-09 test doubles: captured posting/balance ports and seed helpers.

No live ledger/costing required: integration tests exercise manufacturing document/state/read-model
behaviour against the real Postgres schema with an injected recording ``PostingPort``; the frozen FS-04
engine is covered by its own exit suites. Pure helpers in this module are also used by invariant tests.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any


class FakePostingPort:
    """Recording stand-in for FS-04 ``PostingPort`` (returns deterministic transaction ids)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reversals: list[dict[str, Any]] = []
        self.commitments: list[dict[str, Any]] = []
        self._commitment_rows: dict[str, dict[str, Any]] = {}

    def _record(self, operation: str, kwargs: Mapping[str, Any]) -> dict[str, Any]:
        transaction_id = str(uuid.uuid4())
        payload = {
            "transaction_id": transaction_id,
            "operation": operation,
            "posting_type": {
                "post_wip_issue": "T-17",
                "post_wip_completion": "T-18",
                "post_wip_close": "T-19",
                "post_assembly_build": "T-15",
                "post_assembly_unbuild": "T-16",
            }.get(operation),
            **dict(kwargs),
        }
        self.calls.append(payload)
        return payload

    async def post_wip_issue(self, **kwargs: Any) -> dict[str, Any]:
        return self._record("post_wip_issue", kwargs)

    async def post_wip_completion(self, **kwargs: Any) -> dict[str, Any]:
        return self._record("post_wip_completion", kwargs)

    async def post_wip_close(self, **kwargs: Any) -> dict[str, Any]:
        return self._record("post_wip_close", kwargs)

    async def post_assembly_build(self, **kwargs: Any) -> dict[str, Any]:
        return self._record("post_assembly_build", kwargs)

    async def post_assembly_unbuild(self, **kwargs: Any) -> dict[str, Any]:
        return self._record("post_assembly_unbuild", kwargs)

    async def post(self, command: Mapping[str, Any]) -> dict[str, Any]:
        """Generic `PostingPort.post` used by explicit WIP transaction posting (T-17/T-18/T-19)."""
        return self._record("post", dict(command))

    async def commit(self, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        commitment_id = str(uuid.uuid4())
        row = {
            "id": commitment_id,
            "source_type": str(payload.get("source_type") or "OTHER").upper(),
            "source_line_ref": str(payload.get("source_line_ref") or ""),
            "external_ref": payload.get("external_ref"),
            "item_id": str(payload.get("item_id")),
            "location_id": str(payload.get("location_id")),
            "inventory_status_id": str(payload.get("inventory_status_id") or ""),
            "ownership": str(payload.get("ownership") or "OWNED").upper(),
            "qty_committed": str(Decimal(str(payload.get("qty")))),
            "qty_fulfilled": "0",
            "released_qty": "0",
            "status": "ACTIVE",
            "required_by_date": payload.get("required_by_date"),
        }
        self._commitment_rows[commitment_id] = row
        self.commitments.append({**dict(payload), "commitment_id": commitment_id, "idempotency_key": idempotency_key})
        return {"commitment_id": commitment_id, "status": "ACTIVE", "qty_committed": row["qty_committed"]}

    @staticmethod
    def _outstanding(row: Mapping[str, Any]) -> Decimal:
        return max(
            Decimal(str(row.get("qty_committed") or 0))
            - Decimal(str(row.get("qty_fulfilled") or 0))
            - Decimal(str(row.get("released_qty") or 0)),
            Decimal("0"),
        )

    async def get_commitment(self, commitment_id: str) -> dict[str, Any]:
        row = self._commitment_rows.get(str(commitment_id))
        if row is None:
            raise KeyError(f"commitment {commitment_id} not found")
        return dict(row)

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
        **_: Any,
    ) -> dict[str, Any]:
        rows = []
        for row in self._commitment_rows.values():
            if item_id and str(row["item_id"]) != str(item_id):
                continue
            if location_id and str(row["location_id"]) != str(location_id):
                continue
            if source_type and str(row["source_type"]).upper() != str(source_type).upper():
                continue
            if source_line_ref and str(row["source_line_ref"]) != str(source_line_ref):
                continue
            if status and str(row["status"]).upper() != str(status).upper():
                continue
            if external_ref and str(row.get("external_ref")) != str(external_ref):
                continue
            rows.append(dict(row))
        return {"items": rows[: max(1, min(int(limit), 500))], "next_cursor": None}

    async def consume_commitment(
        self, commitment_id: str, qty: Any, *, transaction_id: str | None = None
    ) -> dict[str, Any]:
        row = self._commitment_rows[str(commitment_id)]
        outstanding = self._outstanding(row)
        quantity = Decimal(str(qty))
        if quantity <= 0 or quantity > outstanding:
            raise ValueError("invalid consume quantity")
        fulfilled = Decimal(str(row["qty_fulfilled"])) + quantity
        row["qty_fulfilled"] = str(fulfilled)
        remaining = self._outstanding(row)
        row["status"] = "FULFILLED" if remaining <= 0 else "PARTIALLY_FULFILLED"
        return {
            "commitment_id": str(commitment_id),
            "status": row["status"],
            "qty_fulfilled": str(fulfilled),
            "qty_remaining": str(remaining),
            "transaction_id": str(transaction_id) if transaction_id else None,
        }

    async def release_commitment(
        self, commitment_id: str, *, qty: Any = None, reason: str | None = None
    ) -> dict[str, Any]:
        row = self._commitment_rows[str(commitment_id)]
        outstanding = self._outstanding(row)
        if str(row["status"]).upper() in {"FULFILLED", "RELEASED"} or outstanding <= 0:
            return {
                "commitment_id": str(commitment_id),
                "status": row["status"],
                "qty_committed": str(self._outstanding(row)),
                "released_qty": "0",
            }
        release_qty = outstanding if qty is None else Decimal(str(qty))
        if release_qty <= 0 or release_qty > outstanding:
            raise ValueError("invalid release quantity")
        released = Decimal(str(row["released_qty"])) + release_qty
        row["released_qty"] = str(released)
        remaining = self._outstanding(row)
        if remaining <= 0:
            row["status"] = "RELEASED"
        elif Decimal(str(row["qty_fulfilled"])) > 0:
            row["status"] = "PARTIALLY_FULFILLED"
        else:
            row["status"] = "ACTIVE"
        return {
            "commitment_id": str(commitment_id),
            "status": row["status"],
            "qty_committed": str(remaining),
            "released_qty": str(release_qty),
            "reason": reason,
        }

    async def reverse(self, transaction_id: str, *, reason: str, idempotency_key: str) -> dict[str, Any]:
        self.reversals.append({"transaction_id": transaction_id, "reason": reason, "idempotency_key": idempotency_key})
        return {"reversal_transaction_id": str(uuid.uuid4())}

    def movements(self, operation: str) -> list[Mapping[str, Any]]:
        return [call["movements"] for call in self.calls if call["operation"] == operation]


class FakeBalancePort:
    """Deterministic ``BalanceReadPort`` (item/location -> on_hand/available)."""

    def __init__(self, balances: Mapping[tuple[str, str], Mapping[str, Any]] | None = None) -> None:
        self.balances = {key: dict(value) for key, value in (balances or {}).items()}

    def set(self, item_id: str, location_id: str, *, on_hand: Any = 0, available: Any = None) -> None:
        self.balances[(str(item_id), str(location_id))] = {
            "on_hand": str(on_hand),
            "available": str(available if available is not None else on_hand),
        }

    async def availability(
        self, *, item_id: str, location_id: str, inventory_status_id: str | None = None
    ) -> dict[str, Any]:
        stored = self.balances.get((str(item_id), str(location_id)))
        if stored is None:
            return {"on_hand": "0", "available": "0"}
        return dict(stored)


def signed_qty(value: Any) -> Decimal:
    return Decimal(str(value))


def movement_totals(movements: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
    """Quantity conservation helper (INV-01): signed movements balance per posting plan."""
    totals: dict[str, Decimal] = {}
    for movement in movements:
        item = str(movement.get("item_id"))
        totals[item] = totals.get(item, Decimal("0")) + signed_qty(movement.get("qty", 0))
    return totals


__all__ = ["FakeBalancePort", "FakePostingPort", "movement_totals", "signed_qty"]
