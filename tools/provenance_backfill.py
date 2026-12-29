#!/usr/bin/env python3
"""Phase 4 P4-3b residual / D-09 offline provenance backfill/repair tool for SCM Suite inventory.

Authority: ``inventory-data-model/phase4/provenance.md`` §10.6 (accepted backfill/repair policy) and
§11 (P4-3b residual completion); ``phase4/PHASE4-PLAN.md`` P4-3; ``phase3/DECISIONS.md`` D-09;
``GAP-REMEDIATION-PLAN.md`` M-04 / D-09. NetSuite reference data only: Inventory Transfer Orders
(linked fulfillments/receipts) and the SCM root set
(https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html) — source
transactions are the audit trail; this repo adds typed ``platform.document_link`` edges.

What this tool does
-------------------
Implements the owner-approved, offline, idempotent repair procedure of provenance.md §10.6. It
never runs inside a migration or inside the read-only gate, and it never modifies or deletes an
existing row. It only appends the two deterministic ledger provenance edge families:

* ``LEDGER_SOURCE`` — for a pre-cutover ``inventory_ledger.inventory_transaction`` that has a
  registered, **active** ``source_doc_type`` and a non-null ``source_doc_id`` and no matching edge:
  create ``(source_doc_type, source_doc_id) -> (INVENTORY_TRANSACTION, transaction_id)`` with
  ``qty = abs(total_qty_base)`` and ``amount_base = abs(total_value_base)`` — the exact semantics of
  ``app.core.document_links.record_ledger_provenance`` / ``create_document_link`` (payload is
  validated with the public-API ``normalize_document_link_payload`` and inserted with the same
  natural-key ``ON CONFLICT DO NOTHING``).
* ``LEDGER_REVERSAL`` — for a pre-cutover transaction with ``reversal_of_transaction_id`` and no
  matching edge: create ``(INVENTORY_TRANSACTION, original_id) ->
  (INVENTORY_TRANSACTION, reversal_id)`` with the reversal's abs header totals, after checking the
  original transaction exists in the same tenant.

Deliberately **not** done (never invents links):

* No registry row is fabricated and no ``source_doc_type`` is rewritten; unregistered/free-text
  labels, typed-without-id labels and untyped ids are reported, not backfilled.
* Inactive (retired) registered codes are reported, not backfilled.
* Rows with conflicting/ambiguous existing ledger edges, or an existing matching edge whose
  qty/amount no longer matches the header, are reported for owner review — never overwritten
  (``platform.document_link`` is append-only, DM-PLAT-02) and never duplicated.
* Legacy ``QUALITY_HOLD:<status id>`` links (from ``quality.inspection`` to legacy
  ``inventory.transaction``) are **recognised and retained unchanged**. A quality T-30 transaction
  that carries the standard ``quality.inspection`` header source is backfilled deterministically
  through the header rule (and the legacy hold link must agree with the header); a legacy hold link
  whose transaction has no matching header source is reported as
  ``quality_hold_link_without_source_header`` / ``ambiguous_quality_hold_link`` and is **not**
  auto-linked: an inferred edge would not match the transaction header required by gate P-04 and
  would require an explicit owner reconciliation of the legacy header (out of scope here).
* Post-cutover rows (``created_at >= --legacy-before``) are never touched: they are owned by the
  writers and the completeness gate (policy §10.6 step 5). The default cutover is the accepted 0042
  provenance cutover ``2026-12-27T00:00:00+00:00``, the same default as ``tools/provenance_checks.py``.
* Fresh rebuilds contain no pre-cutover rows, so the tool is a no-op there.

Safety / modes
--------------
* **Dry-run is the default** and is strictly read-only: connection requests
  ``default_transaction_read_only=on``, runs one ``REPEATABLE READ READ ONLY`` transaction, checks
  every statement with :func:`assert_read_only_sql`, refuses to run unless
  ``transaction_read_only`` is observed ``on``, and issues no writes.
* **``--apply``** is explicit. It runs in one transaction (advisory-locked) and only executes the
  single parameterised ``INSERT INTO platform.document_link ... ON CONFLICT ... DO NOTHING``
  statement guarded by :func:`assert_backfill_insert_sql`; any error rolls the whole repair back.
  Take a verified backup and capture ``tools/provenance_checks.py`` (R-01/R-03) first (policy §10.6
  step 1).
* Re-running ``--apply`` is idempotent: already-linked rows are reported and no edge is inserted;
  conflicts/skips remain reported and untouched.

Usage
-----
    python3 tools/provenance_backfill.py --dsn postgresql://... --json
    python3 tools/provenance_backfill.py --dsn postgresql://... --label pre-repair
    python3 tools/provenance_backfill.py --dsn postgresql://... --apply --json --output report.json
    python3 tools/provenance_backfill.py --dsn postgresql://... --tenant <uuid> --legacy-before 2026-12-27T00:00:00Z

Exit codes: 0 = completed (dry-run or apply; skipped/ambiguous rows are reported, not failures);
1 = apply failed and was rolled back (or verification failed); 2 = usage, connection, query,
read-only-guarantee or output error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.document_links import (  # noqa: E402  (repo import after sys.path setup)
    INVENTORY_TRANSACTION_ENTITY_TYPE,
    LEDGER_REVERSAL_LINK_TYPE,
    LEDGER_SOURCE_LINK_TYPE,
    QUALITY_HOLD_LINK_TYPE_PREFIX,
    SOURCE_DOCUMENT_TYPE_TABLE,
)
from app.core.repositories.artifacts import (  # noqa: E402
    ArtifactsValidation,
    normalize_document_link_payload,
)

REPORT_SCHEMA = "inventory-provenance-backfill/1"
TOOL_VERSION = "1.0.0"
#: Same accepted 0042 provenance cutover default as ``tools/provenance_checks.py``.
DEFAULT_LEGACY_BEFORE = "2026-12-27T00:00:00+00:00"
#: Fixed advisory-lock key for concurrent ``--apply`` runs (any int64; deterministic).
PROVENANCE_BACKFILL_LOCK_KEY = 20261227
#: Legacy quality-hold target type (``inventory.transaction``) and the current transaction type.
TXN_TARGET_TYPES = ("INVENTORY_TRANSACTION", "inventory.transaction")

#: The only write statement this tool ever executes (same semantics as ``create_document_link``).
INSERT_LINK_SQL = """
INSERT INTO platform.document_link
    (id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base,
     created_by, updated_by)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NULL, NULL)
