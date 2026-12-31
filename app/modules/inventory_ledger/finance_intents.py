"""F2 / DM-PLAT-11 / INV-29 — finance journal-intent rule mapping and persistence.

Every ledger posting that emits GL instructions persists **exactly one**
``platform.finance_journal_intent`` row per instruction line, inside the posting transaction
(``LedgerService.post``), keyed ``(tenant_id, inventory_transaction_id, posting_rule_id,
intent_line_no)``.  The row set is the engine's ``ValueResult.gl_intents`` for the posting:
the costing adapter resolves the canonical posting rule and account refs per ledger line and the
engine honours them (``ValueMovement.posting_rule_id`` / account refs), so the persisted rows are
the engine instructions verbatim and ``len(instructions) == len(rows)``.

Rule / account mapping (F2 + F7, FS-04 §5.18, FS-05 §5.14, ``app/seed/data/transaction_types.json``)
--------------------------------------------------------------------------------------------------
The posting rule is resolved from the **posting type** (T-code) and the line's movement type, not
from the engine's method-specific default:

=====================================  ===========================================================
Posting type                           Rule and account refs (asset / offset / variance)
=====================================  ===========================================================
T-01 receipt                           ``RCPT``   ASSET / ACCRUED_PURCHASES (+ ``BILLVAR`` / VARIANCE)
T-02 receipt reversal                  ``RCPT_REV`` ASSET / ACCRUED_PURCHASES (+ ``BILLVAR`` reversal)
T-03 vendor return                     ``VRET``   ASSET / ACCRUED_PURCHASES
T-07/T-08 adjustment/worksheet         ``ADJ``    ASSET / INVENTORY_ADJUSTMENT
T-09 one-step transfer (same entity)   ``XFRMEMO`` ASSET / ASSET (memo; net zero)
T-10 / T-11 TO fulfil / receipt        ``XFROUT`` / ``XFRIN`` ASSET / IN_TRANSIT — **ON_HAND
                                       leg only**; the paired IN_TRANSIT leg is still valued by
                                       costing but emits no finance instruction (the transfer
                                       reclassification is recorded once: T-10 nets Dr IN_TRANSIT /
                                       Cr ASSET; T-11 nets Dr ASSET / Cr IN_TRANSIT)
T-12 / T-14 fulfilment / kit           ``COGS``   ASSET / COGS
T-13 customer return                   ``RET``    ASSET / COGS
T-15 / T-16 assembly build / unbuild   ``BLD`` / ``UNBLD`` ASSET / ASSET
T-17 WIP issue                         ``WIPISS`` ASSET / WIP_ASSET
T-18 WIP completion (backflush lines)  ``WIPCMP`` (``WIP_ISSUE`` component lines stay ``WIPISS``
                                       per the F7 design note) ASSET / WIP_ASSET
T-19 work-order close (value-only)     ``WIPCLS`` WIP_ASSET / PRODUCTION_VARIANCE
T-20 count variance                    ``CNTVAR`` ASSET / COUNT_VARIANCE
T-21 consigned receipt                 ``CONSRCPT`` CONSIGNED_INVENTORY / CONSIGNED_OFFSET
T-22 consigned ownership transfer      ``CONSOWN``
                                       owned leg ASSET / ACCOUNTS_PAYABLE;
                                       consigned leg CONSIGNED_INVENTORY / CONSIGNED_OFFSET
T-23 consigned adjustment              ``CONSADJ`` CONSIGNED_INVENTORY / CONSIGNED_ADJUSTMENT
T-24 standard-cost revaluation         ``STDREVAL`` ASSET / INVENTORY_REVALUATION
T-25 COGS adjustment                   ``COGSADJ`` ASSET / COGS_ADJUSTMENT
T-26 actual landed cost                ``LANDED`` ASSET / ACCRUED_LANDED_COST
T-27 estimated landed cost             ``LANDEDEST`` ASSET / ACCRUED_LANDED_COST
T-28 drop-ship                         ``DROPSHIP`` COGS / ACCRUED_PURCHASES
=====================================  ===========================================================

* T-04/T-05/T-06 value-only ledger postings have no costing effect and emit no engine intents
  (procurement persists the BILL/BILLVAR/VCRED intents for vendor bills/variances).
* T-29 bin transfer / T-30 status change are pure quantity/position moves with no GL instruction
  (FS-04 §2.3).  The costing engine still values their transfer legs; the adapter suppresses those
  spurious transfer instructions at the boundary so the posting persists zero intent rows.
* ``ASSET`` is the opaque inventory-asset placeholder used by the engine; WIP postings use the
  explicit ``WIP_ASSET`` / ``PRODUCTION_VARIANCE`` placeholders (F7).  Account refs are opaque
  finance-boundary strings (DATA-MODEL §1022, FS-04 §5.18); item-accounting / reason-code /
  assembly ``wip_account_ref`` resolution is a deferred operator/finance decision (DECISIONS.md
  open question 1), not implemented here.

Persistence
-----------
``persist_journal_intents`` is called once from ``LedgerService.post`` after the transaction header
and lines exist, in the same session/transaction (no commit):

* ``intent_line_no`` is a posting-wide monotonic sequence ``1..N`` in movement-then-instruction
  order (never reset per line or per rule), so it is unique per
  ``(inventory_transaction_id, posting_rule_id)`` and deterministic for a given posting.
* A replayed posting returns the existing transaction before this hook (idempotency key guard) and
  the unique constraint + ``ON CONFLICT DO NOTHING`` is the second line of defence; a retried write
  of the same instruction never duplicates or errors.
* A reversal is its own posting transaction (new transaction id, ledger sequence and idempotency
  key) and therefore persists its own instruction set; the original rows are append-only and stay
  readable.
* The instruction set is validated before any insert: each line exactly one positive side and a
  non-empty account ref (also DB CHECKs), and the whole set must balance
  ``Σ debit_amount_base == Σ credit_amount_base`` in base currency (FS-04 §5.18 / FS-05 §5.14 /
  RULE-PLAT-10).  An unbalanced set raises ``422 UNBALANCED_JOURNAL_INTENT`` and the posting
  transaction rolls back with it.
* NOT NULL fields: ``source_doc_type`` falls back to ``INVENTORY_TRANSACTION`` when the posting
  carries no source document type; ``currency_code`` / ``exchange_rate`` come from the posting
  header; ``ledger_sequence`` / ``idempotency_key`` / ``inventory_transaction_id`` from the posting;
  ``amount_txn`` is the instruction base amount converted at the posting ``exchange_rate``
  (``base / rate``; ``rate == 0`` falls back to the base amount).
* ``qty`` / ``uom_id``: the engine instruction quantity when non-zero, else the ledger line
  quantity in the line's transaction UoM when ``uom_id`` is present (``qty_uom``), otherwise the
  line base quantity.  Value-only lines carry ``qty = 0``.  ``segments`` carries the line's
  class/department/subsidiary refs (FS-00 §4.1 ``segments JSONB (class/department/subsidiary
  refs)``) plus engine intent dimensions / cost category when present.  ``intent_payload`` holds
  the transaction/line/cost/reversal context (no secrets).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory_ledger.errors import ledger_error

ZERO = Decimal("0")
_Q = Decimal("0.000000000001")

#: Fallback source document type for direct/generic postings that carry no source document.
UNSPECIFIED_SOURCE_DOC_TYPE = "INVENTORY_TRANSACTION"

#: Placeholder account refs (opaque finance-boundary strings; configurable by finance).
ASSET_REF = "ASSET"
WIP_ASSET_REF = "WIP_ASSET"
PRODUCTION_VARIANCE_REF = "PRODUCTION_VARIANCE"

#: F7 WIP posting-rule ids (seed ``transaction_types.json`` T-17/T-18/T-19).
WIP_RULES: frozenset[str] = frozenset({"WIPISS", "WIPCMP", "WIPCLS"})


@dataclass(frozen=True)
class GLProfile:
    """Canonical posting rule + opaque account refs for one ledger line's GL instructions."""

    posting_rule_id: str | None
    asset_account_ref: str = ASSET_REF
    offset_account_ref: str = "INVENTORY_OFFSET"
    variance_account_ref: str = "VARIANCE"
    #: True for lines whose spec-defined GL instruction is "none": T-29/T-30 (pure bin/status
    #: moves) and the paired IN_TRANSIT leg of T-10/T-11 (the ON_HAND leg carries the single
    #: XFROUT/XFRIN reclassification). The adapter still values the movement but does not
    #: emit/persist finance instructions for it.
    suppress: bool = False


