"""Reusable typed provenance helpers for ``platform.document_link`` (Phase 4 P4-3 / D-09).

The platform already owns the append-only edge table ``platform.document_link`` and its read API
(``/api/v1/document-links``). This module adds the two pieces the ledger provenance slice needs:

* **Source-document registry** — ``platform.source_document_type`` (migration 0042) is the global,
  system-seeded vocabulary of source document type codes. ``require_source_document_type`` validates
  a code against it (registered + active) and raises typed errors callers map to problem+json.
* **Edge insertion** — :func:`create_document_link` validates a payload exactly like the public
  API (``normalize_document_link_payload``: link/entity type patterns, non-negative qty/amount,
  no self-link) and inserts idempotently with ``ON CONFLICT DO NOTHING`` on the existing natural
  key ``(tenant_id, link_type, from_type, from_id, to_type, to_id)``.

Ledger provenance semantics (first slice; see ``inventory-data-model/phase4/provenance.md``):

* ``LEDGER_SOURCE`` — from the registered source document (``from_type = source_doc_type``,
  ``from_id = source_doc_id``) to the posted ``INVENTORY_TRANSACTION`` (``to_type`` =
  ``INVENTORY_TRANSACTION``, ``to_id`` = transaction id). Written for every posting that carries
  both a source document type and a source document id.
* ``LEDGER_REVERSAL`` — from the original ``INVENTORY_TRANSACTION`` to its reversal transaction
  (``to_type = INVENTORY_TRANSACTION``). Written when a posting is a reversal
  (``reversal_of_transaction_id`` is set), even when the original had no source document; a
  reversal that inherits a source document also gets its own ``LEDGER_SOURCE`` edge.
* ``qty`` / ``amount_base`` carry the **absolute** transaction header totals
  (``abs(total_qty_base)`` / ``abs(total_value_base)``). They are non-negative to honour the
  existing document-link invariant/API. Balanced internal movements (for example a transfer or a
  T-10/T-11 transfer-order leg whose header totals net to zero) therefore carry 0 on the edge;
  the signed ledger lines remain the quantity/value truth.

The helper is deliberately HTTP-free and does not write ``audit_event`` rows: the posting that
creates the transaction is itself the audit/outbox trail, and the edge is inserted in the caller's
transaction (any posting failure rolls it back). Existing boundary-module ``document_link`` writers
are left unchanged.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.repositories.artifacts import normalize_document_link_payload

#: ``link_type`` values owned by the ledger provenance slice (``LINK_TYPE_PATTERN``-compatible).
LEDGER_SOURCE_LINK_TYPE = "LEDGER_SOURCE"
LEDGER_REVERSAL_LINK_TYPE = "LEDGER_REVERSAL"

#: Entity type used at both ends of a ledger posting target. Matches the existing
#: ``to_type="INVENTORY_TRANSACTION"`` convention used by other document_link writers.
INVENTORY_TRANSACTION_ENTITY_TYPE = "INVENTORY_TRANSACTION"

SOURCE_DOCUMENT_TYPE_TABLE = "platform.source_document_type"

#: P4-3b: non-registry entity types used at the ends of the repo's known boundary link families.
#: A link end is valid when it is either a registered source-document code or one of these known
#: platform entity types. The completeness gate (``tools/provenance_checks.py``) enforces this
#: vocabulary; ``inventory.transaction`` is the legacy lower-case quality target type kept for
#: compatibility, not a new convention.
KNOWN_PLATFORM_ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "INVENTORY_TRANSACTION",  # ledger / count / bill-reversal targets
        "inventory.transaction",  # legacy quality hold/release target type (retained)
        "platform.attachment",  # QUALITY_IMAGE
        "APPROVAL_REQUEST",  # COUNT_APPROVAL_REQUEST / WORKSHEET_APPROVAL_REQUEST
        "ITEM",  # TYPE_MIGRATION
        "COUPON",  # coupon redemption APPLIED_TO
        "PRICE_UPDATE",  # price-update APPLIED_TO / SUPERSEDED_BY
        "ITEM_PRICE",  # price-update targets
        "COSTING_LANDED_COST",  # landed-cost bridges
        "COST_VARIANCE",  # landed-cost absorption variance
    }
)

#: P4-3b: exact ``link_type`` families written by repo app code. ``QUALITY_HOLD:<status id>`` is
#: the one legacy parameterised family (see :data:`QUALITY_HOLD_LINK_TYPE_PREFIX`). The public
#: document-link API remains open during the compatibility window; the provenance gate flags any
#: other/free-text link type as unclassified.
QUALITY_HOLD_LINK_TYPE_PREFIX = "QUALITY_HOLD:"

KNOWN_DOCUMENT_LINK_TYPES: frozenset[str] = frozenset(
    {
        "LEDGER_SOURCE",
        "LEDGER_REVERSAL",
        "QUALITY_RELEASE",
        "QUALITY_IMAGE",
        "INVENTORY_COUNT_VARIANCE",
        "INVENTORY_COUNT_CONSIGNED_ADJUSTMENT",
        "COUNT_APPROVAL_REQUEST",
        "WORKSHEET_APPROVAL_REQUEST",
        "LANDED_COST_ESTIMATE",
        "LANDED_COST_ACTUAL",
        "LANDED_COST_ESTIMATE_REVERSAL",
        "LANDED_COST_ACTUAL_REVERSAL",
        "LANDED_COST_VARIANCE_REVERSAL",
        "VENDOR_BILL_REVERSAL",
        "APPLIED_TO",
        "SUPERSEDED_BY",
        "TYPE_MIGRATION",
    }
)


def is_known_document_link_type(link_type: str) -> bool:
    """Return whether ``link_type`` is a repo-known document-link family (exact or quality-hold)."""
    if not isinstance(link_type, str):
        return False
    if link_type in KNOWN_DOCUMENT_LINK_TYPES:
        return True
    return link_type.startswith(QUALITY_HOLD_LINK_TYPE_PREFIX) and len(link_type) > len(
        QUALITY_HOLD_LINK_TYPE_PREFIX
    )

#: ``domain`` values accepted by the registry CHECK and the seed.
SOURCE_DOCUMENT_TYPE_DOMAINS: tuple[str, ...] = (
    "INVENTORY",
    "PROCUREMENT",
    "COSTING",
    "MANUFACTURING",
    "WMS",
    "QUALITY",
    "CONSIGNED",
    "SALES",
)

#: Same shape as the public API's ``ENTITY_TYPE_PATTERN`` (max 64 chars). Codes are kept in their
#: exact legacy form: upper snake for almost all, dotted lower-case for ``quality.inspection``.
SOURCE_DOCUMENT_CODE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")


class SourceDocumentTypeError(ValueError):
    """Base error for source-document registry validation (HTTP-free; map to problem+json)."""

    code = "SOURCE_DOCUMENT_TYPE_INVALID"

    def __init__(
        self,
        message: str,
        *,
        source_doc_type: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.source_doc_type = source_doc_type
        self.details: dict[str, Any] = dict(details or {})


class SourceDocumentTypeNotFound(SourceDocumentTypeError):
    """The code is not registered in ``platform.source_document_type`` (or is malformed)."""

    code = "UNKNOWN_SOURCE_DOCUMENT_TYPE"


class SourceDocumentTypeInactive(SourceDocumentTypeError):
    """The code is registered but retired (``is_active = false``); new provenance is refused."""

    code = "SOURCE_DOCUMENT_TYPE_INACTIVE"


@dataclass(frozen=True, slots=True)
class SourceDocumentType:
    """One registered source-document type (the read model of ``platform.source_document_type``)."""

    code: str
    label: str
    domain: str
    description: str | None
    is_active: bool


def _as_uuid(value: Any, *, field: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}") from exc


def _as_decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    try:
        decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError("invalid decimal quantity/value") from exc
    if not decimal_value.is_finite():  # pragma: no cover - defensive
        raise ValueError("decimal quantity/value must be finite")
    return decimal_value


def _source_document_row(row: Any) -> SourceDocumentType:
    return SourceDocumentType(
        code=str(row["code"]),
        label=str(row["label"]),
        domain=str(row["domain"]),
        description=str(row["description"]) if row.get("description") is not None else None,
        is_active=bool(row["is_active"]),
    )


# --------------------------------------------------------------------------- registry reads ----
async def get_source_document_type(
    session: AsyncSession, code: str
) -> SourceDocumentType | None:
    """Return the registered source-document type for ``code`` (active or inactive), or ``None``."""
    if not isinstance(code, str) or not code:
        return None
    row = (
        await session.execute(
            text(
                "SELECT code, label, domain, description, is_active "
                "FROM platform.source_document_type WHERE code = :code"
            ),
            {"code": code},
        )
    ).mappings().first()
    return _source_document_row(row) if row is not None else None


async def list_source_document_types(
    session: AsyncSession,
    *,
    domain: str | None = None,
    include_inactive: bool = False,
) -> list[SourceDocumentType]:
    """List registry rows deterministically (domain, code); active-only by default."""
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if domain is not None:
        clauses.append("domain = :domain")
        params["domain"] = domain
    if not include_inactive:
        clauses.append("is_active = true")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = (
        await session.execute(
            text(
                "SELECT code, label, domain, description, is_active "
                f"FROM platform.source_document_type{where} ORDER BY domain, code"
            ),
            params,
        )
    ).mappings().all()
    return [_source_document_row(row) for row in rows]


async def require_source_document_type(
    session: AsyncSession, code: str
) -> SourceDocumentType:
    """Validate ``code`` against the registry: registered and active, else raise.

    Raises :class:`SourceDocumentTypeNotFound` for a missing/malformed code and
    :class:`SourceDocumentTypeInactive` for a retired code. Callers translate these to their own
    typed error (the ledger maps them to ``UNKNOWN_SOURCE_DOCUMENT_TYPE`` /
    ``SOURCE_DOCUMENT_TYPE_INACTIVE``, HTTP 422).
    """
    if not isinstance(code, str) or not SOURCE_DOCUMENT_CODE_PATTERN.match(code):
        raise SourceDocumentTypeNotFound(
            f"source_doc_type {code!r} is not a valid registered source-document code",
            source_doc_type=str(code) if code is not None else None,
            details={"source_doc_type": code, "registry": SOURCE_DOCUMENT_TYPE_TABLE},
        )
    row = await get_source_document_type(session, code)
    if row is None:
        raise SourceDocumentTypeNotFound(
            f"source_doc_type {code!r} is not registered in {SOURCE_DOCUMENT_TYPE_TABLE}",
            source_doc_type=code,
            details={"source_doc_type": code, "registry": SOURCE_DOCUMENT_TYPE_TABLE},
        )
    if not row.is_active:
        raise SourceDocumentTypeInactive(
            f"source_doc_type {code!r} is registered but inactive",
            source_doc_type=code,
            details={"source_doc_type": code, "registry": SOURCE_DOCUMENT_TYPE_TABLE},
        )
    return row


# --------------------------------------------------------------------------- edge insertion ---
async def create_document_link(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID | str,
    link_type: str,
    from_type: str,
    from_id: uuid.UUID | str,
    to_type: str,
    to_id: uuid.UUID | str,
    qty: Any = None,
    amount_base: Any = None,
    created_by: uuid.UUID | str | None = None,
    allow_signed_amount: bool = False,
) -> uuid.UUID | None:
    """Idempotently append one typed ``platform.document_link`` edge.

    Validation matches the public document-link API (``normalize_document_link_payload``): type
    patterns, UUID ends, non-negative finite qty/amount, no self-link. Insertion is
    ``ON CONFLICT (tenant_id, link_type, from_type, from_id, to_type, to_id) DO NOTHING`` and
    returns the new link id, or ``None`` when the natural key already existed (replay).

    ``allow_signed_amount`` is the narrow P4-3b compatibility exception for the legacy
    ``LANDED_COST_ESTIMATE_REVERSAL`` edge, whose pre-existing writer records the negated
    estimated amount. It relaxes only the non-negative check on ``amount_base`` (must still be a
    finite decimal); ``qty`` and every other validation stay API-equivalent. Leave it ``False``
    for all new edges.
    """
    values = normalize_document_link_payload(
        {
            "link_type": link_type,
            "from_type": from_type,
            "from_id": from_id,
            "to_type": to_type,
            "to_id": to_id,
            "qty": qty,
            "amount_base": None if allow_signed_amount else amount_base,
        }
    )
    if allow_signed_amount and amount_base is not None:
        values["amount_base"] = _as_decimal(amount_base)
    tenant_uuid = _as_uuid(tenant_id, field="tenant_id")
    actor_uuid = _as_uuid(created_by, field="created_by") if created_by is not None else None
    link_id = uuid.uuid4()
    result = await session.execute(
        text(
            """
            INSERT INTO platform.document_link
                (id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base,
                 created_by, updated_by)
            VALUES (:id, :tenant_id, :link_type, :from_type, :from_id, :to_type, :to_id, :qty,
                    :amount_base, :actor, :actor)
            ON CONFLICT (tenant_id, link_type, from_type, from_id, to_type, to_id) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": link_id,
            "tenant_id": tenant_uuid,
            "link_type": values["link_type"],
            "from_type": values["from_type"],
            "from_id": values["from_id"],
            "to_type": values["to_type"],
            "to_id": values["to_id"],
            "qty": values["qty"],
            "amount_base": values["amount_base"],
            "actor": actor_uuid,
        },
    )
    row = result.first()
    return link_id if row is not None else None