ON CONFLICT (tenant_id, link_type, from_type, from_id, to_type, to_id) DO NOTHING
RETURNING id
"""


class ToolError(RuntimeError):
    """Fatal usage/configuration/query/output error (CLI exit 2)."""


class ApplyError(RuntimeError):
    """Apply transaction failed and was rolled back / post-apply verification failed (exit 1)."""


# --------------------------------------------------------------------------- SQL guards
_READ_ONLY_FORBIDDEN = re.compile(
    r"\b(?:INSERT|INTO|UPDATE|DELETE|MERGE|ALTER|DROP|CREATE|TRUNCATE|GRANT|REVOKE|COPY|CALL|DO|"
    r"SET|LOCK|VACUUM|ANALYZE|REINDEX|CLUSTER|COMMENT|REFRESH|DISCARD|RESET|BEGIN|COMMIT|"
    r"ROLLBACK|SAVEPOINT|RELEASE|ATTACH|DETACH|IMPORT)\b",
    re.IGNORECASE,
)
_SQL_LITERAL = re.compile(r"'(?:''|[^'])*'")


def assert_read_only_sql(sql: str) -> str:
    """Reject anything that is not a single SELECT/WITH statement without DML/DDL keywords."""
    if not isinstance(sql, str):
        raise ValueError("SQL must be a string")
    text = sql.strip()
    if not text:
        raise ValueError("empty SQL")
    if ";" in text[:-1] or text.endswith(";;"):
        raise ValueError("multiple SQL statements are not allowed")
    if text.endswith(";"):
        text = text[:-1].rstrip()
    first = text.split(None, 1)[0].upper() if text else ""
    if first not in {"SELECT", "WITH"}:
        raise ValueError(f"read-only SQL must start with SELECT/WITH, got {first!r}")
    without_literals = _SQL_LITERAL.sub("''", text)
    match = _READ_ONLY_FORBIDDEN.search(without_literals)
    if match is not None:
        raise ValueError(f"forbidden keyword {match.group(0)!r} in read-only SQL")
    return text


def assert_backfill_insert_sql(sql: str) -> str:
    """Allow only the single backfill INSERT ... ON CONFLICT DO NOTHING statement (no arbitrary DML)."""
    if not isinstance(sql, str):
        raise ValueError("SQL must be a string")
    stripped = sql.strip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    if stripped != INSERT_LINK_SQL.strip().rstrip(";"):
        raise ValueError("only the backfill platform.document_link INSERT statement is allowed")
    return stripped


# --------------------------------------------------------------------------- DSN helpers
def normalise_dsn(raw: str) -> str:
    """Turn SQLAlchemy-style URLs into a plain ``postgresql://`` DSN accepted by asyncpg."""
    dsn = (raw or "").strip()
    if not dsn:
        return ""
    for prefix in (
        "postgresql+asyncpg://",
        "postgresql+psycopg://",
        "postgresql+psycopg2://",
        "postgres+asyncpg://",
    ):
        if dsn.startswith(prefix):
            return "postgresql://" + dsn[len(prefix) :]
    if dsn.startswith("postgres://"):
        return "postgresql://" + dsn[len("postgres://") :]
    return dsn


def redact_dsn(raw: str) -> str:
    """Return a connection URL safe for reports: password replaced with ``***``."""
    dsn = normalise_dsn(raw)
    if not dsn:
        return ""
    try:
        parts = urlsplit(dsn)
    except ValueError:
        return "<unparseable-dsn>"
    if not parts.scheme or not parts.hostname:
        return "<unparseable-dsn>"
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    if parts.username:
        netloc = f"{parts.username}:***@{netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _short_error(exc: BaseException, *, limit: int = 300) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {text}"[:limit]


