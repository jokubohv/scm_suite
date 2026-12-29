"""One vocabulary for costing methods (D-08 / NetSuite Costing Methods).

Seven methods, matching Oracle NetSuite's *Costing Methods* reference: **Average, FIFO, Group
Average, LIFO, Specific, Lot Numbered, Standard**. ``AVERAGE`` is the default; ``LOT`` is the
repo/DB spelling of NetSuite's *Lot Numbered* method. The enum is deliberately dependency-free so
both ``item_master`` (item setup/validation/CHECK constraint) and ``costing`` (engine/tables)
import the same seven values instead of keeping two drifting literals.

NetSuite documents LIFO as unavailable in AU; that restriction is not enforced here (no
subsidiary/country dimension in this repo) and is recorded in the Phase 3 costing notes.
"""

from __future__ import annotations

from enum import StrEnum


class CostingMethod(StrEnum):
    """Canonical costing-method codes shared by item master and costing (D-08)."""

    AVERAGE = "AVERAGE"
    FIFO = "FIFO"
    GROUP_AVERAGE = "GROUP_AVERAGE"
    LIFO = "LIFO"
    LOT = "LOT"
    SPECIFIC = "SPECIFIC"
    STANDARD = "STANDARD"

    @property
    def label(self) -> str:
        """NetSuite-facing display label (the DB/API value remains the enum code)."""
        return _LABELS[self]

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


_LABELS: dict[CostingMethod, str] = {
    CostingMethod.AVERAGE: "Average",
    CostingMethod.FIFO: "FIFO",
    CostingMethod.GROUP_AVERAGE: "Group Average",
    CostingMethod.LIFO: "LIFO",
    CostingMethod.LOT: "Lot Numbered",
    CostingMethod.SPECIFIC: "Specific",
    CostingMethod.STANDARD: "Standard",
}

#: Ordered tuple of valid DB/API codes (the single source for CHECK constraints and Literals).
COSTING_METHODS: tuple[str, ...] = CostingMethod.values()

DEFAULT_COSTING_METHOD: str = CostingMethod.AVERAGE.value

#: NetSuite display label -> repo code (useful for imports/reports that speak the NetSuite wording).
COSTING_METHOD_BY_LABEL: dict[str, str] = {label: member.value for member, label in _LABELS.items()}

__all__ = [
    "COSTING_METHODS",
    "COSTING_METHOD_BY_LABEL",
    "CostingMethod",
    "DEFAULT_COSTING_METHOD",
]