#: Posting-type rule profiles for all T-codes that emit GL instructions (FS-04 §5.18).
_RULE_PROFILES: dict[str, GLProfile] = {
    "T-01": GLProfile("RCPT", ASSET_REF, "ACCRUED_PURCHASES"),
    "T-02": GLProfile("RCPT_REV", ASSET_REF, "ACCRUED_PURCHASES"),
    "T-03": GLProfile("VRET", ASSET_REF, "ACCRUED_PURCHASES"),
    "T-07": GLProfile("ADJ", ASSET_REF, "INVENTORY_ADJUSTMENT"),
    "T-08": GLProfile("ADJ", ASSET_REF, "INVENTORY_ADJUSTMENT"),
    "T-09": GLProfile("XFRMEMO", ASSET_REF, ASSET_REF),
    "T-10": GLProfile("XFROUT", ASSET_REF, "IN_TRANSIT"),
    "T-11": GLProfile("XFRIN", ASSET_REF, "IN_TRANSIT"),
    "T-12": GLProfile("COGS", ASSET_REF, "COGS"),
    "T-13": GLProfile("RET", ASSET_REF, "COGS"),
    "T-14": GLProfile("COGS", ASSET_REF, "COGS"),
    "T-15": GLProfile("BLD", ASSET_REF, ASSET_REF),
    "T-16": GLProfile("UNBLD", ASSET_REF, ASSET_REF),
    "T-20": GLProfile("CNTVAR", ASSET_REF, "COUNT_VARIANCE"),
    "T-21": GLProfile("CONSRCPT", "CONSIGNED_INVENTORY", "CONSIGNED_OFFSET"),
    "T-23": GLProfile("CONSADJ", "CONSIGNED_INVENTORY", "CONSIGNED_ADJUSTMENT"),
    "T-24": GLProfile("STDREVAL", ASSET_REF, "INVENTORY_REVALUATION"),
    "T-25": GLProfile("COGSADJ", ASSET_REF, "COGS_ADJUSTMENT"),
    "T-26": GLProfile("LANDED", ASSET_REF, "ACCRUED_LANDED_COST"),
    "T-27": GLProfile("LANDEDEST", ASSET_REF, "ACCRUED_LANDED_COST"),
    "T-28": GLProfile("DROPSHIP", "COGS", "ACCRUED_PURCHASES", "COGS"),
}

