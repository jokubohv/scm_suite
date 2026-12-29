"""C-08 serial projection gate (M-18 / C-08): read-only reconciliation helper.

Written by p3-ledger (task-35) for the corrected C-08 intent (GAP revision 2 §2, DECISIONS D-02):

* **scope** — serials referenced by ledger history (`serial_number_history`) or with
  `state <> 'UNKNOWN'` (freshly registered, unreceived serials are out of scope).
* **per-serial quantity** — `SUM(inventory_balance.qty_on_hand)` across **all** balance rows for
  the serial (both `qty_class` values: ON_HAND + IN_TRANSIT; `serial_id` dimension) must be
  `<= 1` and `>= 0`; in-stock states (`AVAILABLE`, `COMMITTED`, `IN_TRANSIT`) must sum to 1 and
  terminal states (`FULFILLED`, `SCRAPPED`) to 0.
* **positioning** — the latest history row whose `event NOT IN ('COMMITTED','RELEASED')` (order
  `occurred_at DESC, id DESC`). `COMMITTED`/`RELEASED` are allocation events, never positioning.
  Expected `current_location_id` / `current_bin_id` / `current_status_id` / `ownership` = that
  event's `to_location_id` / `to_bin_id` / `to_status_id` / `ownership`. Bins are now written
  (M-18) so the bin comparison is part of the gate.
* **expected state** (`expected_serial_state`):
  - `FULFILLED` when the latest positioning event is `FULFILLED`;
  - `SCRAPPED` when it is `SCRAPPED` **or** `to_location_id IS NULL` (removal-only positioning:
    negative adjustment/count variance, vendor return, receipt reversal, transfer source leg —
    the serial has no current position);
  - `COMMITTED` when an active serial allocation exists (`inventory_commitment_allocation.serial_id
    = serial.id AND released_at IS NULL`) — allocation takes precedence over AVAILABLE/IN_TRANSIT;
  - `IN_TRANSIT` when an `IN_TRANSIT` balance row with `qty_on_hand > 0` exists for the serial
    (the `SERIAL_EVENTS` enum has no IN_TRANSIT event; D-02 makes the IN_TRANSIT quantity fact the
    authority for the in-transit state, and the positioning event's `to_location_id` is the D-02
    holder: source for DAP, destination for EXW);
  - `AVAILABLE` otherwise.
* **allocation state** — an active allocation on a terminal/removal or in-transit positioning
  (`FULFILLED`, `SCRAPPED`, `IN_TRANSIT`) is inconsistent; `state = 'COMMITTED'` without an
  active allocation is inconsistent.
* serials in scope without any positioning history are reported (`missing_positioning_history`).

Read-only: a single SELECT over traceability + inventory_ledger tables. The caller guarantees a
read-only transaction (p3-gates' runner uses `REPEATABLE READ READ ONLY`); this helper never writes.

Wire-up for `tools/phase3_checks.py` (p3-gates-owned): run `C08_SQL` with `$1 = tenant uuid or
NULL` on the runner's asyncpg connection (replace `:tenant` with `$1`), then count the issues with
the same rules as `_classify`/`c08_serial_projection`; or open a short-lived read-only SQLAlchemy
session and call `await c08_serial_projection(session, tenant_id=...)`. The returned `components`
dict has one integer per violation kind (the gate fails when `violations > 0`).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["C08_SQL", "c08_serial_projection", "expected_serial_state"]

#: One row per in-scope serial with its latest positioning event, aggregate balance and active
#: allocation count. `:tenant` is an optional uuid filter (NULL = all tenants).
C08_SQL = """
WITH scoped AS (
    SELECT s.tenant_id, s.id AS serial_id, s.item_id, s.serial_number, s.state,
           s.current_location_id, s.current_bin_id, s.current_status_id, s.ownership,
           s.last_transaction_id
      FROM traceability.serial_number s
     WHERE (CAST(:tenant AS uuid) IS NULL OR s.tenant_id = CAST(:tenant AS uuid))
       AND (s.state <> 'UNKNOWN'
            OR EXISTS (SELECT 1 FROM traceability.serial_number_history h
                        WHERE h.tenant_id = s.tenant_id AND h.serial_id = s.id))
),
positioning AS (
    SELECT DISTINCT ON (h.tenant_id, h.serial_id)
           h.tenant_id, h.serial_id, h.id AS positioning_history_id, h.event AS positioning_event,
           h.occurred_at AS positioning_occurred_at,
           h.to_location_id, h.to_bin_id, h.to_status_id, h.ownership AS positioning_ownership
      FROM traceability.serial_number_history h
      JOIN scoped s ON s.tenant_id = h.tenant_id AND s.serial_id = h.serial_id
     WHERE h.event NOT IN ('COMMITTED', 'RELEASED')
     ORDER BY h.tenant_id, h.serial_id, h.occurred_at DESC, h.id DESC
),
balances AS (
    SELECT b.tenant_id, b.serial_id,
           SUM(b.qty_on_hand) AS serial_qty,
           MAX(CASE WHEN b.qty_class = 'IN_TRANSIT' AND b.qty_on_hand > 0 THEN 1 ELSE 0 END) AS has_intransit
      FROM inventory_ledger.inventory_balance b
      JOIN scoped s ON s.tenant_id = b.tenant_id AND s.serial_id = b.serial_id
     WHERE b.serial_id IS NOT NULL
     GROUP BY b.tenant_id, b.serial_id
),
allocations AS (
    SELECT a.tenant_id, a.serial_id, COUNT(*) AS active_allocations
      FROM inventory_ledger.inventory_commitment_allocation a
      JOIN scoped s ON s.tenant_id = a.tenant_id AND s.serial_id = a.serial_id
     WHERE a.serial_id IS NOT NULL AND a.released_at IS NULL
     GROUP BY a.tenant_id, a.serial_id
)
SELECT s.tenant_id, s.serial_id, s.item_id, s.serial_number, s.state,
       s.current_location_id, s.current_bin_id, s.current_status_id, s.ownership,
       s.last_transaction_id,
       p.positioning_history_id, p.positioning_event, p.positioning_occurred_at,
       p.to_location_id, p.to_bin_id, p.to_status_id, p.positioning_ownership,
       COALESCE(b.serial_qty, 0) AS serial_qty,
       COALESCE(b.has_intransit, 0) AS has_intransit,
       COALESCE(a.active_allocations, 0) AS active_allocations
  FROM scoped s
  LEFT JOIN positioning p ON p.tenant_id = s.tenant_id AND p.serial_id = s.serial_id
  LEFT JOIN balances b ON b.tenant_id = s.tenant_id AND b.serial_id = s.serial_id
  LEFT JOIN allocations a ON a.tenant_id = s.tenant_id AND a.serial_id = s.serial_id
 ORDER BY s.tenant_id, s.serial_number, s.serial_id