# --------------------------------------------------------------------------- JSON helpers
def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Decimal):
        if value == 0:
            return "0"
        return format(value.normalize(), "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_jsonable(item) for item in value]
    if isinstance(value, bytes | bytearray):
        return bytes(value).hex()
    return str(value)


def _parse_legacy_before(value: str | None) -> datetime:
    raw = (value or DEFAULT_LEGACY_BEFORE).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ToolError(f"--legacy-before is not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        decimal_value = value
    else:
        decimal_value = Decimal(str(value))
    if not decimal_value.is_finite():
        raise ValueError("quantity/value must be finite")
    return decimal_value


def _uuid(value: Any, *, field: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}") from exc


# --------------------------------------------------------------------------- rows & models
@dataclass(frozen=True, slots=True)
class TransactionRow:
    tenant_id: uuid.UUID
    id: uuid.UUID
    transaction_type: str
    source_doc_type: str | None
    source_doc_id: uuid.UUID | None
    reversal_of_transaction_id: uuid.UUID | None
    total_qty_base: Any
    total_value_base: Any
    created_at: datetime
    original_exists: bool = False


@dataclass(frozen=True, slots=True)
class ExistingEdge:
    link_type: str
    from_type: str
    from_id: uuid.UUID
    to_type: str
    to_id: uuid.UUID
    qty: Decimal | None
    amount_base: Decimal | None


@dataclass(frozen=True, slots=True)
class LegacyHoldLink:
    link_id: uuid.UUID
    tenant_id: uuid.UUID
    link_type: str
    from_type: str
    from_id: uuid.UUID
    to_type: str
    to_id: uuid.UUID
    qty: Decimal | None


@dataclass(frozen=True, slots=True)
class EdgeCandidate:
    """One deterministic edge the tool may append (the plan, never a mutation by itself)."""

    kind: str  # LEDGER_SOURCE | LEDGER_REVERSAL
    origin: str  # header | quality_hold_header
    tenant_id: uuid.UUID
    transaction_id: uuid.UUID
    transaction_type: str
    created_at: datetime
    source_doc_type: str | None
    source_doc_id: uuid.UUID | None
    reversal_of_transaction_id: uuid.UUID | None
    link_type: str
    from_type: str
    from_id: uuid.UUID
    to_type: str
    to_id: uuid.UUID
    qty: Decimal
    amount_base: Decimal
    note: str | None = None
    legacy_quality_hold_links: int = 0


@dataclass(frozen=True, slots=True)
class SkipRecord:
    """One row that was not auto-linked and needs no/owner review (reported, never rewritten)."""

    kind: str
    reason: str
    tenant_id: uuid.UUID
    transaction_id: uuid.UUID
    transaction_type: str | None = None
    source_doc_type: str | None = None
    source_doc_id: uuid.UUID | None = None
    reversal_of_transaction_id: uuid.UUID | None = None
    detail: str | None = None
    details: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class Classification:
    status: str  # candidate | already_linked | skipped | informational
    candidate: EdgeCandidate | None = None
    skip: SkipRecord | None = None
    info_reason: str | None = None


@dataclass(slots=True)
class BackfillPlan:
    scope: dict[str, Any]
    candidates: list[EdgeCandidate]
    skipped: list[SkipRecord]
    already_linked: list[dict[str, Any]]
    informational: dict[str, int]
    legacy_quality_hold: dict[str, Any]
    registry: dict[str, Any]


# --------------------------------------------------------------------------- pure classification
def _abs_header_totals(txn: TransactionRow) -> tuple[Decimal, Decimal]:
    return abs(_dec(txn.total_qty_base)), abs(_dec(txn.total_value_base))


def _skip(
    kind: str,
    reason: str,
    txn: TransactionRow,
    *,
    detail: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> Classification:
    return Classification(
        status="skipped",
        skip=SkipRecord(
            kind=kind,
            reason=reason,
            tenant_id=txn.tenant_id,
            transaction_id=txn.id,
            transaction_type=txn.transaction_type,
            source_doc_type=txn.source_doc_type,
            source_doc_id=txn.source_doc_id,
            reversal_of_transaction_id=txn.reversal_of_transaction_id,
            detail=detail,
            details=dict(details) if details is not None else None,
        ),
    )


def _build_candidate(
    *,
    kind: str,
    origin: str,
    txn: TransactionRow,
    from_type: str,
    from_id: uuid.UUID,
    to_id: uuid.UUID,
    note: str | None = None,
    legacy_quality_hold_links: int = 0,
) -> EdgeCandidate:
    qty, amount = _abs_header_totals(txn)
    values = normalize_document_link_payload(
        {
            "link_type": kind,
            "from_type": from_type,
            "from_id": from_id,
            "to_type": INVENTORY_TRANSACTION_ENTITY_TYPE,
            "to_id": to_id,
            "qty": qty,
            "amount_base": amount,
        }
    )
    return EdgeCandidate(
        kind=kind,
        origin=origin,
        tenant_id=txn.tenant_id,
        transaction_id=txn.id,
        transaction_type=txn.transaction_type,
        created_at=txn.created_at,
        source_doc_type=txn.source_doc_type,
        source_doc_id=txn.source_doc_id,
        reversal_of_transaction_id=txn.reversal_of_transaction_id,
        link_type=values["link_type"],
        from_type=values["from_type"],
        from_id=values["from_id"],
        to_type=values["to_type"],
        to_id=values["to_id"],
        qty=values["qty"],
        amount_base=values["amount_base"],
        note=note,
        legacy_quality_hold_links=legacy_quality_hold_links,
    )


def classify_source_transaction(
    txn: TransactionRow,
    *,
    registry: Mapping[str, bool],
    edges: Sequence[ExistingEdge],
    hold_links: Sequence[LegacyHoldLink] = (),
) -> Classification:
    """Classify one source-labeled pre-cutover transaction for ``LEDGER_SOURCE`` backfill.

    ``registry`` maps every registered code to ``is_active``; ``edges`` are the existing
    ``document_link`` rows targeting this transaction; ``hold_links`` are pre-cutover legacy
    ``QUALITY_HOLD:<status>`` links targeting it. Pure: no database access.
    """
    kind = LEDGER_SOURCE_LINK_TYPE
    source_type = txn.source_doc_type
    source_id = txn.source_doc_id
    if source_id is None:
        if source_type is None:
            return Classification(status="informational", info_reason="no_source_label")
        if source_type in registry:
            return Classification(status="informational", info_reason="type_only_label")
        return Classification(status="informational", info_reason="type_only_unregistered_label")
    if source_type is None:
        return _skip(
            kind,
            "untyped_source_doc_id",
            txn,
            detail="source_doc_id is set without a source_doc_type; no registry code is fabricated and no edge is created",
        )
    if source_type not in registry:
        return _skip(
            kind,
            "unregistered_source_doc_type",
            txn,
            detail="legacy free-text/unregistered source_doc_type remains a readable compatibility label; no registry row or edge is fabricated",
        )

    qty, amount = _abs_header_totals(txn)
    source_edges = [edge for edge in edges if edge.link_type == kind]
    matching = [
        edge
        for edge in source_edges
        if edge.from_type == source_type
        and edge.from_id == source_id
        and edge.to_type == INVENTORY_TRANSACTION_ENTITY_TYPE
        and edge.to_id == txn.id
    ]
    if matching:
        if len(matching) > 1:
            return _skip(kind, "ambiguous_multiple_source_edges", txn, details={"matching_edges": len(matching)})
        edge = matching[0]
        if edge.qty == qty and edge.amount_base == amount:
            return Classification(status="already_linked", info_reason="existing_ledger_source_edge")
        return _skip(
            kind,
            "existing_edge_value_mismatch",
            txn,
            detail="existing LEDGER_SOURCE edge qty/amount differs from abs header totals; append-only rows are not rewritten",
            details={
                "edge_qty": edge.qty,
                "edge_amount_base": edge.amount_base,
                "header_qty": qty,
                "header_amount_base": amount,
            },
        )
    if source_edges:
        return _skip(
            kind,
            "ambiguous_conflicting_source_edge",
            txn,
            detail="existing LEDGER_SOURCE edge(s) target this transaction from a different source/endpoint; not auto-resolved",
            details={"existing_source_edges": len(source_edges)},
        )
    if not registry[source_type]:
        return _skip(
            kind,
            "inactive_source_doc_type",
            txn,
            detail="registered source type is retired (is_active=false); historical rows stay readable, no new edge is written",
        )

    hold_from_ids = {link.from_id for link in hold_links}
    hold_consistent = bool(hold_links) and (
        source_type == "quality.inspection"
        and all(link.from_type == "quality.inspection" for link in hold_links)
        and all(link.to_type in TXN_TARGET_TYPES for link in hold_links)
        and hold_from_ids == {source_id}
    )
    if hold_links and not hold_consistent:
        return _skip(
            kind,
            "ambiguous_quality_hold_header_conflict",
            txn,
            detail="legacy QUALITY_HOLD link(s) disagree with the transaction header source; not auto-resolved",
            details={
                "header_source_doc_type": source_type,
                "header_source_doc_id": source_id,
                "hold_from_types": sorted({link.from_type for link in hold_links}),
                "hold_from_ids": sorted({str(link.from_id) for link in hold_links}),
            },
        )

    try:
        candidate = _build_candidate(
            kind=kind,
            origin="quality_hold_header" if hold_consistent else "header",
            txn=txn,
            from_type=source_type,
            from_id=source_id,
            to_id=txn.id,
            note=(
                "header source confirmed by legacy QUALITY_HOLD link(s); legacy link rows retained unchanged"
                if hold_consistent
                else None
            ),
            legacy_quality_hold_links=len(hold_links) if hold_consistent else 0,
        )
    except (ArtifactsValidation, ValueError) as exc:
        return _skip(kind, "invalid_edge_payload", txn, detail=str(exc))
    return Classification(status="candidate", candidate=candidate)


def classify_reversal_transaction(
    txn: TransactionRow,
    *,
    edges: Sequence[ExistingEdge],
) -> Classification:
    """Classify one pre-cutover reversal transaction for ``LEDGER_REVERSAL`` backfill (pure)."""
    kind = LEDGER_REVERSAL_LINK_TYPE
    original_id = txn.reversal_of_transaction_id
    if original_id is None:
        return Classification(status="informational", info_reason="no_reversal_link")
    if original_id == txn.id:
        return _skip(kind, "reversal_self_reference", txn, detail="reversal_of_transaction_id points at the row itself")
    if not txn.original_exists:
        return _skip(
            kind,
            "reversal_original_missing",
            txn,
            detail="original transaction does not exist in the same tenant; an orphan edge is not created",
        )
    qty, amount = _abs_header_totals(txn)
    reversal_edges = [edge for edge in edges if edge.link_type == kind]
    matching = [
        edge
        for edge in reversal_edges
        if edge.from_type == INVENTORY_TRANSACTION_ENTITY_TYPE
        and edge.from_id == original_id
        and edge.to_type == INVENTORY_TRANSACTION_ENTITY_TYPE
        and edge.to_id == txn.id
    ]
    if matching:
        if len(matching) > 1:
            return _skip(kind, "ambiguous_multiple_reversal_edges", txn, details={"matching_edges": len(matching)})
        edge = matching[0]
        if edge.qty == qty and edge.amount_base == amount:
            return Classification(status="already_linked", info_reason="existing_ledger_reversal_edge")
        return _skip(
            kind,
            "existing_edge_value_mismatch",
            txn,
            detail="existing LEDGER_REVERSAL edge qty/amount differs from abs header totals; append-only rows are not rewritten",
            details={
                "edge_qty": edge.qty,
                "edge_amount_base": edge.amount_base,
                "header_qty": qty,
                "header_amount_base": amount,
            },
        )
    if reversal_edges:
        return _skip(
            kind,
            "ambiguous_conflicting_reversal_edge",
            txn,
            detail="existing LEDGER_REVERSAL edge(s) target this transaction from a different original; not auto-resolved",
            details={"existing_reversal_edges": len(reversal_edges)},
        )
    try:
        candidate = _build_candidate(
            kind=kind,
            origin="header",
            txn=txn,
            from_type=INVENTORY_TRANSACTION_ENTITY_TYPE,
            from_id=original_id,
            to_id=txn.id,
        )
    except (ArtifactsValidation, ValueError) as exc:
        return _skip(kind, "invalid_edge_payload", txn, detail=str(exc))
    return Classification(status="candidate", candidate=candidate)


def classify_quality_hold_link_only(
    txn: TransactionRow,
    *,
    hold_links: Sequence[LegacyHoldLink],
    edges: Sequence[ExistingEdge],
) -> Classification:
    """Classify a legacy ``QUALITY_HOLD``-linked transaction with no source header (pure).

    A legacy hold link alone is not auto-linked: the backfilled ``LEDGER_SOURCE`` edge would not
    match the transaction header that P-04 checks. Link-only rows are reported for owner review.
    """
    kind = LEDGER_SOURCE_LINK_TYPE
    if not hold_links:
        return Classification(status="informational", info_reason="no_legacy_quality_hold_link")
    if txn.source_doc_type is not None or txn.source_doc_id is not None:
        return Classification(status="informational", info_reason="quality_hold_link_with_header_source")
    hold_from_ids = {link.from_id for link in hold_links}
    consistent = (
        all(link.from_type == "quality.inspection" for link in hold_links)
        and all(link.to_type in TXN_TARGET_TYPES for link in hold_links)
        and all(link.link_type.startswith(QUALITY_HOLD_LINK_TYPE_PREFIX) for link in hold_links)
        and len(hold_from_ids) == 1
    )
    existing = [
        edge
        for edge in edges
        if edge.link_type == kind
        and edge.from_type == "quality.inspection"
        and edge.from_id in hold_from_ids
        and edge.to_type == INVENTORY_TRANSACTION_ENTITY_TYPE
        and edge.to_id == txn.id
    ]
    if existing:
        return Classification(status="already_linked", info_reason="existing_ledger_source_edge")
    if not consistent:
        return _skip(
            kind,
            "ambiguous_quality_hold_link",
            txn,
            detail="legacy QUALITY_HOLD link(s) have multiple/unknown inspection sources or target types; not auto-resolved",
            details={
                "hold_link_types": sorted({link.link_type for link in hold_links}),
                "hold_from_types": sorted({link.from_type for link in hold_links}),
                "hold_to_types": sorted({link.to_type for link in hold_links}),
                "hold_from_id_count": len(hold_from_ids),
            },
        )
    return _skip(
        kind,
        "quality_hold_link_without_source_header",
        txn,
        detail=(
            "legacy QUALITY_HOLD link names one inspection source but the transaction header has no source "
            "fields; inferring an edge would not match the header (gate P-04), so it is reported for owner "
            "reconciliation and not auto-linked"
        ),
        details={
            "hold_links": len(hold_links),
            "inspection_id": str(next(iter(hold_from_ids))),
            "hold_link_types": sorted({link.link_type for link in hold_links}),
        },
    )


# --------------------------------------------------------------------------- plan queries
async def _fetch(conn: Any, sql: str, *args: Any) -> list[Any]:
    return list(await conn.fetch(assert_read_only_sql(sql), *args))


async def _fetchrow(conn: Any, sql: str, *args: Any) -> Any:
    return await conn.fetchrow(assert_read_only_sql(sql), *args)


async def _fetchval(conn: Any, sql: str, *args: Any) -> Any:
    return await conn.fetchval(assert_read_only_sql(sql), *args)


def _row_to_txn(row: Any, *, with_original: bool = False) -> TransactionRow:
    return TransactionRow(
        tenant_id=_uuid(row["tenant_id"], field="tenant_id"),
        id=_uuid(row["id"], field="id"),
        transaction_type=str(row["transaction_type"]),
        source_doc_type=str(row["source_doc_type"]) if row["source_doc_type"] is not None else None,
        source_doc_id=_uuid(row["source_doc_id"], field="source_doc_id")
        if row["source_doc_id"] is not None
        else None,
        reversal_of_transaction_id=_uuid(row["reversal_of_transaction_id"], field="reversal_of_transaction_id")
        if row["reversal_of_transaction_id"] is not None
        else None,
        total_qty_base=row["total_qty_base"],
        total_value_base=row["total_value_base"],
        created_at=row["created_at"],
        original_exists=bool(row["original_exists"]) if with_original else False,
    )


def _row_to_edge(row: Any) -> ExistingEdge:
    return ExistingEdge(
        link_type=str(row["link_type"]),
        from_type=str(row["from_type"]),
        from_id=_uuid(row["from_id"], field="from_id"),
        to_type=str(row["to_type"]),
        to_id=_uuid(row["to_id"], field="to_id"),
        qty=_dec(row["qty"]) if row["qty"] is not None else None,
        amount_base=_dec(row["amount_base"]) if row["amount_base"] is not None else None,
    )


def _row_to_hold(row: Any) -> LegacyHoldLink:
    return LegacyHoldLink(
        link_id=_uuid(row["link_id"], field="link_id"),
        tenant_id=_uuid(row["tenant_id"], field="tenant_id"),
        link_type=str(row["link_type"]),
        from_type=str(row["from_type"]),
        from_id=_uuid(row["from_id"], field="from_id"),
        to_type=str(row["to_type"]),
        to_id=_uuid(row["to_id"], field="to_id"),
        qty=_dec(row["qty"]) if row["qty"] is not None else None,
    )


async def build_plan(
    conn: Any,
    *,
    legacy_before: datetime,
    tenant: uuid.UUID | None,
) -> BackfillPlan:
    """Read-only planning pass: discover deterministic candidates and reported skips. Never writes."""
    try:
        registry_rows = await _fetch(
            conn,
            "SELECT code, is_active FROM platform.source_document_type ORDER BY code",
        )
    except asyncpg.UndefinedTableError as exc:
        raise ToolError(
            f"{SOURCE_DOCUMENT_TYPE_TABLE} not found: database is not migrated to 0042+; run alembic upgrade head first"
        ) from exc
    registry = {str(row["code"]): bool(row["is_active"]) for row in registry_rows}

    scope_row = await _fetchrow(
        conn,
        "SELECT count(*) FILTER (WHERE t.created_at < $2) AS before_cutover, "
        "count(*) FILTER (WHERE t.created_at >= $2) AS at_or_after_cutover "
        "FROM inventory_ledger.inventory_transaction t "
        "WHERE ($1::uuid IS NULL OR t.tenant_id = $1::uuid)",
        tenant,
        legacy_before,
    )
    source_rows = await _fetch(
        conn,
        "SELECT t.tenant_id, t.id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
        "t.reversal_of_transaction_id, t.total_qty_base, t.total_value_base, t.created_at "
        "FROM inventory_ledger.inventory_transaction t "
        "WHERE t.created_at < $2 "
        "AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid) "
        "AND (t.source_doc_type IS NOT NULL OR t.source_doc_id IS NOT NULL) "
        "ORDER BY t.created_at, t.id",
        tenant,
        legacy_before,
    )
    reversal_rows = await _fetch(
        conn,
        "SELECT t.tenant_id, t.id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
        "t.reversal_of_transaction_id, t.total_qty_base, t.total_value_base, t.created_at, "
        "EXISTS (SELECT 1 FROM inventory_ledger.inventory_transaction o "
        "        WHERE o.tenant_id = t.tenant_id AND o.id = t.reversal_of_transaction_id) AS original_exists "
        "FROM inventory_ledger.inventory_transaction t "
        "WHERE t.created_at < $2 "
        "AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid) "
        "AND t.reversal_of_transaction_id IS NOT NULL "
        "ORDER BY t.created_at, t.id",
        tenant,
        legacy_before,
    )
    scope = {
        "transactions_before_cutover": int(scope_row["before_cutover"] or 0),
        "transactions_at_or_after_cutover": int(scope_row["at_or_after_cutover"] or 0),
        "source_labeled_before_cutover": len(source_rows),
        "reversals_before_cutover": len(reversal_rows),
    }
    edge_rows = await _fetch(
        conn,
        "SELECT l.tenant_id, l.link_type, l.from_type, l.from_id, l.to_type, l.to_id, l.qty, l.amount_base "
        "FROM platform.document_link l "
        "JOIN inventory_ledger.inventory_transaction t "
        "  ON t.tenant_id = l.tenant_id AND t.id = l.to_id "
        "WHERE l.link_type IN ('LEDGER_SOURCE', 'LEDGER_REVERSAL') "
        "AND t.created_at < $2 "
        "AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)",
        tenant,
        legacy_before,
    )
    hold_rows = await _fetch(
        conn,
        "SELECT l.id AS link_id, l.tenant_id, l.link_type, l.from_type, l.from_id, l.to_type, l.to_id, "
        "l.qty, l.created_at "
        "FROM platform.document_link l "
        "WHERE left(l.link_type, 13) = 'QUALITY_HOLD:' "
        "AND l.created_at < $2 "
        "AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
        "ORDER BY l.created_at, l.id",
        tenant,
        legacy_before,
    )
    hold_only_rows = await _fetch(
        conn,
        "SELECT DISTINCT t.tenant_id, t.id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
        "t.reversal_of_transaction_id, t.total_qty_base, t.total_value_base, t.created_at "
        "FROM platform.document_link l "
        "JOIN inventory_ledger.inventory_transaction t "
        "  ON t.tenant_id = l.tenant_id AND t.id = l.to_id "
        "WHERE left(l.link_type, 13) = 'QUALITY_HOLD:' "
        "AND l.created_at < $2 "
        "AND t.created_at < $2 "
        "AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
        "AND t.source_doc_type IS NULL AND t.source_doc_id IS NULL "
        "ORDER BY t.created_at, t.id",
        tenant,
        legacy_before,
    )

    edges_by_txn: dict[tuple[uuid.UUID, uuid.UUID], list[ExistingEdge]] = {}
    for row in edge_rows:
        edge = _row_to_edge(row)
        edge_tenant = _uuid(row["tenant_id"], field="tenant_id")
        edges_by_txn.setdefault((edge_tenant, edge.to_id), []).append(edge)
    holds_by_txn: dict[tuple[uuid.UUID, uuid.UUID], list[LegacyHoldLink]] = {}
    for row in hold_rows:
        hold = _row_to_hold(row)
        holds_by_txn.setdefault((hold.tenant_id, hold.to_id), []).append(hold)

    candidates: list[EdgeCandidate] = []
    skipped: list[SkipRecord] = []
    already_linked: list[dict[str, Any]] = []
    informational: dict[str, int] = {}

    def _info(reason: str | None) -> None:
        key = reason or "informational"
        informational[key] = informational.get(key, 0) + 1

    def _already(txn: TransactionRow, kind: str, reason: str | None) -> None:
        already_linked.append(
            {
                "kind": kind,
                "tenant_id": txn.tenant_id,
                "transaction_id": txn.id,
                "transaction_type": txn.transaction_type,
                "reason": reason,
            }
        )

    consistent_hold_txns = 0
    for row in source_rows:
        txn = _row_to_txn(row)
        key = (txn.tenant_id, txn.id)
        result = classify_source_transaction(
            txn,
            registry=registry,
            edges=edges_by_txn.get(key, []),
            hold_links=holds_by_txn.get(key, []),
        )
        if result.status == "candidate" and result.candidate is not None:
            candidates.append(result.candidate)
            if result.candidate.legacy_quality_hold_links > 0:
                consistent_hold_txns += 1
        elif result.status == "already_linked":
            _already(txn, LEDGER_SOURCE_LINK_TYPE, result.info_reason)
        elif result.status == "skipped" and result.skip is not None:
            skipped.append(result.skip)
        else:
            _info(result.info_reason)

    for row in reversal_rows:
        txn = _row_to_txn(row, with_original=True)
        result = classify_reversal_transaction(txn, edges=edges_by_txn.get((txn.tenant_id, txn.id), []))
        if result.status == "candidate" and result.candidate is not None:
            candidates.append(result.candidate)
        elif result.status == "already_linked":
            _already(txn, LEDGER_REVERSAL_LINK_TYPE, result.info_reason)
        elif result.status == "skipped" and result.skip is not None:
            skipped.append(result.skip)
        else:
            _info(result.info_reason)

    hold_only_skipped = 0
    for row in hold_only_rows:
        txn = _row_to_txn(row)
        key = (txn.tenant_id, txn.id)
        result = classify_quality_hold_link_only(
            txn, hold_links=holds_by_txn.get(key, []), edges=edges_by_txn.get(key, [])
        )
        if result.status == "already_linked":
            _already(txn, LEDGER_SOURCE_LINK_TYPE, result.info_reason)
        elif result.status == "skipped" and result.skip is not None:
            skipped.append(result.skip)
            hold_only_skipped += 1
        else:
            _info(result.info_reason)

    # Legacy quality-hold report metrics (links are never modified; only counted/classified).
    hold_target_keys = set(holds_by_txn)
    source_target_keys = {
        (_uuid(row["tenant_id"], field="tenant_id"), _uuid(row["id"], field="id")) for row in source_rows
    }
    hold_targets_with_header = len(hold_target_keys & source_target_keys)
    hold_conflicts = sum(1 for skip in skipped if skip.reason == "ambiguous_quality_hold_header_conflict")
    hold_unexpected_endpoints = sum(
        1
        for links in holds_by_txn.values()
        for link in links
        if link.from_type != "quality.inspection" or link.to_type not in TXN_TARGET_TYPES
    )
    legacy_quality_hold = {
        "links_total": len(hold_rows),
        "target_transactions": len(hold_target_keys),
        "targets_with_header_source": hold_targets_with_header,
        "targets_without_header_source": len(hold_only_rows),
        "consistent_with_header": consistent_hold_txns,
        "conflicts_with_header": hold_conflicts,
        "link_only_skipped": hold_only_skipped,
        "links_with_unexpected_endpoint": hold_unexpected_endpoints,
        "retained_unchanged": True,
        "note": (
            "Legacy QUALITY_HOLD:<status id> links are recognised and retained verbatim (append-only); the "
            "deterministic quality-hold backfill is the T-30 header rule (source_doc_type=quality.inspection, "
            "source_doc_id=inspection id). Link-only rows are reported, not auto-linked."
        ),
    }
    registry_metrics = {
        "codes_present": len(registry),
        "active": sum(1 for active in registry.values() if active),
        "inactive": sorted(code for code, active in registry.items() if not active),
    }
    return BackfillPlan(
        scope=scope,
        candidates=candidates,
        skipped=skipped,
        already_linked=already_linked,
        informational=informational,
        legacy_quality_hold=legacy_quality_hold,
        registry=registry_metrics,
    )


# --------------------------------------------------------------------------- apply
async def _insert_edge(conn: Any, candidate: EdgeCandidate) -> uuid.UUID | None:
    values = normalize_document_link_payload(
        {
            "link_type": candidate.kind,
            "from_type": candidate.from_type,
            "from_id": candidate.from_id,
            "to_type": candidate.to_type,
            "to_id": candidate.to_id,
            "qty": candidate.qty,
            "amount_base": candidate.amount_base,
        }
    )
    link_id = uuid.uuid4()
    sql = assert_backfill_insert_sql(INSERT_LINK_SQL)
    row = await conn.fetchrow(
        sql,
        link_id,
        candidate.tenant_id,
        values["link_type"],
        values["from_type"],
        values["from_id"],
        values["to_type"],
        values["to_id"],
        values["qty"],
        values["amount_base"],
    )
    return link_id if row is not None else None


async def apply_plan(conn: Any, plan: BackfillPlan) -> list[dict[str, Any]]:
    """Append every planned edge in the caller's transaction; ``ON CONFLICT DO NOTHING`` is idempotent."""
    results: list[dict[str, Any]] = []
    for candidate in plan.candidates:
        link_id = await _insert_edge(conn, candidate)
        results.append(
            {
                "candidate": candidate,
                "link_id": link_id,
                "status": "inserted" if link_id is not None else "already_present",
            }
        )
    return results


# --------------------------------------------------------------------------- report
def _action_payload(
    candidate: EdgeCandidate,
    *,
    status: str,
    link_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    return {
        "kind": candidate.kind,
        "origin": candidate.origin,
        "status": status,
        "link_id": link_id,
        "tenant_id": candidate.tenant_id,
        "transaction_id": candidate.transaction_id,
        "transaction_type": candidate.transaction_type,
        "source_doc_type": candidate.source_doc_type,
        "source_doc_id": candidate.source_doc_id,
        "reversal_of_transaction_id": candidate.reversal_of_transaction_id,
        "from_type": candidate.from_type,
        "from_id": candidate.from_id,
        "to_type": candidate.to_type,
        "to_id": candidate.to_id,
        "qty": candidate.qty,
        "amount_base": candidate.amount_base,
        "note": candidate.note,
        "legacy_quality_hold_links": candidate.legacy_quality_hold_links,
    }


def _skip_payload(skip: SkipRecord) -> dict[str, Any]:
    return {
        "kind": skip.kind,
        "reason": skip.reason,
        "tenant_id": skip.tenant_id,
        "transaction_id": skip.transaction_id,
        "transaction_type": skip.transaction_type,
        "source_doc_type": skip.source_doc_type,
        "source_doc_id": skip.source_doc_id,
        "reversal_of_transaction_id": skip.reversal_of_transaction_id,
        "detail": skip.detail,
        "details": dict(skip.details) if skip.details is not None else None,
    }


def build_report(
    plan: BackfillPlan,
    *,
    mode: str,
    label: str,
    dsn_redacted: str,
    database: Mapping[str, Any],
    read_only: Mapping[str, Any],
    filters: Mapping[str, Any],
    apply_results: Sequence[Mapping[str, Any]] | None = None,
    sample_limit: int = 20,
) -> dict[str, Any]:
    """Build the JSON report from a plan (and optional apply results). Pure/report-only."""
    if mode not in {"dry-run", "apply"}:
        raise ValueError(f"invalid mode {mode!r}")
    if apply_results is not None and mode != "apply":
        raise ValueError("apply_results require mode='apply'")
    actions: list[dict[str, Any]] = []
    inserted = 0
    already_present = 0
    if apply_results is not None:
        for result in apply_results:
            candidate = result["candidate"]
            status = str(result["status"])
            if status == "inserted":
                inserted += 1
            elif status == "already_present":
                already_present += 1
            actions.append(
                _action_payload(
                    candidate,
                    status=status,
                    link_id=result.get("link_id"),
                )
            )
    else:
        for candidate in plan.candidates:
            actions.append(_action_payload(candidate, status="planned"))

    by_reason: dict[str, int] = {}
    for skip in plan.skipped:
        by_reason[skip.reason] = by_reason.get(skip.reason, 0) + 1
    source_candidates = sum(1 for candidate in plan.candidates if candidate.kind == LEDGER_SOURCE_LINK_TYPE)
    reversal_candidates = sum(1 for candidate in plan.candidates if candidate.kind == LEDGER_REVERSAL_LINK_TYPE)
    candidates_total = len(plan.candidates)
    skipped_samples = [_skip_payload(skip) for skip in plan.skipped[:sample_limit]]
    summary = {
        "mode": mode,
        "transactions_before_cutover": int(plan.scope.get("transactions_before_cutover", 0)),
        "transactions_at_or_after_cutover": int(plan.scope.get("transactions_at_or_after_cutover", 0)),
        "source_labeled_transactions": int(plan.scope.get("source_labeled_before_cutover", 0)),
        "reversal_transactions": int(plan.scope.get("reversals_before_cutover", 0)),
        "ledger_source_candidates": source_candidates,
        "ledger_reversal_candidates": reversal_candidates,
        "candidates_total": candidates_total,
        "would_insert": candidates_total if mode == "dry-run" else 0,
        "inserted": inserted if mode == "apply" else 0,
        "already_present": already_present if mode == "apply" else 0,
        "already_linked": len(plan.already_linked),
        "skipped_total": len(plan.skipped),
        "skipped_by_reason": dict(sorted(by_reason.items())),
        "informational": dict(sorted(plan.informational.items())),
        "legacy_quality_hold_links": int(plan.legacy_quality_hold.get("links_total", 0)),
        "legacy_quality_hold_targets": int(plan.legacy_quality_hold.get("target_transactions", 0)),
        "legacy_quality_hold_consistent_with_header": int(
            plan.legacy_quality_hold.get("consistent_with_header", 0)
        ),
        "legacy_quality_hold_link_only_skipped": int(plan.legacy_quality_hold.get("link_only_skipped", 0)),
        "legacy_quality_hold_retained_unchanged": bool(plan.legacy_quality_hold.get("retained_unchanged", True)),
        "writes_attempted": candidates_total if mode == "apply" else 0,
        "writes_committed": inserted if mode == "apply" else 0,
        "completed": True,
        "needs_review": bool(len(plan.skipped)),
    }
    report = {
        "schema": REPORT_SCHEMA,
        "tool_version": TOOL_VERSION,
        "label": label,
        "mode": mode,
        "generated_at": datetime.now(UTC).isoformat(),
        "dsn_redacted": dsn_redacted,
        "database": dict(database),
        "read_only": dict(read_only),
        "filters": dict(filters),
        "registry": dict(plan.registry),
        "legacy_quality_hold": dict(plan.legacy_quality_hold),
        "summary": summary,
        "actions": actions[:sample_limit],
        "actions_total": len(actions),
        "actions_truncated": len(actions) > sample_limit,
        "skipped": skipped_samples,
        "skipped_total": len(plan.skipped),
        "skipped_truncated": len(plan.skipped) > sample_limit,
        "already_linked_samples": [dict(item) for item in plan.already_linked[:sample_limit]],
        "ok": True,
    }
    return _jsonable(report)


def format_human(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    filters = report["filters"]
    lines = [
        f"Provenance backfill ({report['schema']}) mode={report['mode']} label={report['label']}",
        f"database={report['database'].get('database')} legacy_before={filters.get('legacy_before')} "
        f"tenant={filters.get('tenant')}",
        f"scope: transactions_before_cutover={summary['transactions_before_cutover']} "
        f"at_or_after_cutover={summary['transactions_at_or_after_cutover']} "
        f"source_labeled={summary['source_labeled_transactions']} reversals={summary['reversal_transactions']}",
        f"candidates: LEDGER_SOURCE={summary['ledger_source_candidates']} "
        f"LEDGER_REVERSAL={summary['ledger_reversal_candidates']} total={summary['candidates_total']}",
    ]
    if report["mode"] == "dry-run":
        lines.append(
            f"dry-run: would_insert={summary['would_insert']} writes_attempted=0 writes_committed=0 "
            "(read-only; pass --apply explicitly to append edges)"
        )
    else:
        lines.append(
            f"apply: inserted={summary['inserted']} already_present={summary['already_present']} "
            f"writes_committed={summary['writes_committed']}"
        )
    lines.append(
        f"skipped_total={summary['skipped_total']} reasons={summary['skipped_by_reason']} "
        f"already_linked={summary['already_linked']}"
    )
    hold = report["legacy_quality_hold"]
    lines.append(
        f"legacy QUALITY_HOLD links: total={hold.get('links_total')} targets={hold.get('target_transactions')} "
        f"consistent_with_header={hold.get('consistent_with_header')} conflicts={hold.get('conflicts_with_header')} "
        f"link_only_skipped={hold.get('link_only_skipped')} retained_unchanged={hold.get('retained_unchanged')}"
    )
    for action in report["actions"]:
        lines.append(
            f"  [{action['status']}] {action['kind']} txn={action['transaction_id']} "
            f"from={action['from_type']}:{action['from_id']} -> {action['to_type']}:{action['to_id']} "
            f"qty={action['qty']} amount_base={action['amount_base']}"
        )
    for skip in report["skipped"]:
        lines.append(
            f"  [skipped:{skip['reason']}] txn={skip['transaction_id']} kind={skip['kind']} "
            f"source={skip['source_doc_type']} detail={skip['detail'] or ''}"
        )
    lines.append(
        f"Summary: mode={report['mode']} candidates={summary['candidates_total']} "
        f"inserted={summary['inserted']} would_insert={summary['would_insert']} "
        f"skipped={summary['skipped_total']} — completed"
    )
    return "\n".join(lines)


def report_exit_code(report: Mapping[str, Any]) -> int:
    return 0 if report.get("ok") else 1


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="provenance_backfill.py",
        description=(
            "Offline Phase 4 P4-3b / D-09 provenance backfill/repair for SCM Suite inventory: "
            "deterministically append missing LEDGER_SOURCE/LEDGER_REVERSAL edges for pre-cutover "
            "transactions. Dry-run (read-only) by default; pass --apply to write."
        ),
        epilog=(
            "Exit codes: 0 = completed (dry-run or apply; skipped/ambiguous rows are reported, not "
            "failures); 1 = apply failed and was rolled back / verification failed; 2 = usage, "
            "connection, query, read-only-guarantee or output error. See "
            "inventory-data-model/phase4/provenance.md §10.6 and §11."
        ),
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN (default: $DATABASE_URL, then $ALEMBIC_DATABASE_URL, then $TEST_DATABASE_URL); asyncpg or +asyncpg URL accepted.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Append the planned edges in one transaction (explicit opt-in; default is read-only dry-run).",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Explicit read-only dry-run (the default; cannot be combined with --apply).",
    )
    parser.add_argument("--json", action="store_true", help="Print the full JSON report to stdout instead of the human summary.")
    parser.add_argument("--output", default=None, help="Optional path to write the JSON report (atomic write).")
    parser.add_argument(
        "--legacy-before",
        default=DEFAULT_LEGACY_BEFORE,
        help=f"ISO-8601 cutover instant; only rows created before it are eligible for backfill (default {DEFAULT_LEGACY_BEFORE}).",
    )
    parser.add_argument("--tenant", default=None, help="Restrict the plan to one tenant UUID.")
    parser.add_argument("--label", default="unlabelled", help="Free-text label stored in the report.")
    parser.add_argument("--sample-limit", type=int, default=20, help="Maximum actions/skipped samples in the report (0..100; default 20).")
    parser.add_argument("--statement-timeout-ms", type=int, default=60000, help="PostgreSQL statement_timeout in ms (default 60000).")
    parser.add_argument("--connect-timeout", type=float, default=15.0, help="Connection timeout in seconds (default 15).")
    return parser


def _resolve_dsn(args: argparse.Namespace) -> str:
    raw = (
        args.dsn
        or os.environ.get("DATABASE_URL")
        or os.environ.get("ALEMBIC_DATABASE_URL")
        or os.environ.get("TEST_DATABASE_URL")
        or ""
    )
    dsn = normalise_dsn(raw)
    if not dsn:
        raise ToolError("no database DSN: pass --dsn or set DATABASE_URL / ALEMBIC_DATABASE_URL / TEST_DATABASE_URL")
    return dsn


def _resolve_tenant(args: argparse.Namespace) -> uuid.UUID | None:
    if not args.tenant:
        return None
    try:
        return uuid.UUID(str(args.tenant))
    except (ValueError, TypeError) as exc:
        raise ToolError(f"--tenant is not a valid UUID: {args.tenant!r}") from exc


async def run_backfill(args: argparse.Namespace) -> dict[str, Any]:
    dsn = _resolve_dsn(args)
    tenant = _resolve_tenant(args)
    cutover = _parse_legacy_before(args.legacy_before)
    apply_mode = bool(args.apply)
    filters = {
        "legacy_before": cutover.isoformat(),
        "tenant": str(tenant) if tenant is not None else None,
        "sample_limit": int(args.sample_limit),
        "mode": "apply" if apply_mode else "dry-run",
    }
    server_settings: dict[str, str] = {
        "statement_timeout": str(int(args.statement_timeout_ms)),
        "application_name": "provenance_backfill",
    }
    if not apply_mode:
        server_settings["default_transaction_read_only"] = "on"
    try:
        conn = await asyncpg.connect(
            dsn,
            timeout=float(args.connect_timeout),
            server_settings=server_settings,
        )
    except (TimeoutError, OSError, asyncpg.PostgresError) as exc:
        raise ToolError(f"cannot connect: {_short_error(exc)}") from exc

    plan: BackfillPlan | None = None
    apply_results: list[dict[str, Any]] | None = None
    dbinfo: Any = None
    read_only: dict[str, Any]
    try:
        if apply_mode:
            try:
                async with conn.transaction():
                    # Serialise concurrent backfill/repair runs; released automatically at commit/rollback.
                    await conn.execute("SELECT pg_advisory_xact_lock($1)", PROVENANCE_BACKFILL_LOCK_KEY)
                    dbinfo = await conn.fetchrow(
                        "SELECT current_database() AS database, current_setting('server_version') AS server_version"
                    )
                    plan = await build_plan(conn, legacy_before=cutover, tenant=tenant)
                    apply_results = await apply_plan(conn, plan)
                    if len(apply_results) != len(plan.candidates):
                        raise ApplyError(
                            f"apply verification failed: {len(apply_results)} results for {len(plan.candidates)} candidates"
                        )
                    inserted = sum(1 for result in apply_results if result["status"] == "inserted")
                    already_present = sum(1 for result in apply_results if result["status"] == "already_present")
                    if inserted + already_present != len(plan.candidates):
                        raise ApplyError("apply verification failed: inserted+already_present != candidates")
            except (ApplyError, TimeoutError, asyncpg.PostgresError, OSError, ValueError) as exc:
                raise ApplyError(f"apply failed and was rolled back: {_short_error(exc)}") from exc
            read_only = {
                "enforced": False,
                "mode": "apply",
                "single_transaction": True,
                "committed": True,
                "writes_issued": len(plan.candidates) > 0,
                "sql_guard": "only the single parameterised INSERT INTO platform.document_link ... ON CONFLICT DO NOTHING is allowed",
            }
        else:
            try:
                async with conn.transaction(isolation="repeatable_read", readonly=True):
                    observed = await conn.fetchval("SELECT current_setting('transaction_read_only') AS value")
                    observed_default = await conn.fetchval(
                        "SELECT current_setting('default_transaction_read_only') AS value"
                    )
                    if str(observed).lower() != "on":
                        raise ToolError(
                            f"read-only guarantee not observed: transaction_read_only={observed!r}; refusing to run"
                        )
                    dbinfo = await conn.fetchrow(
                        "SELECT current_database() AS database, current_setting('server_version') AS server_version"
                    )
                    plan = await build_plan(conn, legacy_before=cutover, tenant=tenant)
            except ToolError:
                raise
            except asyncpg.UndefinedTableError as exc:
                raise ToolError(
                    f"{SOURCE_DOCUMENT_TYPE_TABLE} not found: database is not migrated to 0042+; run alembic upgrade head first"
                ) from exc
            except (TimeoutError, asyncpg.PostgresError, OSError) as exc:
                raise ToolError(f"query failed: {_short_error(exc)}") from exc
            read_only = {
                "enforced": True,
                "observed_transaction_read_only": "on" if str(observed).lower() == "on" else str(observed),
                "observed_default_transaction_read_only": "on"
                if str(observed_default).lower() == "on"
                else str(observed_default),
                "writes_issued": False,
                "sql_guard": "assert_read_only_sql on every query; REPEATABLE READ READ ONLY transaction",
            }
    finally:
        await conn.close()

    assert plan is not None
    database = {
        "database": dbinfo["database"] if dbinfo is not None else None,
        "server_version": dbinfo["server_version"] if dbinfo is not None else None,
    }
    return build_report(
        plan,
        mode="apply" if apply_mode else "dry-run",
        label=args.label,
        dsn_redacted=redact_dsn(dsn),
        database=database,
        read_only=read_only,
        filters=filters,
        apply_results=apply_results,
        sample_limit=int(args.sample_limit),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 0 <= int(args.sample_limit) <= 100:
        parser.error("--sample-limit must be between 0 and 100")
    if int(args.statement_timeout_ms) < 1000:
        parser.error("--statement-timeout-ms must be at least 1000")
    if float(args.connect_timeout) <= 0:
        parser.error("--connect-timeout must be positive")
    try:
        _parse_legacy_before(args.legacy_before)
    except ToolError as exc:
        print(f"provenance_backfill: error: {exc}", file=sys.stderr)
        return 2
    try:
        report = asyncio.run(run_backfill(args))
    except ApplyError as exc:
        print(f"provenance_backfill: error: {exc}", file=sys.stderr)
        return 1
    except ToolError as exc:
        print(f"provenance_backfill: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("provenance_backfill: interrupted", file=sys.stderr)
        return 2

    if args.output:
        output_path = Path(args.output)
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = output_path.with_name(output_path.name + ".tmp")
            tmp_path.write_text(
                json.dumps(report, sort_keys=True, indent=2, default=_jsonable) + "\n", encoding="utf-8"
            )
            os.replace(tmp_path, output_path)
        except OSError as exc:
            print(f"provenance_backfill: error: cannot write {output_path}: {_short_error(exc)}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2, default=_jsonable))
    else:
        print(format_human(report))
    return report_exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