#: Posting types that carry no GL instruction (FS-04 §2.3): pure bin/status moves.
_SUPPRESSED_POSTING_TYPES: frozenset[str] = frozenset({"T-29", "T-30"})


def resolve_gl_profile(
    *,
    posting_type: str | None,
    movement_type: str | None,
    ownership: str | None = None,
    qty: Any = None,
    qty_class: str | None = None,
    reversal_of_movement_type: str | None = None,
) -> GLProfile | None:
    """Return the canonical GL profile for one ledger line, or ``None`` for no override.

    ``None`` means the adapter passes no rule/account override (direct engine defaults apply);
    this is only used for callers that invoke the costing adapter without a posting type.
    """
    pt = str(posting_type or "").strip().upper() or None
    raw = str(movement_type or "").strip().upper()
    original = str(reversal_of_movement_type or "").strip().upper()
    effective_raw = original if raw == "REVERSAL" and original else raw

    # F7: WIP rule mapping wins over the generic posting type so WIP movements are never
    # mislabeled RCPT/COGS.  On T-18 backflush, the component lines carry line-level
    # movement_type=WIP_ISSUE (header T-18/WIP_COMPLETION) and map to WIPISS while the assembly
    # output line maps to WIPCMP.  Reversal lines recover the original line's movement type.
    if pt in {"T-17", "T-18", "T-19"} or effective_raw in {"WIP_ISSUE", "WIP_COMPLETION", "WIP_CLOSE"}:
        if effective_raw == "WIP_ISSUE" or (pt == "T-17" and effective_raw != "WIP_COMPLETION"):
            return GLProfile("WIPISS", ASSET_REF, WIP_ASSET_REF, PRODUCTION_VARIANCE_REF)
        if effective_raw == "WIP_COMPLETION" or (pt == "T-18" and effective_raw != "WIP_ISSUE"):
            return GLProfile("WIPCMP", ASSET_REF, WIP_ASSET_REF, PRODUCTION_VARIANCE_REF)
        return GLProfile("WIPCLS", WIP_ASSET_REF, PRODUCTION_VARIANCE_REF, PRODUCTION_VARIANCE_REF)

    if pt in _SUPPRESSED_POSTING_TYPES:
        return GLProfile(None, suppress=True)

    # T-10 / T-11 (FS-04 §5.18): only the ON_HAND leg carries the finance instruction; the paired
    # IN_TRANSIT leg is still valued by costing but its offsetting transfer instructions are
    # suppressed so the reclassification is recorded once (T-10 net Dr IN_TRANSIT / Cr ASSET;
    # T-11 net Dr ASSET / Cr IN_TRANSIT). Reversal lines keep their original qty_class.
    if pt in {"T-10", "T-11"} and str(qty_class or "").strip().upper() == "IN_TRANSIT":
        return GLProfile(None, suppress=True)

    if pt == "T-22":
        # T-22: two legs.  The owned leg debits inventory asset / credits AP; the consigned leg
        # debits the consigned offset / credits consigned inventory (FS-04 §5.18 CONSOWN).
        if str(ownership or "OWNED").upper() == "CONSIGNED":
            return GLProfile("CONSOWN", "CONSIGNED_INVENTORY", "CONSIGNED_OFFSET")
        return GLProfile("CONSOWN", ASSET_REF, "ACCOUNTS_PAYABLE")

    profile = _RULE_PROFILES.get(pt or "")
    return profile