"""


def expected_serial_state(
    positioning_event: str | None,
    to_location_id: Any,
    *,
    active_allocations: int = 0,
    has_intransit: bool = False,
) -> str | None:
    """Expected serial state from the latest positioning event + allocation / in-transit facts."""
    if positioning_event is None:
        return None
    if positioning_event == "FULFILLED":
        return "FULFILLED"
    if positioning_event == "SCRAPPED" or to_location_id is None:
        return "SCRAPPED"
    if int(active_allocations) > 0:
        return "COMMITTED"
    if has_intransit:
        return "IN_TRANSIT"
    return "AVAILABLE"


def _classify(row: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    event = row["positioning_event"]
    expected = expected_serial_state(
        event,
        row["to_location_id"],
        active_allocations=row["active_allocations"],
        has_intransit=bool(row["has_intransit"]),
    )
    qty = row["serial_qty"]
    if event is None:
        issues.append("missing_positioning_history")
    if qty > 1:
        issues.append("serial_qty_over_one")
    if qty < 0:
        issues.append("serial_qty_negative")
    if row["active_allocations"] > 0 and (
        expected in {"FULFILLED", "SCRAPPED", "IN_TRANSIT"} or row["to_location_id"] is None
    ):
        issues.append("allocation_active_on_terminal_state")
    if row["state"] == "COMMITTED" and row["active_allocations"] == 0:
        issues.append("committed_without_active_allocation")
    if expected is not None:
        if row["state"] != expected:
            issues.append("state_mismatch")
        if row["current_location_id"] != row["to_location_id"]:
            issues.append("location_mismatch")
        if row["current_bin_id"] != row["to_bin_id"]:
            issues.append("bin_mismatch")
        if row["current_status_id"] != row["to_status_id"]:
            issues.append("status_mismatch")
        if row["ownership"] != row["positioning_ownership"]:
            issues.append("ownership_mismatch")
        expected_qty = 1 if expected in {"AVAILABLE", "COMMITTED", "IN_TRANSIT"} else 0
        if qty != expected_qty:
            issues.append("serial_qty_vs_state")
    return issues


async def c08_serial_projection(
    session: AsyncSession, *, tenant_id: Any = None, sample_limit: int = 50
) -> dict[str, Any]:
    """Run the C-08 gate and return ``{ok, violations, components, findings, scope_count}``.

    ``tenant_id`` may be a UUID/str or None for all tenants. Read-only; never writes.
    """
    result = await session.execute(text(C08_SQL), {"tenant": str(tenant_id) if tenant_id else None})
    rows = [dict(row._mapping) for row in result]
    components: dict[str, int] = {
        "missing_positioning_history": 0,
        "serial_qty_over_one": 0,
        "serial_qty_negative": 0,
        "serial_qty_vs_state": 0,
        "state_mismatch": 0,
        "location_mismatch": 0,
        "bin_mismatch": 0,
        "status_mismatch": 0,
        "ownership_mismatch": 0,
        "allocation_active_on_terminal_state": 0,
        "committed_without_active_allocation": 0,
    }
    findings: list[dict[str, Any]] = []
    for row in rows:
        issues = _classify(row)
        for issue in issues:
            components[issue] = components.get(issue, 0) + 1
        if issues and len(findings) < sample_limit:
            findings.append(
                {
                    "tenant_id": str(row["tenant_id"]),
                    "serial_id": str(row["serial_id"]),
                    "serial_number": row["serial_number"],
                    "item_id": str(row["item_id"]),
                    "issues": issues,
                    "state": row["state"],
                    "expected_state": expected_serial_state(
                        row["positioning_event"],
                        row["to_location_id"],
                        active_allocations=row["active_allocations"],
                        has_intransit=bool(row["has_intransit"]),
                    ),
                    "positioning_event": row["positioning_event"],
                    "serial_qty": str(row["serial_qty"]),
                    "active_allocations": row["active_allocations"],
                    "current_location_id": str(row["current_location_id"]) if row["current_location_id"] else None,
                    "current_bin_id": str(row["current_bin_id"]) if row["current_bin_id"] else None,
                    "current_status_id": str(row["current_status_id"]) if row["current_status_id"] else None,
                    "ownership": row["ownership"],
                    "to_location_id": str(row["to_location_id"]) if row["to_location_id"] else None,
                    "to_bin_id": str(row["to_bin_id"]) if row["to_bin_id"] else None,
                    "to_status_id": str(row["to_status_id"]) if row["to_status_id"] else None,
                    "to_ownership": row["positioning_ownership"],
                }
            )
    violations = sum(components.values())
    return {
        "check": "C-08",
        "tenant_id": str(tenant_id) if tenant_id else None,
        "scope_count": len(rows),
        "violations": violations,
        "ok": violations == 0,
        "components": components,
        "findings": findings,
        "findings_truncated": None if violations <= sample_limit else True,
    }
