"""FS-04 atomic inventory ledger engine (async SQLAlchemy Core).

All posting paths go through :meth:`LedgerService.post`: validate → idempotency → ordered cost-item
advisory locks (when FS-05 costing is injected) → ordered balance locks → append-only
header/lines/details → synchronous balance/bin/lot projections → outbox events, in the caller's
transaction. Commitments and owned documents (adjustment, worksheet, transfer, TO, distribution,
import) use the same transaction/idempotency discipline. No HTTP imports; no writes to other contexts.
"""

from __future__ import annotations

import uuid
from calendar import monthrange
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.document_links import (
    SourceDocumentTypeInactive,
    SourceDocumentTypeNotFound,
    record_ledger_provenance,
    require_source_document_type,
)
from app.core.outbox import emit
from app.core.pagination import PaginationError, clamp_limit, decode_offset_cursor, encode_offset_cursor
from app.modules.inventory_ledger.assembly_tracking import validate_tracked_assemblies
from app.modules.inventory_ledger.errors import (
    IdempotencyConflict,
    InsufficientStock,
    NegativeInventoryBlocked,
    TransactionNotFound,
    UnsupportedPostingType,
    ValidationFailed,
    ledger_error,
)
from app.modules.inventory_ledger.finance_intents import persist_journal_intents
from app.modules.inventory_ledger.worksheet_rules import assert_worksheet_movements_allowed

POSTING_TYPES: tuple[str, ...] = tuple(f"T-{number:02d}" for number in range(1, 31))
#: Posting types whose movements are value-only (qty 0, non-zero value; no inventory position effect).
#: ARCHITECTURE posting table: T-04 vendor bill, T-05 vendor credit, T-06 bill variance, T-19 WIP close,
#: T-24 standard revaluation, T-25 COGS adjustment, T-26 landed cost, T-27 estimated landed cost,
#: T-28 drop-ship (COGS/AP value only, never on-hand).
VALUE_ONLY_POSTING_TYPES: frozenset[str] = frozenset(
    {"T-04", "T-05", "T-06", "T-19", "T-24", "T-25", "T-26", "T-27", "T-28"}
)
#: Canonical ledger `movement_type` written for each value-only posting type (the DB check allows the
#: documented value-only movement classes; callers may pass their source-document label which we normalise).
VALUE_ONLY_MOVEMENT_TYPE = {
    "T-04": "COST_ONLY",
    "T-05": "COST_ONLY",
    "T-06": "VARIANCE",
    "T-19": "COST_ONLY",
    "T-24": "REVALUATION",
    "T-25": "COGS_ADJUST",
    "T-26": "LANDED_COST",
    "T-27": "LANDED_COST",
    "T-28": "DROP_SHIP",
}
SYSTEM_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")
QTY_SCALE = Decimal("0.000000000001")
QTY_ZERO = Decimal("0")
EVENT_BY_TYPE = {
    "T-01": ("inventory.receipt.posted",),
    "T-02": ("inventory.receipt.reversed", "inventory.reversal.posted"),
    "T-03": ("inventory.issued",),
    "T-07": ("inventory.adjusted",),
    "T-08": ("inventory.adjusted",),
    "T-09": ("inventory.transferred",),
    "T-10": ("to.fulfilled", "inventory.in_transit.changed"),
    "T-11": ("to.received", "inventory.in_transit.changed"),
    "T-12": ("inventory.fulfilled", "inventory.issued"),
    "T-13": ("inventory.returned",),
    "T-14": ("inventory.fulfilled", "inventory.issued"),
    "T-20": ("inventory.adjusted",),
    "T-29": ("bin.transferred",),
    "T-30": ("inventory.status_changed", "inventory.availability.changed"),
    "T-04": ("inventory.value.posted",),
    "T-05": ("inventory.value.posted",),
    "T-06": ("inventory.value.posted",),
    "T-19": ("inventory.value.posted",),
    "T-24": ("inventory.value.posted",),
    "T-25": ("inventory.value.posted",),
    "T-26": ("inventory.value.posted", "landed_cost.applied"),
    "T-27": ("inventory.value.posted", "landed_cost.estimated"),
    "T-28": ("inventory.value.posted", "dropship.fulfilled"),
}
REVERSAL_TYPE = {"T-01": "T-02", "T-02": "T-01"}


class NegativePolicy(StrEnum):
    BLOCK = "BLOCK"
    WARN = "WARN"
    ALLOW = "ALLOW"


def utc_now() -> datetime:
    return datetime.now(UTC)


def quantize(value: Any) -> Decimal:
    try:
        decimal = value if isinstance(value, Decimal) else Decimal(str(value))
    except Exception as exc:  # noqa: BLE001
        raise ValidationFailed(f"invalid decimal quantity {value!r}") from exc
    if not decimal.is_finite():
        raise ValidationFailed("quantity must be finite")
    return decimal.quantize(QTY_SCALE, rounding=ROUND_HALF_UP)


def availability(on_hand: Decimal, committed: Decimal) -> Decimal:
    return max(on_hand - committed, QTY_ZERO)


def allocate_detail_values(
    line_value: Any, line_qty: Any, details: Sequence[Mapping[str, Any]]
) -> list[Decimal]:
    """C-02b: allocate a line's ``value_base`` across its detail rows so the details sum exactly.

    Physical lines (``line_qty != 0``) allocate proportionally to each detail's signed quantity
    (``line_value * detail_qty / line_qty``, quantized to 12 dp with ``ROUND_HALF_UP``); the rounding
    residual goes to the **last** detail in line order, so ``SUM(detail.value_base) ==
    line.value_base`` exactly (positive, negative and non-divisible values included). Value-only
    lines (``line_qty == 0``) are not physical allocations: their detail values are left as supplied
    (the default zero-qty/zero-value sentinel is skipped at insert by the posting engine), so C-02b
    is defined on physical lines. Deterministic and DB-free (unit-tested).
    """
    value = quantize(line_value)
    qty = quantize(line_qty)
    rows = list(details)
    if not rows:
        return []
    if qty == 0:
        return [quantize(row.get("value_base", QTY_ZERO)) for row in rows]
    weights = [quantize(row.get("qty_base", QTY_ZERO)) for row in rows]
    total_weight = sum(weights, QTY_ZERO)
    if total_weight == 0:  # defensive: validation requires detail qty to sum to the line qty
        return [value, *[QTY_ZERO] * (len(rows) - 1)]
    allocated = [quantize(value * weight / total_weight) for weight in weights]
    residual = value - sum(allocated, QTY_ZERO)
    allocated[-1] = quantize(allocated[-1] + residual)
    return allocated