def is_suppressed(profile: GLProfile | None) -> bool:
    return bool(profile is not None and profile.suppress)


# ---------------------------------------------------------------------------- persistence -------
def _dec(value: Any) -> Decimal:
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _q12(value: Decimal) -> Decimal:
    return value.quantize(_Q, rounding=ROUND_HALF_UP)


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
        return format(value, "f")
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    return value


def _movement_line_qty(movement: Mapping[str, Any]) -> tuple[Decimal, Any]:
    """Line quantity in the uom consistent with ``uom_id`` (transaction UoM when present)."""
    uom_id = movement.get("uom_id")
    if uom_id is not None:
        raw = movement.get("qty_uom")
        if raw is None:
            raw = movement.get("qty_base", movement.get("qty"))
    else:
        raw = movement.get("qty_base", movement.get("qty"))
    return _dec(raw), uom_id


def _segments(intent: Mapping[str, Any], movement: Mapping[str, Any]) -> dict[str, Any]:
    segments: dict[str, Any] = {}
    for key in ("class_ref", "department_ref", "subsidiary_ref"):
        value = movement.get(key)
        if value not in (None, ""):
            segments[key] = _jsonable(value)
    dimensions = intent.get("dimensions") or {}
    if isinstance(dimensions, Mapping):
        for key, value in dimensions.items():
            segments.setdefault(str(key), _jsonable(value))
    cost_category = intent.get("cost_category_id")
    if cost_category not in (None, ""):
        segments.setdefault("cost_category_id", _jsonable(cost_category))
    return segments