async def record_ledger_provenance(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID | str,
    source_doc_type: str | None,
    source_doc_id: uuid.UUID | str | None,
    transaction_id: uuid.UUID | str,
    total_qty_base: Any,
    total_value_base: Any,
    reversal_of_transaction_id: uuid.UUID | str | None = None,
) -> dict[str, uuid.UUID | None]:
    """Write the D-09 provenance edges for one posted ledger transaction.

    Returns ``{"ledger_source": id|None, "ledger_reversal": id|None}`` (``None`` when the edge was
    not applicable or already existed). The source type is re-validated against the registry when
    a source-document edge is written, so the helper is safe to call outside the posting path.
    """
    qty = abs(_as_decimal(total_qty_base))
    amount = abs(_as_decimal(total_value_base))
    tenant_uuid = _as_uuid(tenant_id, field="tenant_id")
    transaction_uuid = _as_uuid(transaction_id, field="transaction_id")
    edges: dict[str, uuid.UUID | None] = {"ledger_source": None, "ledger_reversal": None}
    if source_doc_id is not None:
        if not source_doc_type:
            raise SourceDocumentTypeError(
                "source_doc_id requires a registered source_doc_type",
                details={"registry": SOURCE_DOCUMENT_TYPE_TABLE},
            )
        await require_source_document_type(session, source_doc_type)
        edges["ledger_source"] = await create_document_link(
            session,
            tenant_id=tenant_uuid,
            link_type=LEDGER_SOURCE_LINK_TYPE,
            from_type=source_doc_type,
            from_id=source_doc_id,
            to_type=INVENTORY_TRANSACTION_ENTITY_TYPE,
            to_id=transaction_uuid,
            qty=qty,
            amount_base=amount,
        )
    if reversal_of_transaction_id is not None:
        original_uuid = _as_uuid(reversal_of_transaction_id, field="reversal_of_transaction_id")
        edges["ledger_reversal"] = await create_document_link(
            session,
            tenant_id=tenant_uuid,
            link_type=LEDGER_REVERSAL_LINK_TYPE,
            from_type=INVENTORY_TRANSACTION_ENTITY_TYPE,
            from_id=original_uuid,
            to_type=INVENTORY_TRANSACTION_ENTITY_TYPE,
            to_id=transaction_uuid,
            qty=qty,
            amount_base=amount,
        )
    return edges


__all__ = [
    "INVENTORY_TRANSACTION_ENTITY_TYPE",
    "KNOWN_DOCUMENT_LINK_TYPES",
    "KNOWN_PLATFORM_ENTITY_TYPES",
    "LEDGER_REVERSAL_LINK_TYPE",
    "LEDGER_SOURCE_LINK_TYPE",
    "QUALITY_HOLD_LINK_TYPE_PREFIX",
    "SOURCE_DOCUMENT_CODE_PATTERN",
    "SOURCE_DOCUMENT_TYPE_DOMAINS",
    "SOURCE_DOCUMENT_TYPE_TABLE",
    "SourceDocumentType",
    "SourceDocumentTypeError",
    "SourceDocumentTypeInactive",
    "SourceDocumentTypeNotFound",
    "create_document_link",
    "get_source_document_type",
    "is_known_document_link_type",
    "list_source_document_types",
    "record_ledger_provenance",
    "require_source_document_type",
]