def _as_uuid(value: Any, *, field: str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise ValidationFailed(f"invalid {field}") from exc


def _as_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValidationFailed(f"invalid transaction_date {value!r}") from exc


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        text_value = format(value, "f")
        if "." in text_value:
            text_value = text_value.rstrip("0").rstrip(".")
        return text_value or "0"
    if isinstance(value, list | tuple | set):
        return [_jsonable(item) for item in value]
    return value


def validate_command(command: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise/validate a PostingCommand; returns canonical dict with Decimal movements."""
    posting_type = str(command.get("posting_type") or command.get("transaction_type") or "").upper()
    if posting_type not in POSTING_TYPES:
        raise UnsupportedPostingType(f"posting type {posting_type!r} is not a ledged movement type")
    raw_movements = command.get("movements") or command.get("lines")
    if not isinstance(raw_movements, list) or not raw_movements:
        raise ValidationFailed("at least one movement is required")
    movements: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_movements, start=1):
        if not isinstance(raw, Mapping):
            raise ValidationFailed(f"movement {index} must be an object")
        raw_qty = raw.get("qty", raw.get("qty_base"))
        value_only_type = posting_type in VALUE_ONLY_POSTING_TYPES
        qty = QTY_ZERO if raw_qty is None and value_only_type else quantize(raw_qty)
        value_base = quantize(raw.get("value_base", raw.get("value_delta", 0)))
        value_txn = quantize(raw.get("value_txn", raw.get("value_delta", value_base)))
        if value_only_type:
            if qty != 0:
                raise ValidationFailed(
                    f"movement {index}: posting type {posting_type} is value-only and must have qty=0"
                )
            if value_base == 0:
                raise ValidationFailed(
                    f"movement {index}: value-only posting requires a non-zero value"
                )
        elif qty == 0:
            raise ValidationFailed(f"movement {index} quantity must be non-zero")
        line: dict[str, Any] = {
            "line_number": index,
            "item_id": _as_uuid(raw.get("item_id"), field="item_id"),
            "location_id": _as_uuid(raw.get("location_id"), field="location_id"),
            "inventory_status_id": _as_uuid(raw.get("inventory_status_id"), field="inventory_status_id"),
            "ownership": str(raw.get("ownership") or "OWNED").upper(),
            "qty_class": str(raw.get("qty_class") or "ON_HAND").upper(),
            "lot_id": _as_uuid(raw["lot_id"], field="lot_id") if raw.get("lot_id") else None,
            "serial_id": _as_uuid(raw["serial_id"], field="serial_id") if raw.get("serial_id") else None,
            "uom_id": _as_uuid(raw["uom_id"], field="uom_id") if raw.get("uom_id") else None,
            "qty_uom": quantize(raw.get("qty_uom", qty)),
            "conversion_factor": quantize(raw.get("conversion_factor", 1)),
            "qty_base": qty,
            "value_base": value_base,
            "value_txn": value_txn,
            "value_only": value_only_type,
            "unit_cost": quantize(raw["unit_cost"]) if raw.get("unit_cost") is not None else None,
            "movement_type": (
                VALUE_ONLY_MOVEMENT_TYPE.get(posting_type, "COST_ONLY")
                if value_only_type
                else str(raw.get("movement_type") or "ADJUSTMENT").upper()
            ),
            "movement_direction": (
                "VALUE_ONLY" if value_only_type else str(raw.get("movement_direction") or ("IN" if qty > 0 else "OUT")).upper()
            ),
            "reason_code_id": _as_uuid(raw["reason_code_id"], field="reason_code_id") if raw.get("reason_code_id") else None,
            "source_line_ref": raw.get("source_line_ref"),
            "class_ref": raw.get("class_ref"),
            "department_ref": raw.get("department_ref"),
            "subsidiary_ref": raw.get("subsidiary_ref"),
            "cost_object_id": _as_uuid(raw["cost_object_id"], field="cost_object_id") if raw.get("cost_object_id") else None,
            # BUG-007: reversal movements carry the original line id so costing can replay its entries.
            "reversal_of_line_id": (
                _as_uuid(raw["reversal_of_line_id"], field="reversal_of_line_id")
                if raw.get("reversal_of_line_id")
                else None
            ),
            # F2/F7: reversal lines carry the reversed ledger line's original movement type so the
            # canonical posting-rule mapping keeps WIP component lines (WIP_ISSUE inside T-18) on
            # WIPISS when a reversal is posted.
            "reversal_of_movement_type": (
                str(raw["reversal_of_movement_type"]).upper()
                if raw.get("reversal_of_movement_type")
                else None
            ),
            "details": [],
        }
        if line["ownership"] not in {"OWNED", "CONSIGNED", "IN_TRANSIT"}:
            raise ValidationFailed("invalid ownership")
        if line["qty_class"] not in {"ON_HAND", "IN_TRANSIT"}:
            raise ValidationFailed("invalid qty_class")
        detail_rows = raw.get("details") or []
        if detail_rows:
            detail_total = QTY_ZERO
            for detail in detail_rows:
                if not isinstance(detail, Mapping):
                    raise ValidationFailed("details must be objects")
                detail_qty = quantize(detail.get("qty", detail.get("qty_base")))
                detail_total += detail_qty
                line["details"].append(
                    {
                        "bin_id": _as_uuid(detail["bin_id"], field="bin_id") if detail.get("bin_id") else None,
                        "lot_id": _as_uuid(detail["lot_id"], field="lot_id") if detail.get("lot_id") else None,
                        "serial_id": _as_uuid(detail["serial_id"], field="serial_id") if detail.get("serial_id") else None,
                        "inventory_status_id": _as_uuid(detail.get("inventory_status_id") or line["inventory_status_id"], field="inventory_status_id"),
                        "ownership": str(detail.get("ownership") or line["ownership"]).upper(),
                        "qty_base": detail_qty,
                        "value_base": quantize(detail.get("value_base", QTY_ZERO)),
                    }
                )
            if detail_total != qty:
                raise ValidationFailed(f"movement {index} details do not sum to the line quantity")
        else:
            line["details"].append(
                {
                    "bin_id": _as_uuid(raw["bin_id"], field="bin_id") if raw.get("bin_id") else None,
                    "lot_id": line["lot_id"],
                    "serial_id": line["serial_id"],
                    "inventory_status_id": line["inventory_status_id"],
                    "ownership": line["ownership"],
                    "qty_base": qty,
                    "value_base": line["value_base"],
                }
            )
        movements.append(line)
    # D-09/P4-3: the legacy free-text source reference stays on the transaction header for the
    # compatibility window; new postings use the exact registered code (no case folding —
    # ``quality.inspection`` keeps its dotted lower-case legacy form) and a real UUID id.
    raw_source_type = command.get("source_doc_type")
    if raw_source_type is not None and not isinstance(raw_source_type, str):
        raise ValidationFailed("source_doc_type must be a string")
    source_doc_type = raw_source_type.strip() if isinstance(raw_source_type, str) else None
    if source_doc_type == "":
        source_doc_type = None
    raw_source_id = command.get("source_doc_id")
    source_doc_id = (
        _as_uuid(raw_source_id, field="source_doc_id") if raw_source_id not in (None, "") else None
    )
    raw_reversal_of = command.get("reversal_of_transaction_id")
    reversal_of_transaction_id = (
        _as_uuid(raw_reversal_of, field="reversal_of_transaction_id")
        if raw_reversal_of not in (None, "")
        else None
    )
    return {
        "posting_type": posting_type,
        "transaction_date": _as_date(command.get("transaction_date") or utc_now().date()),
        "source_doc_type": source_doc_type,
        "source_doc_id": source_doc_id,
        "external_ref": command.get("external_ref"),
        "currency_code": str(command["currency_code"]).upper() if command.get("currency_code") else None,
        "exchange_rate": quantize(command.get("exchange_rate", 1)),
        "idempotency_key": command.get("idempotency_key"),
        "correlation_id": command.get("correlation_id"),
        "import_batch_id": (
            _as_uuid(command["import_batch_id"], field="import_batch_id")
            if command.get("import_batch_id")
            else None
        ),
        "memo": command.get("memo"),
        "negative_policy_override": command.get("negative_policy_override"),
        "allow_unallocated": bool(command.get("allow_unallocated", False)),
        "movements": movements,
        "value_only": posting_type in VALUE_ONLY_POSTING_TYPES,
        "reversal_of_transaction_id": reversal_of_transaction_id,
        "reversal_reason": command.get("reversal_reason"),
    }


class LedgerService:
    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID | str, *, costing: Any | None = None) -> None:
        self.session = session
        self.tenant_id = tenant_id if isinstance(tenant_id, uuid.UUID) else uuid.UUID(str(tenant_id))
        self._sequence_key = f"ledger_seq:{self.tenant_id}"
        self.costing = costing

    # -- low-level helpers --------------------------------------------------------------------
    async def _exec(self, sql: str, **params: Any):
        return await self.session.execute(text(sql), {"tenant_id": self.tenant_id, **params})

    async def _one(self, sql: str, **params: Any) -> dict[str, Any] | None:
        row = (await self._exec(sql, **params)).mappings().first()
        return dict(row) if row else None

    async def _all(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in (await self._exec(sql, **params)).mappings().all()]

    async def _scalar(self, sql: str, **params: Any) -> Any:
        return (await self._exec(sql, **params)).scalar_one_or_none()

    async def _emit(self, event_type: str, *, aggregate_id: uuid.UUID | str, payload: Mapping[str, Any], version: int = 1) -> str:
        row = await emit(
            self.session,
            event_type=event_type,
            tenant_id=str(self.tenant_id),
            aggregate_type="inventory_transaction",
            aggregate_id=str(aggregate_id),
            payload=_jsonable(dict(payload)),
            aggregate_version=max(1, int(version)),
        )
        return str(row["event_id"])

    async def _next_sequence(self) -> int:
        await self._exec("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))", key=self._sequence_key)
        current = await self._scalar("SELECT max(ledger_sequence) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id")
        return int(current or 0) + 1

    # -- pure/policy helpers ------------------------------------------------------------------
    async def _negative_policy(self, transaction_type: str) -> NegativePolicy:
        override = None
        row = await self._one(
            "SELECT value FROM platform.tenant_setting WHERE tenant_id = :tenant_id AND namespace = 'inventory' AND key = 'negative_inventory_policy'"
        )
        if row is not None:
            override = str(row["value"]).strip('"').upper()
        try:
            return NegativePolicy(override or "BLOCK")
        except ValueError:
            return NegativePolicy.BLOCK

    # -- fiscal period gate (M-23 / C-20) ------------------------------------------------------
    async def _explicit_fiscal_periods(self) -> list[dict[str, Any]]:
        """Explicit finance calendar rows (the ledger's repo-default ``AUTO-*`` months excluded)."""
        return await self._all(
            "SELECT id, period_key, start_date, end_date, status FROM platform.fiscal_period "
            "WHERE tenant_id = :tenant_id AND period_key NOT LIKE 'AUTO-%' ORDER BY start_date, end_date, id"
        )

    @staticmethod
    def _period_covers(period: Mapping[str, Any], day: date) -> bool:
        start, end = period["start_date"], period["end_date"]
        start = start if isinstance(start, date) else _as_date(start)
        end = end if isinstance(end, date) else _as_date(end)
        return start <= day <= end

    @staticmethod
    def _period_block_error(period: Mapping[str, Any], day: date) -> Any:
        status = str(period["status"])
        code = {"CLOSED": "FISCAL_PERIOD_CLOSED", "LOCKED": "FISCAL_PERIOD_LOCKED"}.get(
            status, "FISCAL_PERIOD_NOT_OPEN"
        )
        return ledger_error(
            f"fiscal period {period['period_key']} is {status}; posting on {day.isoformat()} is blocked",
            code=code,
            http_status=409,
        )

    async def _post_to_open_period_when_closed(self) -> bool:
        """Tenant flag (default false): closed-period corrections shift to the earliest open period."""
        row = await self._one(
            "SELECT value FROM platform.tenant_setting WHERE tenant_id = :tenant_id AND namespace = 'inventory' "
            "AND key IN ('inventory.post_to_open_period_when_closed', 'post_to_open_period_when_closed') "
            "ORDER BY key LIMIT 1"
        )
        if row is None:
            return False
        value = row["value"]
        if isinstance(value, bool):
            return value
        return str(value).strip('"').lower() in {"1", "true", "yes", "on"}

    async def _default_monthly_period(self, day: date) -> dict[str, Any]:
        """Repo-default calendar for a tenant with no explicit finance calendar: monthly OPEN period.

        The platform layer exposes no fiscal-calendar provisioning for new tenants, while C-20 requires
        every posted row to carry a real ``fiscal_period_id``. When a tenant has no explicit (non
        ``AUTO-``) period rows, the ledger materialises ``AUTO-YYYY-MM`` covering the transaction month
        (OPEN). Explicit finance periods always take precedence and ignore these rows; see
        phase3/fiscal-c02b.md (deliberate repo extension, not NetSuite parity).
        """
        period_key = f"AUTO-{day:%Y-%m}"
        row = await self._one(
            "SELECT id, period_key, start_date, end_date, status FROM platform.fiscal_period "
            "WHERE tenant_id = :tenant_id AND period_key = :key",
            key=period_key,
        )
        if row is None:
            start = day.replace(day=1)
            end = date(day.year, day.month, monthrange(day.year, day.month)[1])
            await self._exec(
                "INSERT INTO platform.fiscal_period (id, tenant_id, period_key, start_date, end_date, status) "
                "VALUES (:id, :tenant_id, :key, :start, :end, 'OPEN') "
                "ON CONFLICT (tenant_id, period_key) DO NOTHING",
                id=uuid.uuid4(),
                key=period_key,
                start=start,
                end=end,
            )
            row = await self._one(
                "SELECT id, period_key, start_date, end_date, status FROM platform.fiscal_period "
                "WHERE tenant_id = :tenant_id AND period_key = :key",
                key=period_key,
            )
        if row is None:  # pragma: no cover - defensive
            raise ledger_error(
                "default fiscal period could not be materialised",
                code="FISCAL_PERIOD_NOT_FOUND",
                http_status=409,
            )
        return row

    async def _backdate_flag(self, requested: date) -> tuple[bool, date | None]:
        latest = await self._scalar(
            "SELECT max(transaction_date) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id"
        )
        if latest is None:
            return False, None
        latest_date = latest if isinstance(latest, date) else _as_date(latest)
        if requested < latest_date:
            return True, requested
        return False, None

    async def _resolve_fiscal_period(
        self, requested: date, *, reversal_of: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """M-23 / C-20: resolve the effective date + fiscal period for a posting (or reversal).

        * Explicit finance calendar (non-``AUTO-`` rows) wins: the date must fall in exactly one
          period; ``OPEN`` posts, ``CLOSED`` is rejected unless tenant flag
          ``inventory.post_to_open_period_when_closed`` is set, ``LOCKED`` is always rejected, and a
          date not covered by any period is ``FISCAL_PERIOD_NOT_FOUND``.
        * Closed-period correction (flag on): the **earliest OPEN explicit period after** the requested
          date wins; ``transaction_date`` is shifted to that period's ``start_date``,
          ``backdated_original_date`` keeps the requested date and ``period_shifted=True``.
        * No explicit calendar for the tenant: the repo-default monthly OPEN period
          ``AUTO-YYYY-MM`` is materialised so every posted row has a real ``fiscal_period_id``.
        * An OPEN posting dated before the tenant's latest existing ledger transaction date is marked
          ``is_backdated=True`` with ``backdated_original_date=requested``.
        * Reversal (R-06): original ``transaction_date`` when its period is OPEN (not marked
          backdated); otherwise the earliest OPEN period after it with ``backdated_original_date``
          preserved and ``period_shifted=True``; no open period -> rejected.
        """
        if reversal_of is not None:
            raw_original = reversal_of["transaction_date"]
            original = raw_original if isinstance(raw_original, date) else _as_date(raw_original)
            explicit = await self._explicit_fiscal_periods()
            covering = [period for period in explicit if self._period_covers(period, original)]
            if len(covering) > 1:
                raise ledger_error(
                    f"multiple fiscal periods cover {original.isoformat()}: "
                    + ", ".join(str(period["period_key"]) for period in covering),
                    code="FISCAL_PERIOD_AMBIGUOUS",
                    http_status=409,
                )
            if covering and str(covering[0]["status"]) == "OPEN":
                return {
                    "fiscal_period_id": covering[0]["id"],
                    "transaction_date": original,
                    "is_backdated": False,
                    "backdated_original_date": None,
                    "period_shifted": False,
                }
            if not covering:
                # Original was posted under the repo-default monthly calendar: that AUTO period is OPEN.
                auto = await self._one(
                    "SELECT id, status FROM platform.fiscal_period WHERE tenant_id = :tenant_id AND period_key = :key",
                    key=f"AUTO-{original:%Y-%m}",
                )
                if auto is not None and str(auto["status"]) == "OPEN":
                    return {
                        "fiscal_period_id": auto["id"],
                        "transaction_date": original,
                        "is_backdated": False,
                        "backdated_original_date": None,
                        "period_shifted": False,
                    }
                if not explicit:
                    # Legacy row posted before the fiscal gate, for a tenant with no explicit finance
                    # calendar: materialise the repo-default month for the original date and treat it
                    # as OPEN (nothing finance-configured applies to it).
                    auto = await self._default_monthly_period(original)
                    return {
                        "fiscal_period_id": auto["id"],
                        "transaction_date": original,
                        "is_backdated": False,
                        "backdated_original_date": None,
                        "period_shifted": False,
                    }
            candidates = [
                period for period in explicit
                if str(period["status"]) == "OPEN" and period["start_date"] > original
            ]
            if not candidates:
                raise ledger_error(
                    f"cannot reverse a transaction dated {original.isoformat()}: its fiscal period is "
                    "not OPEN and no later OPEN fiscal period exists",
                    code="FISCAL_PERIOD_CLOSED",
                    http_status=409,
                )
            target = min(candidates, key=lambda period: (period["start_date"], str(period["period_key"])))
            return {
                "fiscal_period_id": target["id"],
                "transaction_date": target["start_date"],
                "is_backdated": True,
                "backdated_original_date": original,
                "period_shifted": True,
            }
        explicit = await self._explicit_fiscal_periods()
        covering = [period for period in explicit if self._period_covers(period, requested)]
        if explicit:
            if not covering:
                raise ledger_error(
                    f"no fiscal period covers {requested.isoformat()}; configure the finance calendar "
                    "or post into an OPEN period",
                    code="FISCAL_PERIOD_NOT_FOUND",
                    http_status=409,
                )
            if len(covering) > 1:
                raise ledger_error(
                    f"multiple fiscal periods cover {requested.isoformat()}: "
                    + ", ".join(str(period["period_key"]) for period in covering),
                    code="FISCAL_PERIOD_AMBIGUOUS",
                    http_status=409,
                )
            period = covering[0]
            status = str(period["status"])
            if status == "OPEN":
                backdated, original_date = await self._backdate_flag(requested)
                return {
                    "fiscal_period_id": period["id"],
                    "transaction_date": requested,
                    "is_backdated": backdated,
                    "backdated_original_date": original_date,
                    "period_shifted": False,
                }
            if status == "LOCKED":
                raise self._period_block_error(period, requested)
            if not await self._post_to_open_period_when_closed():
                raise self._period_block_error(period, requested)
            candidates = [
                candidate for candidate in explicit
                if str(candidate["status"]) == "OPEN" and candidate["start_date"] > requested
            ]
            if not candidates:
                raise ledger_error(
                    f"fiscal period {period['period_key']} is CLOSED and no later OPEN fiscal period "
                    f"exists for a {requested.isoformat()} correction",
                    code="FISCAL_PERIOD_CLOSED",
                    http_status=409,
                )
            target = min(candidates, key=lambda candidate: (candidate["start_date"], str(candidate["period_key"])))
            return {
                "fiscal_period_id": target["id"],
                "transaction_date": target["start_date"],
                "is_backdated": True,
                "backdated_original_date": requested,
                "period_shifted": True,
            }
        auto = await self._default_monthly_period(requested)
        if str(auto["status"]) != "OPEN":
            raise self._period_block_error(auto, requested)
        backdated, original_date = await self._backdate_flag(requested)
        return {
            "fiscal_period_id": auto["id"],
            "transaction_date": requested,
            "is_backdated": backdated,
            "backdated_original_date": original_date,
            "period_shifted": False,
        }

    @staticmethod
    def _balance_delta(movements: Iterable[Mapping[str, Any]]) -> dict[tuple, Decimal]:
        """Aggregate balance deltas at the physical dimension carried by each detail.

        A movement can carry line-level quantity while its physical lot/serial/status/bin dimensions
        live on ``details`` (receipts, transfers, counts). Using the line's null ``lot_id`` here would
        create an aggregate balance row and hide lot-specific availability.
        """
        deltas: dict[tuple, Decimal] = {}
        for movement in movements:
            details = movement.get("details") or []
            if details:
                for detail in details:
                    key = (
                        movement["item_id"], movement["location_id"],
                        detail.get("inventory_status_id") or movement["inventory_status_id"],
                        detail.get("ownership") or movement["ownership"], movement["qty_class"],
                        detail.get("lot_id") if detail.get("lot_id") is not None else movement.get("lot_id"),
                        detail.get("serial_id") if detail.get("serial_id") is not None else movement.get("serial_id"),
                    )
                    deltas[key] = deltas.get(key, QTY_ZERO) + detail.get("qty_base", QTY_ZERO)
            else:
                key = (
                    movement["item_id"], movement["location_id"], movement["inventory_status_id"],
                    movement["ownership"], movement["qty_class"], movement.get("lot_id"), movement.get("serial_id"),
                )
                deltas[key] = deltas.get(key, QTY_ZERO) + movement["qty_base"]
        return deltas

    @staticmethod
    def _bin_delta(movements: Iterable[Mapping[str, Any]]) -> dict[tuple, Decimal]:
        """Aggregate ON_HAND bin deltas exactly as ``_apply_balance_deltas`` writes them."""
        deltas: dict[tuple, Decimal] = {}
        for movement in movements:
            for detail in movement.get("details") or []:
                if detail.get("bin_id") is not None and movement["qty_class"] == "ON_HAND":
                    key = (
                        movement["item_id"], movement["location_id"], detail["bin_id"],
                        movement["inventory_status_id"], detail["ownership"], detail["lot_id"],
                        detail["serial_id"],
                    )
                    deltas[key] = deltas.get(key, QTY_ZERO) + detail["qty_base"]
        return deltas

    # -- posting ------------------------------------------------------------------------------
    async def _tenant_base_currency(self) -> str | None:
        value = await self._scalar(
            "SELECT base_currency_code FROM platform.tenant WHERE id = :tenant_id"
        )
        return str(value).upper() if value else None

    async def post(self, command: Mapping[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
        validated = validate_command(command)
        if not validated.get("currency_code"):
            # The ledger records amounts in the tenant's base currency. Posting paths that do not
            # carry a document currency must inherit it from the tenant instead of the DB default.
            validated["currency_code"] = await self._tenant_base_currency() or "USD"
        key = idempotency_key or validated.get("idempotency_key")
        if not key:
            raise ledger_error("Idempotency-Key or idempotency_key is required", code="IDEMPOTENCY_KEY_REQUIRED", http_status=400)
        validated["idempotency_key"] = str(key)
        # Serialise concurrent retries for the same key before the second-line unique check.
        await self._exec("SELECT pg_advisory_xact_lock(hashtextextended(:ikey, 0))", ikey=f"idem:{self.tenant_id}:{key}")
        existing = await self._one(
            "SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND idempotency_key = :key",
            key=str(key),
        )
        if existing is not None:
            return await self._result(existing)
        # M-23 / C-20: resolve the reversal target early (the D-09 legacy pass-through rule and the
        # fiscal period/backdate resolution below both need it). Raises 404 for an unknown target.
        reversal_original: Mapping[str, Any] | None = None
        if validated.get("reversal_of_transaction_id"):
            reversal_original = await self._one(
                "SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND id = :id",
                id=_as_uuid(validated["reversal_of_transaction_id"], field="reversal_of_transaction_id"),
            )
            if reversal_original is None:
                raise TransactionNotFound("reversal target transaction not found")
        # P4-5a: T-08 is the absolute worksheet posting type. Even a direct PostingPort /
        # generic-route T-08 may not use lot/serial or numbered items, consigned/non-OWNED
        # ownership, inactive items, or more than 1,000 lines. Reversals of existing T-08 rows
        # stay allowed so an older (pre-hardening) worksheet can still be reversed.
        if validated["posting_type"] == "T-08" and not validated.get("reversal_of_transaction_id"):
            await assert_worksheet_movements_allowed(self.session, self.tenant_id, validated["movements"])
        # D-09/P4-3: source-document provenance. Every new posting that carries a source_doc_type
        # must name a registered, active code in platform.source_document_type; a source_doc_id
        # requires a typed source (an untyped id cannot write a typed edge). The legacy free-text
        # columns remain on the header for the compatibility window, and existing-row replays
        # returned above stay readable even if a pre-0042 row carries an unregistered label.
        # Compatibility exception: a *reversal* of an existing row inherits that row's source
        # reference verbatim; when the inherited code is unregistered or retired it is passed
        # through on the reversal header (no LEDGER_SOURCE edge, since an unregistered code may not
        # be the from_type of a provenance edge) and the reversal still gets its LEDGER_REVERSAL
        # edge. Arbitrary new postings with an unknown/inactive code remain rejected 422.
        legacy_source_passthrough = False
        raw_original_source_type = (
            reversal_original.get("source_doc_type")
            if reversal_original is not None and reversal_original.get("source_doc_type") is not None
            else None
        )
        original_source_type = (
            str(raw_original_source_type).strip() or None if raw_original_source_type is not None else None
        )
        inherited_source = bool(
            reversal_original is not None
            and original_source_type == validated["source_doc_type"]
            and reversal_original.get("source_doc_id") == validated["source_doc_id"]
        )
        if validated["source_doc_id"] is not None and not validated["source_doc_type"]:
            if inherited_source:
                # Legacy row with an untyped source id: the reversal inherits it verbatim, writes
                # only LEDGER_REVERSAL and does not fabricate a typed LEDGER_SOURCE edge.
                legacy_source_passthrough = True
            else:
                raise ledger_error(
                    "source_doc_id requires a registered source_doc_type",
                    code="SOURCE_DOCUMENT_TYPE_REQUIRED",
                    http_status=422,
                )
        if validated["source_doc_type"]:
            try:
                await require_source_document_type(self.session, validated["source_doc_type"])
            except SourceDocumentTypeNotFound as exc:
                if not inherited_source:
                    raise ledger_error(
                        str(exc), code="UNKNOWN_SOURCE_DOCUMENT_TYPE", http_status=422
                    ) from exc
                legacy_source_passthrough = True
            except SourceDocumentTypeInactive as exc:
                if not inherited_source:
                    raise ledger_error(
                        str(exc), code="SOURCE_DOCUMENT_TYPE_INACTIVE", http_status=422
                    ) from exc
                legacy_source_passthrough = True
        # M-23 / C-20: resolve the fiscal period + backdate/period-shift flags BEFORE any valuation or
        # insert. Raises (409 FISCAL_PERIOD_*) closed/locked/missing periods without touching anything.
        fiscal = await self._resolve_fiscal_period(
            validated["transaction_date"], reversal_of=reversal_original
        )
        validated["transaction_date"] = fiscal["transaction_date"]
        validated["fiscal_period_id"] = fiscal["fiscal_period_id"]
        validated["is_backdated"] = fiscal["is_backdated"]
        validated["backdated_original_date"] = fiscal["backdated_original_date"]
        validated["period_shifted"] = fiscal["period_shifted"]
        value_only = bool(validated.get("value_only"))
        policy = NegativePolicy.ALLOW if value_only else await self._negative_policy(validated["posting_type"])
        deltas: dict[tuple, Decimal] = {} if value_only else self._balance_delta(validated["movements"])
        # FS-05 cost-object serialization: when costing is injected, every item referenced by the
        # posting takes a transaction-scoped advisory lock BEFORE any balance-row FOR UPDATE and
        # before valuation/persistence, in deterministic sorted order. The item-level key is a safe
        # superset of the derived cost object (method/group/lot/serial/status/ownership/qty_class):
        # it covers cross-balance-row layered races, group-average cross-location writes, first-receipt
        # get_or_create_item_cost creation and value-only documents (record_value_document). Locks are
        # held until commit/rollback. See app/modules/costing/locks.py.
        if self.costing is not None:
            from app.modules.costing.locks import acquire_cost_object_item_locks

            await acquire_cost_object_item_locks(
                self.session,
                self.tenant_id,
                (movement["item_id"] for movement in validated["movements"]),
            )
        if not value_only:
            await validate_tracked_assemblies(self.session, self.tenant_id, validated)
        # Ordered row locks; BLOCK policy rejects a resulting negative ON_HAND position.
        for position in sorted(deltas, key=lambda item: tuple(str(part) for part in item)):
            item_id, location_id, status_id, ownership, qty_class, lot_id, serial_id = position
            row = await self._one(
                "SELECT id, qty_on_hand FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant_id AND item_id = :item AND location_id = :location AND inventory_status_id = :status "
                "AND ownership = :ownership AND qty_class = :qty_class AND lot_id IS NOT DISTINCT FROM :lot AND serial_id IS NOT DISTINCT FROM :serial FOR UPDATE",
                item=item_id, location=location_id, status=status_id, ownership=ownership, qty_class=qty_class, lot=lot_id, serial=serial_id,
            )
            current = Decimal(str(row["qty_on_hand"])) if row else QTY_ZERO
            resulting = current + deltas[position]
            if resulting < 0 and qty_class == "ON_HAND" and policy is NegativePolicy.BLOCK:
                raise NegativeInventoryBlocked(
                    "negative inventory is blocked for this position",
                    details={"item_id": str(item_id), "location_id": str(location_id), "qty_on_hand": format(resulting, "f")},
                )
        # BUG-002: bin-level projection must never go negative. A net-zero location movement (e.g.
        # T-29 putaway bin transfer) can otherwise drive the source bin negative while the
        # location-level balance check above stays satisfied (sum unchanged).
        if not value_only:
            bin_deltas = self._bin_delta(validated["movements"])
            for bin_key in sorted(bin_deltas, key=lambda item: tuple(str(part) for part in item)):
                item_id, location_id, bin_id, status_id, ownership, lot_id, serial_id = bin_key
                delta = bin_deltas[bin_key]
                if delta >= 0:
                    continue
                row = await self._one(
                    "SELECT id, qty_on_hand FROM inventory_ledger.inventory_balance_bin "
                    "WHERE tenant_id = :tenant_id AND item_id = :item AND location_id = :location AND bin_id = :bin "
                    "AND inventory_status_id = :status AND ownership = :ownership "
                    "AND lot_id IS NOT DISTINCT FROM :lot AND serial_id IS NOT DISTINCT FROM :serial FOR UPDATE",
                    item=item_id, location=location_id, bin=bin_id, status=status_id, ownership=ownership,
                    lot=lot_id, serial=serial_id,
                )
                current = Decimal(str(row["qty_on_hand"])) if row else QTY_ZERO
                resulting = current + delta
                if resulting < 0:
                    raise InsufficientStock(
                        "bin quantity would go negative",
                        details={
                            "item_id": str(item_id),
                            "location_id": str(location_id),
                            "bin_id": str(bin_id),
                            "qty_on_hand": format(current, "f"),
                            "requested_delta": format(delta, "f"),
                        },
                    )
        sequence = await self._next_sequence()
        transaction_id = uuid.uuid4()
        posting_at = utc_now()
        # Stable per-line ids for the whole posting (costing + insert use the same id).
        for movement in validated["movements"]:
            movement["_line_id"] = uuid.uuid4()
        # FS-05 valuation (steps 8/9/13): compute/persist costing BEFORE the append-only line insert and
        # write the final value columns in the insert itself (the append-only trigger forbids line UPDATE).
        # F2: per-line GL instructions returned by the costing adapter are collected here and
        # persisted as platform.finance_journal_intent rows after the header/lines exist, in this
        # same posting transaction (see persist_journal_intents call below).
        pending_intents: list[dict[str, Any]] = []
        if self.costing is not None and not value_only:
            for movement in validated["movements"]:
                line_id = movement["_line_id"]
                try:
                    costed = await self.costing.value_line(
                        item_id=movement["item_id"], location_id=movement["location_id"], qty=movement["qty_base"],
                        movement_type=movement["movement_type"], transaction_date=validated["transaction_date"],
                        transaction_id=transaction_id, line_id=line_id, lot_id=movement["lot_id"],
                        serial_id=movement["serial_id"], unit_cost=movement["unit_cost"],
                        value_delta=movement["value_base"] if movement["value_base"] != 0 else None,
                        # D-07/D-02: the costing adapter needs the quantity class to tell an IN_TRANSIT
                        # transfer leg from an ON_HAND position (group-average in-transit policy).
                        qty_class=movement["qty_class"],
                        # M-23: the costing journal carries the posting's fiscal period.
                        fiscal_period_id=validated["fiscal_period_id"],
                        # F2/W1: a period-shifted posting carries its flag onto the cost journal.
                        period_shifted=validated["period_shifted"],
                        reversal_of_transaction_id=validated.get("reversal_of_transaction_id"),
                        reversal_of_line_id=movement.get("reversal_of_line_id"),
                        reason=validated["memo"],
                        posting_type=validated["posting_type"],
                        ownership=movement["ownership"],
                        original_movement_type=movement.get("reversal_of_movement_type"),
                    )
                except Exception as exc:  # noqa: BLE001 - typed costing errors abort the posting
                    raise ledger_error(f"costing valuation failed: {exc}", code="COSTING_ERROR", http_status=409) from exc
                line_intents = costed.get("gl_intents") or []
                if line_intents:
                    pending_intents.append({"movement": movement, "intents": line_intents})
                value = costed.get("value_delta")
                if value is not None:
                    movement["value_base"] = Decimal(str(value))
                    movement["value_txn"] = Decimal(str(value))
                    movement["unit_cost"] = Decimal(str(costed.get("unit_cost"))) if costed.get("unit_cost") is not None else movement["unit_cost"]
                    movement["cost_estimated"] = bool(costed.get("estimated", False))
        # C-02b: allocate each line's final value_base across its detail rows so
        # SUM(detail.value_base) == line.value_base exactly (rounding residual on the last detail).
        for movement in validated["movements"]:
            allocated_values = allocate_detail_values(
                movement["value_base"], movement["qty_base"], movement["details"]
            )
            for detail, allocated_value in zip(movement["details"], allocated_values, strict=True):
                detail["value_base"] = allocated_value
        total_qty = sum((movement["qty_base"] for movement in validated["movements"]), QTY_ZERO)
        total_value = sum((movement["value_base"] for movement in validated["movements"]), QTY_ZERO)
        # FS-04 §5.10 / FS-05 §5.4: propagate the costing ``estimated`` flag to the ledger header
        # (reporting V-01 and the transaction API read the header flag) and per line. Value-only
        # postings never run the line valuation loop, so they stay false. The header flag is the OR
        # of its lines: a reversal whose OUT leg consumes an estimated layer therefore has header
        # ``cost_estimated=true`` (its inbound reversal leg stays false), while normal known-cost
        # transfers, their reversals and value-only postings stay false.
        cost_estimated = any(
            bool(movement.get("cost_estimated", False)) for movement in validated["movements"]
        )
        try:
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_transaction
                    (id, tenant_id, transaction_type, transaction_date, posting_at, ledger_sequence, source_doc_type,
                     source_doc_id, external_ref, reversal_of_transaction_id, reversal_reason, currency_code,
                     exchange_rate, total_qty_base, total_value_base, idempotency_key, import_batch_id, correlation_id,
                     memo, fiscal_period_id, is_backdated, backdated_original_date, period_shifted, cost_estimated,
                     created_at, updated_at, version)
                VALUES (:id, :tenant_id, :type, :date, :posting_at, :sequence, :source_type, :source_id, :external,
                        :reversal_of, :reversal_reason, :currency, :exchange_rate, :total_qty, :total_value, :key,
                        :import_batch, :correlation, :memo, :period, :backdated, :original_date, :shifted,
                        :cost_estimated, now(), now(), 1)
                """,
                id=transaction_id, type=validated["posting_type"], date=validated["transaction_date"], posting_at=posting_at,
                sequence=sequence, source_type=validated["source_doc_type"], source_id=validated["source_doc_id"],
                external=validated["external_ref"], reversal_of=validated["reversal_of_transaction_id"],
                reversal_reason=validated["reversal_reason"], currency=validated["currency_code"],
                exchange_rate=validated["exchange_rate"], total_qty=total_qty, total_value=total_value, key=str(key),
                import_batch=validated["import_batch_id"], correlation=validated["correlation_id"], memo=validated["memo"],
                period=validated["fiscal_period_id"], backdated=validated["is_backdated"],
                original_date=validated["backdated_original_date"], shifted=validated["period_shifted"],
                cost_estimated=cost_estimated,
            )
        except IntegrityError as exc:
            # Concurrent same-key insert: replay the winner.
            winner = await self._one(
                "SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND idempotency_key = :key",
                key=str(key),
            )
            if winner is not None:
                return await self._result(winner)
            raise IdempotencyConflict("posting key conflict") from exc
        for line in validated["movements"]:
            line_id = line.get("_line_id") or uuid.uuid4()
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_transaction_line
                    (id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, inventory_status_id,
                     ownership, qty_class, lot_id, serial_id, uom_id, qty_uom, conversion_factor, qty_base, value_base,
                     value_txn, unit_cost, movement_type, movement_direction, reason_code_id, source_line_ref, class_ref,
                     department_ref, subsidiary_ref, cost_object_id, cost_estimated, transaction_date, created_at, updated_at, version)
                VALUES (:id, :tenant_id, :txn, :line, :item, :location, :status, :ownership, :qty_class, :lot, :serial,
                        :uom, :qty_uom, :factor, :qty_base, :value_base, :value_txn, :unit_cost, :movement_type,
                        :direction, :reason, :source_ref, :class_ref, :department_ref, :subsidiary_ref, :cost_object,
                        :cost_estimated, :date, now(), now(), 1)
                """,
                id=line_id, txn=transaction_id, line=line["line_number"], item=line["item_id"], location=line["location_id"],
                status=line["inventory_status_id"], ownership=line["ownership"], qty_class=line["qty_class"], lot=line["lot_id"],
                serial=line["serial_id"], uom=line["uom_id"], qty_uom=line["qty_uom"], factor=line["conversion_factor"],
                qty_base=line["qty_base"], value_base=line["value_base"], value_txn=line["value_txn"], unit_cost=line["unit_cost"],
                movement_type=line["movement_type"], direction=line["movement_direction"], reason=line["reason_code_id"],
                source_ref=line["source_line_ref"], class_ref=line["class_ref"], department_ref=line["department_ref"],
                subsidiary_ref=line["subsidiary_ref"], cost_object=line["cost_object_id"],
                cost_estimated=bool(line.get("cost_estimated", False)), date=validated["transaction_date"],
            )
            for detail in line["details"]:
                # Procurement's value-only calls may carry an empty physical
                # placeholder. The financial value is on the ledger line; this
                # zero/identity-free row represents no allocation to persist.
                # Real physical and nonempty details keep their numbered guards.
                if (
                    value_only
                    and detail["qty_base"] == 0
                    and detail["value_base"] == 0
                    and not any(detail.get(key) for key in ("bin_id", "lot_id", "serial_id"))
                ):
                    continue
                await self._exec(
                    """
                    INSERT INTO inventory_ledger.inventory_transaction_detail
                        (id, tenant_id, inventory_transaction_line_id, inventory_transaction_id, transaction_date, bin_id,
                         lot_id, serial_id, inventory_status_id, ownership, qty_base, value_base, created_at, updated_at, version)
                    VALUES (:id, :tenant_id, :line_id, :txn, :date, :bin, :lot, :serial, :status, :ownership, :qty, :value,
                            now(), now(), 1)
                    """,
                    id=uuid.uuid4(), line_id=line_id, txn=transaction_id, date=validated["transaction_date"],
                    bin=detail["bin_id"], lot=detail["lot_id"], serial=detail["serial_id"], status=detail["inventory_status_id"],
                    ownership=detail["ownership"], qty=detail["qty_base"], value=detail["value_base"],
                )
        # D-09/P4-3: append the provenance edge(s) in the same posting transaction, after the
        # header/lines exist: LEDGER_SOURCE (registered source document -> INVENTORY_TRANSACTION)
        # for every posting with a source id, plus LEDGER_REVERSAL (original txn -> reversal) for
        # reversals. Idempotent: replay returns above and ON CONFLICT DO NOTHING protects retries.
        await record_ledger_provenance(
            self.session,
            tenant_id=self.tenant_id,
            source_doc_type=None if legacy_source_passthrough else validated["source_doc_type"],
            source_doc_id=None if legacy_source_passthrough else validated["source_doc_id"],
            transaction_id=transaction_id,
            total_qty_base=total_qty,
            total_value_base=total_value,
            reversal_of_transaction_id=validated["reversal_of_transaction_id"],
        )
        if not value_only:
            await self._apply_balance_deltas(validated["movements"], sequence=sequence, posting_at=posting_at)
        elif self.costing is not None:
            # R-02: value-only documents (T-19/24/25/26/27/28) get their cost-journal effect through the
            # same posting transaction. The adapter method is optional (absent = ledger runs without
            # cost artefacts); costing errors are NOT swallowed — they abort the posting transaction.
            recorder = getattr(self.costing, "record_value_document", None)
            if recorder is not None:
                try:
                    document_result = await recorder(
                        transaction_id=transaction_id,
                        posting_type=validated["posting_type"],
                        transaction_date=validated["transaction_date"],
                        source_doc_type=validated["source_doc_type"],
                        source_doc_id=validated["source_doc_id"],
                        movements=validated["movements"],
                    )
                except Exception as exc:  # noqa: BLE001 - typed costing errors abort the posting
                    raise ledger_error(
                        f"costing valuation failed: {exc}", code="COSTING_ERROR", http_status=409
                    ) from exc
                # F2: value-only postings (T-19/T-24/T-25/T-26/T-27/T-28) persist the GL intents
                # returned per ledger line in the same way as physical postings.
                if isinstance(document_result, Mapping):
                    movement_by_line = {
                        str(movement["_line_id"]): movement for movement in validated["movements"]
                    }
                    for item in document_result.get("items") or []:
                        if not isinstance(item, Mapping):
                            continue
                        item_intents = item.get("gl_intents") or []
                        item_movement = movement_by_line.get(str(item.get("line_id")))
                        if item_intents and item_movement is not None:
                            pending_intents.append(
                                {"movement": item_movement, "intents": item_intents}
                            )
        # F2 / DM-PLAT-11 / INV-29: persist exactly one appended finance_journal_intent row per GL
        # instruction line in this posting transaction. Replays return above, the unique key +
        # ON CONFLICT DO NOTHING protect retries, and any validation/insert failure aborts the
        # posting (header, lines, costing and intents roll back together).
        if pending_intents:
            await persist_journal_intents(
                self.session,
                tenant_id=self.tenant_id,
                transaction_id=transaction_id,
                ledger_sequence=sequence,
                idempotency_key=str(key),
                posting_type=validated["posting_type"],
                transaction_date=validated["transaction_date"],
                currency_code=validated["currency_code"],
                exchange_rate=validated["exchange_rate"],
                source_doc_type=validated["source_doc_type"],
                source_doc_id=validated["source_doc_id"],
                fiscal_period_id=validated["fiscal_period_id"],
                is_backdated=bool(validated["is_backdated"]),
                backdated_original_date=validated["backdated_original_date"],
                period_shifted=bool(validated["period_shifted"]),
                reversal_of_transaction_id=validated["reversal_of_transaction_id"],
                reversal_reason=validated["reversal_reason"],
                entries=pending_intents,
            )
        event_ids: list[str] = []
        payload = {
            "transaction_id": str(transaction_id), "ledger_sequence": sequence, "transaction_type": validated["posting_type"],
            "total_qty_base": format(total_qty, "f"), "total_value_base": format(total_value, "f"),
            "value_only": value_only,
        }
        event_ids.append(await self._emit("inventory.balance.changed", aggregate_id=transaction_id, payload=payload, version=sequence))
        for event_type in EVENT_BY_TYPE.get(validated["posting_type"], ()):
            event_ids.append(await self._emit(event_type, aggregate_id=transaction_id, payload=payload, version=sequence))
        return {
            "transaction_id": str(transaction_id),
            "ledger_sequence": sequence,
            "transaction_type": validated["posting_type"],
            "fiscal_period_id": (
                str(validated["fiscal_period_id"]) if validated["fiscal_period_id"] else None
            ),
            "is_backdated": bool(validated["is_backdated"]),
            "backdated_original_date": (
                validated["backdated_original_date"].isoformat()
                if validated["backdated_original_date"] is not None
                else None
            ),
            "period_shifted": bool(validated["period_shifted"]),
            "status": "POSTED",
            "posting_at": posting_at.isoformat(),
            "source_doc_type": validated["source_doc_type"],
            "source_doc_id": str(validated["source_doc_id"]) if validated["source_doc_id"] else None,
            "total_qty_base": _jsonable(total_qty),
            "total_value_base": _jsonable(total_value),
            "value_only": value_only,
            "event_ids": event_ids,
            "warnings": [] if policy is not NegativePolicy.WARN else ["NEGATIVE_INVENTORY_WARN_POLICY"],
        }

    async def _apply_balance_deltas(self, movements: Sequence[Mapping[str, Any]], *, sequence: int, posting_at: datetime) -> None:
        bin_deltas: dict[tuple, Decimal] = {}
        lot_deltas: dict[tuple, tuple[Decimal, Decimal]] = {}
        # W1: ``inventory_balance.value_base`` is owned by this writer: the detail-truth value of
        # the physical units at each balance key (Σ detail.value_base, analogously to
        # qty_on_hand = Σ detail.qty_base). Costing facts remain canonical (D-07); this is a
        # derived position projection checked by C-10.
        value_deltas: dict[tuple, Decimal] = {}
        for movement in movements:
            for detail in movement["details"]:
                value_key = (
                    movement["item_id"], movement["location_id"],
                    detail.get("inventory_status_id") or movement["inventory_status_id"],
                    detail.get("ownership") or movement["ownership"], movement["qty_class"],
                    detail.get("lot_id") if detail.get("lot_id") is not None else movement.get("lot_id"),
                    detail.get("serial_id") if detail.get("serial_id") is not None else movement.get("serial_id"),
                )
                value_deltas[value_key] = value_deltas.get(value_key, QTY_ZERO) + quantize(
                    detail.get("value_base", QTY_ZERO)
                )
                if detail["bin_id"] is not None and movement["qty_class"] == "ON_HAND":
                    key = (
                        movement["item_id"], movement["location_id"], detail["bin_id"], detail["inventory_status_id"],
                        detail["ownership"], detail["lot_id"], detail["serial_id"],
                    )
                    bin_deltas[key] = bin_deltas.get(key, QTY_ZERO) + detail["qty_base"]
                if detail["lot_id"] is not None:
                    lot_key = (
                        movement["item_id"], movement["location_id"], detail["lot_id"], detail["inventory_status_id"],
                        detail["ownership"],
                    )
                    on_hand, committed = lot_deltas.get(lot_key, (QTY_ZERO, QTY_ZERO))
                    lot_deltas[lot_key] = (on_hand + detail["qty_base"], committed)
        for key, delta in self._balance_delta(movements).items():
            item_id, location_id, status_id, ownership, qty_class, lot_id, serial_id = key
            value_delta = value_deltas.get(key, QTY_ZERO)
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_balance
                    (id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, lot_id, serial_id,
                     qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base, last_ledger_sequence,
                     last_posting_at, created_at, updated_at, version)
                VALUES (:id, :tenant_id, :item, :location, :status, :ownership, :qty_class, :lot, :serial, :qty, 0, 0, 0,
                        :value, :sequence, :posting_at, now(), now(), 1)
                ON CONFLICT ON CONSTRAINT uq_inventory_balance_key
                DO UPDATE SET qty_on_hand = inventory_ledger.inventory_balance.qty_on_hand + EXCLUDED.qty_on_hand,
                              value_base = inventory_ledger.inventory_balance.value_base + EXCLUDED.value_base,
                              last_ledger_sequence = EXCLUDED.last_ledger_sequence,
                              last_posting_at = EXCLUDED.last_posting_at,
                              updated_at = now(), version = inventory_ledger.inventory_balance.version + 1
                """,
                id=uuid.uuid4(), item=item_id, location=location_id, status=status_id, ownership=ownership,
                qty_class=qty_class, lot=lot_id, serial=serial_id, qty=delta, sequence=sequence, posting_at=posting_at,
                value=value_delta,
            )
        for key, delta in bin_deltas.items():
            item_id, location_id, bin_id, status_id, ownership, lot_id, serial_id = key
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_balance_bin
                    (id, tenant_id, item_id, location_id, bin_id, inventory_status_id, ownership, lot_id, serial_id,
                     qty_on_hand, last_ledger_sequence, created_at, updated_at, version)
                VALUES (:id, :tenant_id, :item, :location, :bin, :status, :ownership, :lot, :serial, :qty, :sequence, now(), now(), 1)
                ON CONFLICT ON CONSTRAINT uq_inventory_balance_bin_key
                DO UPDATE SET qty_on_hand = inventory_ledger.inventory_balance_bin.qty_on_hand + EXCLUDED.qty_on_hand,
                              last_ledger_sequence = EXCLUDED.last_ledger_sequence, updated_at = now(),
                              version = inventory_ledger.inventory_balance_bin.version + 1
                """,
                id=uuid.uuid4(), item=item_id, location=location_id, bin=bin_id, status=status_id, ownership=ownership,
                lot=lot_id, serial=serial_id, qty=delta, sequence=sequence,
            )
        for lot_key, (on_hand_delta, _committed_delta) in lot_deltas.items():
            item_id, location_id, lot_id, status_id, ownership = lot_key
            await self._exec(
                """
                INSERT INTO inventory_ledger.inventory_balance_lot
                    (id, tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership, qty_on_hand,
                     created_at, updated_at, version)
                VALUES (:id, :tenant_id, :item, :location, :lot, :status, :ownership, :qty, now(), now(), 1)
                ON CONFLICT ON CONSTRAINT uq_inventory_balance_lot_key
                DO UPDATE SET qty_on_hand = inventory_ledger.inventory_balance_lot.qty_on_hand + EXCLUDED.qty_on_hand,
                              updated_at = now(), version = inventory_ledger.inventory_balance_lot.version + 1
                """,
                id=uuid.uuid4(), item=item_id, location=location_id, lot=lot_id, status=status_id, ownership=ownership,
                qty=on_hand_delta,
            )

    async def _result(self, header: Mapping[str, Any]) -> dict[str, Any]:
        events = await self._all(
            "SELECT event_type FROM platform.outbox_event WHERE tenant_id = :tenant_id AND aggregate_id = :id",
            id=header["id"],
        )
        return {
            "transaction_id": str(header["id"]),
            "ledger_sequence": int(header["ledger_sequence"]),
            "transaction_type": str(header["transaction_type"]),
            "fiscal_period_id": str(header["fiscal_period_id"]) if header.get("fiscal_period_id") else None,
            "is_backdated": bool(header.get("is_backdated", False)),
            "backdated_original_date": _jsonable(header.get("backdated_original_date")),
            "period_shifted": bool(header.get("period_shifted", False)),
            "status": "POSTED",
            "posting_at": _jsonable(header["posting_at"]),
            "source_doc_type": header.get("source_doc_type"),
            "source_doc_id": str(header["source_doc_id"]) if header.get("source_doc_id") else None,
            "total_qty_base": _jsonable(header["total_qty_base"]),
            "total_value_base": _jsonable(header["total_value_base"]),
            "value_only": str(header["transaction_type"]) in VALUE_ONLY_POSTING_TYPES,
            "event_ids": [],
            "warnings": [],
            "replayed": True,
            "event_types": [row["event_type"] for row in events],
        }

    # -- reversal -----------------------------------------------------------------------------
    async def reverse(self, transaction_id: uuid.UUID | str, *, reason: str, idempotency_key: str) -> dict[str, Any]:
        txn_uuid = _as_uuid(transaction_id, field="transaction_id")
        header = await self._one("SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND id = :id", id=txn_uuid)
        if header is None:
            raise TransactionNotFound("transaction not found")
        existing = await self._one("SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND reversal_of_transaction_id = :id", id=txn_uuid)
        if existing is not None:
            return await self._result(existing)
        lines = await self._all("SELECT * FROM inventory_ledger.inventory_transaction_line WHERE tenant_id = :tenant_id AND inventory_transaction_id = :id ORDER BY line_number", id=txn_uuid)
        detail_rows = await self._all(
            "SELECT * FROM inventory_ledger.inventory_transaction_detail WHERE tenant_id = :tenant_id AND inventory_transaction_id = :id",
            id=txn_uuid,
        )
        details_by_line: dict[Any, list[dict[str, Any]]] = {}
        for detail in detail_rows:
            details_by_line.setdefault(detail["inventory_transaction_line_id"], []).append(detail)
        movements = []
        for line in lines:
            line_details = details_by_line.get(line["id"], [])
            movement = {
                "item_id": line["item_id"], "location_id": line["location_id"], "inventory_status_id": line["inventory_status_id"],
                "ownership": line["ownership"], "qty_class": line["qty_class"], "lot_id": line["lot_id"], "serial_id": line["serial_id"],
                "uom_id": line["uom_id"], "qty": -Decimal(str(line["qty_base"])), "qty_uom": -Decimal(str(line["qty_uom"])),
                "conversion_factor": Decimal(str(line["conversion_factor"])), "value_base": -Decimal(str(line["value_base"])),
                "value_txn": -Decimal(str(line["value_txn"])), "unit_cost": line["unit_cost"],
                "movement_type": "REVERSAL", "movement_direction": "IN" if Decimal(str(line["qty_base"])) < 0 else "OUT",
                "reason_code_id": line["reason_code_id"], "source_line_ref": line["source_line_ref"],
                "cost_object_id": line["cost_object_id"],
                "reversal_of_line_id": line["id"],
                "reversal_of_movement_type": line["movement_type"],
                "class_ref": line.get("class_ref"),
                "department_ref": line.get("department_ref"),
                "subsidiary_ref": line.get("subsidiary_ref"),
            }
            if line_details:
                movement["details"] = [
                    {
                        "bin_id": detail["bin_id"], "lot_id": detail["lot_id"], "serial_id": detail["serial_id"],
                        "inventory_status_id": detail["inventory_status_id"], "ownership": detail["ownership"],
                        "qty": -Decimal(str(detail["qty_base"])), "value_base": -Decimal(str(detail["value_base"])),
                    }
                    for detail in line_details
                ]
            movements.append(movement)
        original_date = header["transaction_date"]
        original_date = original_date if isinstance(original_date, date) else _as_date(original_date)
        command = {
            "posting_type": REVERSAL_TYPE.get(str(header["transaction_type"]), str(header["transaction_type"])),
            # R-06: post() resolves the reversal date/period from the original period (original date
            # when its period is OPEN, else the earliest OPEN period with period_shifted=True).
            "transaction_date": original_date.isoformat(),
            "source_doc_type": header.get("source_doc_type"),
            "source_doc_id": header.get("source_doc_id"),
            "reversal_of_transaction_id": txn_uuid,
            "reversal_reason": reason,
            "idempotency_key": idempotency_key,
            "movements": movements,
        }
        result = await self.post(command)
        return result | {"reversal_of_transaction_id": str(txn_uuid)}

    # -- reads --------------------------------------------------------------------------------
    async def get_transaction(self, transaction_id: uuid.UUID | str) -> dict[str, Any]:
        txn_uuid = _as_uuid(transaction_id, field="transaction_id")
        header = await self._one("SELECT * FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant_id AND id = :id", id=txn_uuid)
        if header is None:
            raise TransactionNotFound("transaction not found")
        return _jsonable(header)

    async def list_transactions(self, *, item_id: str | None = None, location_id: str | None = None, transaction_type: str | None = None,
                                source_doc_type: str | None = None, source_doc_id: str | None = None,
                                date_from: str | None = None, date_to: str | None = None, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        clauses = ["t.tenant_id = :tenant_id"]
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 500))}
        if item_id:
            clauses.append("EXISTS (SELECT 1 FROM inventory_ledger.inventory_transaction_line l WHERE l.tenant_id = t.tenant_id AND l.inventory_transaction_id = t.id AND l.item_id = :item)")
            params["item"] = _as_uuid(item_id, field="item_id")
        if location_id:
            clauses.append("EXISTS (SELECT 1 FROM inventory_ledger.inventory_transaction_line l WHERE l.tenant_id = t.tenant_id AND l.inventory_transaction_id = t.id AND l.location_id = :location)")
            params["location"] = _as_uuid(location_id, field="location_id")
        if transaction_type:
            clauses.append("t.transaction_type = :type")
            params["type"] = str(transaction_type).upper()
        if source_doc_type:
            clauses.append("t.source_doc_type = :source_type")
            params["source_type"] = source_doc_type
        if source_doc_id:
            clauses.append("t.source_doc_id = :source_id")
            params["source_id"] = _as_uuid(source_doc_id, field="source_doc_id")
        if date_from:
            clauses.append("t.transaction_date >= :date_from")
            params["date_from"] = _as_date(date_from)
        if date_to:
            clauses.append("t.transaction_date <= :date_to")
            params["date_to"] = _as_date(date_to)
        if cursor:
            try:
                params["cursor"] = int(cursor)
            except (TypeError, ValueError) as exc:
                raise ValidationFailed("cursor must be an integer", details={"field": "cursor"}) from exc
            clauses.append("t.ledger_sequence > :cursor")
        rows = await self._all(
            "SELECT t.* FROM inventory_ledger.inventory_transaction t WHERE " + " AND ".join(clauses) +
            " ORDER BY t.ledger_sequence LIMIT :limit", **params,
        )
        items = [_jsonable(row) for row in rows]
        next_cursor = str(items[-1]["ledger_sequence"]) if len(items) == params["limit"] else None
        return {"items": items, "next_cursor": next_cursor}

    async def transaction_lines(self, transaction_id: uuid.UUID | str, *, item_id: str | None = None) -> list[dict[str, Any]]:
        txn_uuid = _as_uuid(transaction_id, field="transaction_id")
        rows = await self._all(
            "SELECT * FROM inventory_ledger.inventory_transaction_line WHERE tenant_id = :tenant_id AND inventory_transaction_id = :id "
            + ("AND item_id = :item " if item_id else "") + "ORDER BY line_number",
            id=txn_uuid, **({"item": _as_uuid(item_id, field="item_id")} if item_id else {}),
        )
        return [_jsonable(row) for row in rows]

    async def transaction_details(self, transaction_id: uuid.UUID | str, *, line_id: str | None = None) -> list[dict[str, Any]]:
        txn_uuid = _as_uuid(transaction_id, field="transaction_id")
        rows = await self._all(
            "SELECT * FROM inventory_ledger.inventory_transaction_detail WHERE tenant_id = :tenant_id AND inventory_transaction_id = :id "
            + ("AND inventory_transaction_line_id = :line " if line_id else "") + "ORDER BY created_at",
            id=txn_uuid, **({"line": _as_uuid(line_id, field="line_id")} if line_id else {}),
        )
        return [_jsonable(row) for row in rows]

    async def balances(self, *, item_id: str | None = None, location_id: str | None = None, inventory_status_id: str | None = None,
                       ownership: str | None = None, qty_class: str | None = None, lot_id: str | None = None,
                       serial_id: str | None = None, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        clauses = ["b.tenant_id = :tenant_id"]
        cap = clamp_limit(limit)
        try:
            offset = decode_offset_cursor(cursor)
        except PaginationError as exc:
            raise ValidationFailed(str(exc)) from exc
        params: dict[str, Any] = {"limit": cap + 1, "offset": offset}
        for column, value in (("item_id", item_id), ("location_id", location_id), ("inventory_status_id", inventory_status_id),
                              ("lot_id", lot_id), ("serial_id", serial_id)):
            if value:
                clauses.append(f"b.{column} = :{column}")
                params[column] = _as_uuid(value, field=column)
        if ownership:
            clauses.append("b.ownership = :ownership")
            params["ownership"] = ownership.upper()
        if qty_class:
            clauses.append("b.qty_class = :qty_class")
            params["qty_class"] = qty_class.upper()
        rows = await self._all(
            "SELECT b.*, i.base_uom_id, ten.base_currency_code AS value_currency "
            "FROM inventory_ledger.inventory_balance b "
            "LEFT JOIN item_master.item i ON i.tenant_id = b.tenant_id AND i.id = b.item_id "
            "LEFT JOIN platform.tenant ten ON ten.id = b.tenant_id "
            "WHERE " + " AND ".join(clauses) +
            " ORDER BY b.item_id, b.location_id, b.inventory_status_id, b.id LIMIT :limit OFFSET :offset", **params,
        )
        has_more = len(rows) > cap
        items = [_jsonable(row) for row in rows[:cap]]
        return {"items": items, "next_cursor": encode_offset_cursor(offset + cap) if has_more else None}

    async def availability_summary(
        self,
        *,
        item_id: str,
        location_id: str,
        inventory_status_id: str | None = None,
        ownership: str | None = None,
        include_non_available: bool = False,
    ) -> dict[str, Any]:
        clauses = ["b.tenant_id = :tenant_id", "b.item_id = :item", "b.location_id = :location", "b.qty_class = 'ON_HAND'"]
        params: dict[str, Any] = {"item": _as_uuid(item_id, field="item_id"), "location": _as_uuid(location_id, field="location_id")}
        if inventory_status_id:
            clauses.append("b.inventory_status_id = :status")
            params["status"] = _as_uuid(inventory_status_id, field="inventory_status_id")
        if ownership:
            clauses.append("b.ownership = :ownership")
            params["ownership"] = str(ownership).upper()
        # BUG-023 / FS-04 §5.12: availability honours the inventory-status flags
        # (``is_available_for_allocation``; non-available statuses count only when the location's
        # ``allow_commit_from_non_available`` is on AND the status is committable) unless the caller
        # explicitly requests ``include_non_available=true``.
        location_row = await self._one(
            "SELECT allow_commit_from_non_available FROM traceability.location "
            "WHERE tenant_id = :tenant_id AND id = :location",
            location=_as_uuid(location_id, field="location_id"),
        )
        allow_non_available = bool(location_row and location_row.get("allow_commit_from_non_available"))
        rows = await self._all(
            "SELECT b.qty_on_hand, b.qty_committed, b.qty_on_order, b.qty_backordered, "
            "       s.is_available_for_allocation, s.is_committable "
            "FROM inventory_ledger.inventory_balance b "
            "LEFT JOIN traceability.inventory_status s "
            "  ON s.tenant_id = b.tenant_id AND s.id = b.inventory_status_id "
            "WHERE " + " AND ".join(clauses),
            **params,
        )
        on_hand = sum((Decimal(str(row["qty_on_hand"])) for row in rows), QTY_ZERO)
        committed = sum((Decimal(str(row["qty_committed"])) for row in rows), QTY_ZERO)
        on_order = sum((Decimal(str(row["qty_on_order"])) for row in rows), QTY_ZERO)
        backordered = sum((Decimal(str(row["qty_backordered"])) for row in rows), QTY_ZERO)
        # Availability is computed over the *eligible* balance rows as a whole: serial/lot-grain
        # rows carry the physical on-hand while commitment totals live on the aggregate row, so
        # per-row netting would double-count serial stock (BUG-023 regression guard).
        eligible_on_hand = QTY_ZERO
        eligible_committed = QTY_ZERO
        for row in rows:
            allocatable = row.get("is_available_for_allocation")
            committable = row.get("is_committable")
            if include_non_available or allocatable is None:
                eligible = True
            else:
                eligible = bool(allocatable) or (allow_non_available and bool(committable))
            if not eligible:
                continue
            eligible_on_hand += Decimal(str(row["qty_on_hand"]))
            eligible_committed += Decimal(str(row["qty_committed"]))
        available_total = availability(eligible_on_hand, eligible_committed)
        in_transit = await self._scalar(
            "SELECT coalesce(sum(qty_in_transit), 0) FROM inventory_ledger.inventory_in_transit WHERE tenant_id = :tenant_id AND item_id = :item AND to_location_id = :location",
            item=_as_uuid(item_id, field="item_id"), location=_as_uuid(location_id, field="location_id"),
        )
        context = await self._one(
            "SELECT i.base_uom_id, ten.base_currency_code AS value_currency "
            "FROM item_master.item i LEFT JOIN platform.tenant ten ON ten.id = i.tenant_id "
            "WHERE i.tenant_id = :tenant_id AND i.id = :item",
            item=_as_uuid(item_id, field="item_id"),
        ) or {}
        return {
            "item_id": str(item_id), "location_id": str(location_id),
            "base_uom_id": context.get("base_uom_id"), "value_currency": context.get("value_currency"),
            "on_hand": _jsonable(on_hand), "committed": _jsonable(committed),
            "available": _jsonable(available_total), "on_order": _jsonable(on_order),
            "backordered": _jsonable(backordered), "in_transit": _jsonable(Decimal(str(in_transit or 0))),
        }

    async def balance_by_bin(self, *, item_id: str | None = None, location_id: str | None = None, bin_id: str | None = None,
                             limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        clauses = ["b.tenant_id = :tenant_id"]
        cap = clamp_limit(limit)
        try:
            offset = decode_offset_cursor(cursor)
        except PaginationError as exc:
            raise ValidationFailed(str(exc)) from exc
        params: dict[str, Any] = {"limit": cap + 1, "offset": offset}
        for column, value in (("item_id", item_id), ("location_id", location_id), ("bin_id", bin_id)):
            if value:
                clauses.append(f"b.{column} = :{column}")
                params[column] = _as_uuid(value, field=column)
        rows = await self._all(
            "SELECT b.*, i.base_uom_id, ten.base_currency_code AS value_currency "
            "FROM inventory_ledger.inventory_balance_bin b "
            "LEFT JOIN item_master.item i ON i.tenant_id = b.tenant_id AND i.id = b.item_id "
            "LEFT JOIN platform.tenant ten ON ten.id = b.tenant_id "
            "WHERE " + " AND ".join(clauses) + " ORDER BY b.item_id, b.bin_id, b.id LIMIT :limit OFFSET :offset", **params,
        )
        return {"items": [_jsonable(row) for row in rows[:cap]], "next_cursor": encode_offset_cursor(offset + cap) if len(rows) > cap else None}

    async def balance_by_lot(self, *, item_id: str | None = None, location_id: str | None = None, lot_id: str | None = None,
                             limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        clauses = ["b.tenant_id = :tenant_id"]
        cap = clamp_limit(limit)
        try:
            offset = decode_offset_cursor(cursor)
        except PaginationError as exc:
            raise ValidationFailed(str(exc)) from exc
        params: dict[str, Any] = {"limit": cap + 1, "offset": offset}
        for column, value in (("item_id", item_id), ("location_id", location_id), ("lot_id", lot_id)):
            if value:
                clauses.append(f"b.{column} = :{column}")
                params[column] = _as_uuid(value, field=column)
        rows = await self._all(
            "SELECT b.*, i.base_uom_id, ten.base_currency_code AS value_currency, lot.expiry_date AS expiry_date "
            "FROM inventory_ledger.inventory_balance_lot b "
            "LEFT JOIN item_master.item i ON i.tenant_id = b.tenant_id AND i.id = b.item_id "
            "LEFT JOIN platform.tenant ten ON ten.id = b.tenant_id "
            "LEFT JOIN traceability.lot lot ON lot.tenant_id = b.tenant_id AND lot.id = b.lot_id "
            "WHERE " + " AND ".join(clauses) + " ORDER BY b.item_id, b.lot_id, b.id LIMIT :limit OFFSET :offset", **params,
        )
        return {"items": [_jsonable(row) for row in rows[:cap]], "next_cursor": encode_offset_cursor(offset + cap) if len(rows) > cap else None}

    async def in_transit(self, *, item_id: str | None = None, to_location_id: str | None = None, status: str | None = None,
                         limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        clauses = ["it.tenant_id = :tenant_id"]
        cap = clamp_limit(limit)
        try:
            offset = decode_offset_cursor(cursor)
        except PaginationError as exc:
            raise ValidationFailed(str(exc)) from exc
        params: dict[str, Any] = {"limit": cap + 1, "offset": offset}
        if item_id:
            clauses.append("it.item_id = :item")
            params["item"] = _as_uuid(item_id, field="item_id")
        if to_location_id:
            clauses.append("it.to_location_id = :location")
            params["location"] = _as_uuid(to_location_id, field="to_location_id")
        if status:
            clauses.append("it.status = :status")
            params["status"] = status.upper()
        rows = await self._all(
            "SELECT it.*, i.base_uom_id, ten.base_currency_code AS value_currency "
            "FROM inventory_ledger.inventory_in_transit it "
            "LEFT JOIN item_master.item i ON i.tenant_id = it.tenant_id AND i.id = it.item_id "
            "LEFT JOIN platform.tenant ten ON ten.id = it.tenant_id "
            "WHERE " + " AND ".join(clauses) + " ORDER BY it.created_at, it.id LIMIT :limit OFFSET :offset", **params,
        )
        return {"items": [_jsonable(row) for row in rows[:cap]], "next_cursor": encode_offset_cursor(offset + cap) if len(rows) > cap else None}

    __all__ = ["LedgerService", "NegativePolicy", "POSTING_TYPES", "availability", "quantize", "validate_command", "utc_now"]