def _intent_payload(
    *,
    intent: Mapping[str, Any],
    movement: Mapping[str, Any],
    posting_type: str,
    transaction_date: Any,
    fiscal_period_id: Any,
    is_backdated: bool,
    backdated_original_date: Any,
    period_shifted: bool,
    reversal_of_transaction_id: Any,
    reversal_reason: Any,
) -> dict[str, Any]:
    payload = {
        "transaction_type": posting_type,
        "transaction_date": _jsonable(transaction_date),
        "movement_type": movement.get("movement_type"),
        "movement_direction": movement.get("movement_direction"),
        "ledger_line_id": _jsonable(movement.get("_line_id")),
        "ledger_line_number": movement.get("line_number"),
        "item_id": _jsonable(movement.get("item_id")),
        "location_id": _jsonable(movement.get("location_id")),
        "inventory_status_id": _jsonable(movement.get("inventory_status_id")),
        "ownership": movement.get("ownership"),
        "qty_class": movement.get("qty_class"),
        "lot_id": _jsonable(movement.get("lot_id")),
        "serial_id": _jsonable(movement.get("serial_id")),
        "uom_id": _jsonable(movement.get("uom_id")),
        "qty_uom": _jsonable(movement.get("qty_uom")),
        "qty_base": _jsonable(movement.get("qty_base")),
        "value_base": _jsonable(movement.get("value_base")),
        "unit_cost": _jsonable(movement.get("unit_cost")),
        "cost_estimated": bool(movement.get("cost_estimated", False)),
        "reason_code_id": _jsonable(movement.get("reason_code_id")),
        "source_line_ref": _jsonable(movement.get("source_line_ref")),
        "posting_rule_id": intent.get("posting_rule_id"),
        "account_ref": intent.get("account_ref"),
        "cost_category_id": _jsonable(intent.get("cost_category_id")),
        "fiscal_period_id": _jsonable(fiscal_period_id),
        "is_backdated": bool(is_backdated),
        "backdated_original_date": _jsonable(backdated_original_date),
        "period_shifted": bool(period_shifted),
        "reversal_of_transaction_id": _jsonable(reversal_of_transaction_id),
        "reversal_reason": _jsonable(reversal_reason),
    }
    return payload


def build_intent_rows(
    *,
    tenant_id: uuid.UUID,
    transaction_id: uuid.UUID,
    ledger_sequence: int | None,
    idempotency_key: str | None,
    posting_type: str,
    transaction_date: Any,
    currency_code: str,
    exchange_rate: Decimal,
    source_doc_type: str | None,
    source_doc_id: Any,
    fiscal_period_id: Any = None,
    is_backdated: bool = False,
    backdated_original_date: Any = None,
    period_shifted: bool = False,
    reversal_of_transaction_id: Any = None,
    reversal_reason: str | None = None,
    entries: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Build validated ``finance_journal_intent`` rows (pure; no DB access).

    ``entries`` is a sequence of ``{"movement": <ledger movement>, "intents": [<GL intent>...]}``
    in posting line order.  Raises ``422 UNBALANCED_JOURNAL_INTENT`` (or invalid-intent errors)
    before returning rows.
    """
    resolved_source_type = str(source_doc_type).strip() if source_doc_type else ""
    if not resolved_source_type:
        resolved_source_type = UNSPECIFIED_SOURCE_DOC_TYPE
    rate = _dec(exchange_rate) if exchange_rate is not None else Decimal("1")
    rows: list[dict[str, Any]] = []
    intent_line_no = 0
    total_debit = ZERO
    total_credit = ZERO
    for entry in entries:
        movement = entry.get("movement") or {}
        intents = entry.get("intents") or []
        line_qty, line_uom_id = _movement_line_qty(movement)
        for intent in intents:
            intent_line_no += 1
            rule_id = str(intent.get("posting_rule_id") or "").strip()
            account_ref = str(intent.get("account_ref") or "").strip()
            debit = _q12(_dec(intent.get("debit")))
            credit = _q12(_dec(intent.get("credit")))
            if not rule_id:
                raise ledger_error(
                    "finance journal intent is missing a posting_rule_id",
                    code="JOURNAL_INTENT_INVALID",
                    http_status=422,
                    details={"intent_line_no": intent_line_no},
                )
            if not account_ref:
                raise ledger_error(
                    "finance journal intent is missing an account_ref",
                    code="JOURNAL_INTENT_INVALID",
                    http_status=422,
                    details={"intent_line_no": intent_line_no, "posting_rule_id": rule_id},
                )
            if (debit > ZERO) == (credit > ZERO):
                raise ledger_error(
                    "finance journal intent must be exactly one of debit/credit",
                    code="JOURNAL_INTENT_INVALID",
                    http_status=422,
                    details={
                        "intent_line_no": intent_line_no,
                        "posting_rule_id": rule_id,
                        "debit": format(debit, "f"),
                        "credit": format(credit, "f"),
                    },
                )
            intent_qty = _dec(intent.get("qty"))
            qty = intent_qty if intent_qty != ZERO else line_qty
            base_amount = debit if debit > ZERO else credit
            amount_txn = _q12(base_amount / rate) if rate > ZERO else base_amount
            total_debit += debit
            total_credit += credit
            rows.append(
                {
                    "id": uuid.uuid4(),
                    "tenant_id": tenant_id,
                    "intent_line_no": intent_line_no,
                    "inventory_transaction_id": transaction_id,
                    "ledger_sequence": ledger_sequence,
                    "idempotency_key": idempotency_key,
                    "source_doc_type": resolved_source_type,
                    "source_doc_id": source_doc_id,
                    "posting_rule_id": rule_id,
                    "account_ref": account_ref,
                    "debit_amount_base": debit,
                    "credit_amount_base": credit,
                    "amount_txn": amount_txn,
                    "currency_code": str(currency_code or "USD").upper(),
                    "exchange_rate": rate,
                    "qty": qty,
                    "uom_id": line_uom_id,
                    "segments": _segments(intent, movement),
                    "intent_payload": _intent_payload(
                        intent=intent,
                        movement=movement,
                        posting_type=posting_type,
                        transaction_date=transaction_date,
                        fiscal_period_id=fiscal_period_id,
                        is_backdated=is_backdated,
                        backdated_original_date=backdated_original_date,
                        period_shifted=period_shifted,
                        reversal_of_transaction_id=reversal_of_transaction_id,
                        reversal_reason=reversal_reason,
                    ),
                    "status": "RECORDED",
                }
            )
    if rows:
        total_debit = _q12(total_debit)
        total_credit = _q12(total_credit)
        if total_debit != total_credit:
            raise ledger_error(
                "journal intent instruction set is not balanced",
                code="UNBALANCED_JOURNAL_INTENT",
                http_status=422,
                details={
                    "transaction_id": str(transaction_id),
                    "total_debit_base": format(total_debit, "f"),
                    "total_credit_base": format(total_credit, "f"),
                    "intent_line_count": len(rows),
                },
            )
    return rows


#: Idempotent insert: the posting idempotency guard is the first line of defence; the unique
#: ``uq_finance_journal_intent_line`` + ON CONFLICT DO NOTHING is the second line (RULE-PLAT-09).
_INSERT_SQL = text(
    """
    INSERT INTO platform.finance_journal_intent
        (id, tenant_id, intent_line_no, inventory_transaction_id, ledger_sequence, idempotency_key,
         source_doc_type, source_doc_id, posting_rule_id, account_ref, debit_amount_base,
         credit_amount_base, amount_txn, currency_code, exchange_rate, qty, uom_id, segments,
         intent_payload, status, recorded_at)
    VALUES
        (:id, :tenant_id, :intent_line_no, :inventory_transaction_id, :ledger_sequence,
         :idempotency_key, :source_doc_type, :source_doc_id, :posting_rule_id, :account_ref,
         :debit_amount_base, :credit_amount_base, :amount_txn, :currency_code, :exchange_rate,
         :qty, :uom_id, CAST(:segments AS jsonb), CAST(:intent_payload AS jsonb), :status, now())
    ON CONFLICT (tenant_id, inventory_transaction_id, posting_rule_id, intent_line_no)
    DO NOTHING
    RETURNING id
    """
)


async def persist_journal_intents(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    transaction_id: uuid.UUID,
    ledger_sequence: int | None,
    idempotency_key: str | None,
    posting_type: str,
    transaction_date: Any,
    currency_code: str,
    exchange_rate: Decimal,
    source_doc_type: str | None,
    source_doc_id: Any,
    fiscal_period_id: Any = None,
    is_backdated: bool = False,
    backdated_original_date: Any = None,
    period_shifted: bool = False,
    reversal_of_transaction_id: Any = None,
    reversal_reason: str | None = None,
    entries: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Persist one row per GL instruction line inside the caller's posting transaction.

    Idempotent: rows that already exist for the same ``(transaction, rule, intent_line_no)`` are
    skipped (no error, no duplicate).  The caller must NOT commit; the insert participates in the
    posting transaction so a rollback removes the ledger rows and the intents together.
    """
    rows = build_intent_rows(
        tenant_id=tenant_id,
        transaction_id=transaction_id,
        ledger_sequence=ledger_sequence,
        idempotency_key=idempotency_key,
        posting_type=posting_type,
        transaction_date=transaction_date,
        currency_code=currency_code,
        exchange_rate=exchange_rate,
        source_doc_type=source_doc_type,
        source_doc_id=source_doc_id,
        fiscal_period_id=fiscal_period_id,
        is_backdated=is_backdated,
        backdated_original_date=backdated_original_date,
        period_shifted=period_shifted,
        reversal_of_transaction_id=reversal_of_transaction_id,
        reversal_reason=reversal_reason,
        entries=entries,
    )
    if not rows:
        return {"intent_line_count": 0, "inserted": 0, "skipped": 0}
    inserted = 0
    for row in rows:
        params = dict(row)
        params["segments"] = _json_dumps(params["segments"])
        params["intent_payload"] = _json_dumps(params["intent_payload"])
        result = await session.execute(_INSERT_SQL, params)
        if result.scalar_one_or_none() is not None:
            inserted += 1
    return {
        "intent_line_count": len(rows),
        "inserted": inserted,
        "skipped": len(rows) - inserted,
        "posting_rule_ids": sorted({str(row["posting_rule_id"]) for row in rows}),
        "total_debit_base": format(sum((row["debit_amount_base"] for row in rows), ZERO), "f"),
        "total_credit_base": format(sum((row["credit_amount_base"] for row in rows), ZERO), "f"),
    }


def _json_dumps(value: Any) -> str:
    return json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"))


__all__ = [
    "ASSET_REF",
    "GLProfile",
    "PRODUCTION_VARIANCE_REF",
    "UNSPECIFIED_SOURCE_DOC_TYPE",
    "WIP_ASSET_REF",
    "WIP_RULES",
    "build_intent_rows",
    "is_suppressed",
    "persist_journal_intents",
    "resolve_gl_profile",
]
