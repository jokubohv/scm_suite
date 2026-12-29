#!/usr/bin/env python3
"""Phase 4 P4-3b / D-09 read-only provenance completeness gates for SCM Suite inventory.

Authority: ``inventory-data-model/phase4/provenance.md`` (P4-3 / P4-3b), ``phase4/PHASE4-PLAN.md``
P4-3, ``phase3/DECISIONS.md`` D-09 and ``GAP-REMEDIATION-PLAN.md`` M-04 / D-09. NetSuite reference:
Inventory Transfer Orders (linked fulfillments/receipts) and the SCM root set
(https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html) — source
transactions are the audit trail; this repo adds ``platform.document_link`` as a typed extension.

Gated checks (PASS/FAIL)
------------------------
    P-00  Source-document registry vocabulary (the 35 system codes, valid domains/format).
    P-01  Ledger-source completeness: every post-cutover POSTED transaction with a registered,
          active ``source_doc_type`` and a non-null ``source_doc_id`` has exactly one matching
          ``LEDGER_SOURCE`` edge (registered source document -> transaction).
    P-02  Ledger-reversal completeness: every post-cutover transaction with
          ``reversal_of_transaction_id`` has one ``LEDGER_REVERSAL`` edge (original -> reversal).
    P-03  Post-cutover source typing: non-reversal transactions carrying a source label must use
          a registered ``source_doc_type`` (no new free-text/untyped labels); inherited legacy
          reversals are the documented pass-through exception.
    P-04  Ledger-edge integrity: LEDGER_SOURCE / LEDGER_REVERSAL endpoints, registered source
          types, existing target transactions, header match and abs qty/amount match.
    P-05  Known document-link families: every post-cutover ``link_type`` is a repo-known family
          (exact set plus legacy ``QUALITY_HOLD:<status id>``); free-text link types fail.
    P-06  Document-link endpoint vocabulary: every post-cutover ``from_type`` / ``to_type`` is a
          registered source-document code or a known platform entity type.
    P-07  Document-link reference integrity: transaction-target links point at an existing
          transaction; known boundary link families' source/target documents exist (no orphans).

Report-only checks (never gate)
-------------------------------
    R-01  Pre-cutover legacy rows: unlinked registered-source transactions, unlinked reversals,
          legacy unregistered source labels, post-cutover legacy reversal pass-throughs.
    R-02  Registry usage: active/inactive codes, inactive-code references, unreferenced codes.
    R-03  Pre-cutover link anomalies: unknown families / endpoints / orphan links before the
          cutover (legacy compatibility window; reported, never gated).

Scope / cutover
---------------
``--legacy-before`` (default ``2026-12-27T00:00:00+00:00``, the 0042 provenance cutover date)
separates pre-0042 legacy rows (readable, unbackfilled; report-only) from post-cutover rows
(gated). Fresh rebuilds contain only post-cutover rows, so every row is gated. A reversal of a
legacy row whose source type is unregistered/retired passes through on the header and writes only
``LEDGER_REVERSAL`` (provenance.md §3.4); such post-cutover reversals are reported, not gated.

Read-only guarantees
--------------------
* The connection requests ``default_transaction_read_only=on`` as a startup setting.
* All queries run in one ``REPEATABLE READ READ ONLY`` transaction.
* Every statement passes :func:`assert_read_only_sql` (single SELECT/WITH, no DML/DDL keywords).
* The run refuses to continue unless ``transaction_read_only`` is observed as ``on``.

Usage
-----
    python3 tools/provenance_checks.py --dsn postgresql://... --json
    python3 tools/provenance_checks.py --dsn postgresql://... --checks P-01,P-04
    python3 tools/provenance_checks.py --dsn postgresql://... --exclude R-02 --tenant <uuid>
    python3 tools/provenance_checks.py --list

Exit codes: 0 = all selected gated checks PASS (report-only findings never fail); 1 = at least one
selected gate FAILED; 2 = usage, connection, query, read-only-guarantee or output error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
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
    KNOWN_PLATFORM_ENTITY_TYPES,
    SOURCE_DOCUMENT_CODE_PATTERN,
    SOURCE_DOCUMENT_TYPE_DOMAINS,
    is_known_document_link_type,
)

REPORT_SCHEMA = "inventory-provenance-gates/1"
TOOL_VERSION = "1.0.0"

#: The 0042 acceptance date: provenance edges exist for rows created at/after this instant. Rows
#: before it are legacy (readable, unbackfilled; report-only unless `--legacy-before` is overridden).
DEFAULT_LEGACY_BEFORE = "2026-12-27T00:00:00+00:00"

#: The seeded 35-code registry vocabulary (migration 0042; keep in sync with the registry/static
#: scan test). P-00 gates its presence; registry extensions are not supported in P4-3b.
EXPECTED_SOURCE_DOCUMENT_TYPES: frozenset[str] = frozenset(
    {
        "INVENTORY_ADJUSTMENT",
        "INVENTORY_WORKSHEET",
        "INVENTORY_TRANSFER",
        "INVENTORY_DISTRIBUTION",
        "INVENTORY_COUNT",
        "TRANSFER_ORDER",
        "ORDER_FULFILLMENT",
        "ORDER_RETURN",
        "ITEM_RECEIPT",
        "VENDOR_BILL",
        "VENDOR_BILL_VARIANCE",
        "VENDOR_BILL_LANDED_COST_VARIANCE",
        "VENDOR_CREDIT",
        "VENDOR_RETURN",
        "SPECIAL_ORDER_LINK",
        "PURCHASE_ORDER",
        "STANDALONE",
        "COST_REVALUATION",
        "COST_REVALUATION_REVERSAL",
        "COGS_ADJUSTMENT",
        "COGS_ADJUSTMENT_REVERSAL",
        "LANDED_COST",
        "LANDED_COST_REVERSAL",
        "ASSEMBLY_BUILD",
        "ASSEMBLY_UNBUILD",
        "WIP_TRANSACTION",
        "WMS_INVENTORY_CREATE",
        "WMS_PUTAWAY_TASK",
        "WMS_PICK_TASK",
        "WMS_SHIPMENT",
        "WMS_REPLENISHMENT_TASK",
        "WMS_STATUS_CHANGE_TASK",
        "quality.inspection",
        "CONSIGNMENT_TRANSFER",
        "SALES_ORDER",
    }
)

#: Link-family entity types -> owning table, used for the no-orphan check. Only links between
#: existing repo documents are mapped; external order-boundary demand sources (SALES_ORDER,
#: ORDER_FULFILLMENT, ORDER_RETURN) and event-only labels (PURCHASE_ORDER, STANDALONE) have no
#: repo source table and are not checked for source existence (D-09 defers posted-transaction FKs).
ORPHAN_SOURCE_TABLES: dict[str, str] = {
    "INVENTORY_COUNT": "counts.inventory_count",
    "quality.inspection": "quality.inspection",
    "VENDOR_BILL": "procurement.vendor_bill",
    "ITEM_RECEIPT": "procurement.item_receipt",
    "ITEM": "item_master.item",
    "COUPON": "pricing.coupon",
    "PRICE_UPDATE": "pricing.price_update",
}

ORPHAN_TARGET_TABLES: dict[str, str] = {
    "INVENTORY_TRANSACTION": "inventory_ledger.inventory_transaction",
    "inventory.transaction": "inventory_ledger.inventory_transaction",
    "APPROVAL_REQUEST": "platform.approval_request",
    "COSTING_LANDED_COST": "costing.landed_cost",
    "COST_VARIANCE": "costing.cost_variance",
    "ITEM_PRICE": "pricing.item_price",
    "ITEM": "item_master.item",
    "platform.attachment": "platform.attachment_metadata",
}

_LEDGER_SOURCE = "LEDGER_SOURCE"
_LEDGER_REVERSAL = "LEDGER_REVERSAL"
_INVENTORY_TXN = "INVENTORY_TRANSACTION"
#: Legacy lower-case quality target type and the current transaction target type.
_TXN_TARGET_TYPES = ("INVENTORY_TRANSACTION", "inventory.transaction")


class ToolError(RuntimeError):
    """Fatal usage/configuration/query error (CLI exit 2)."""


# --------------------------------------------------------------------------- read-only SQL guard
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


def _record(row: Any) -> dict[str, Any]:
    return {key: _jsonable(value) for key, value in dict(row).items()}


# --------------------------------------------------------------------------- check registry
@dataclass(frozen=True)
class CheckSpec:
    id: str
    title: str
    kind: str  # "gate" | "report-only"
    rule: str
    authority: str


CHECK_SPECS: tuple[CheckSpec, ...] = (
    CheckSpec(
        "P-00",
        "Source-document registry vocabulary",
        "gate",
        "platform.source_document_type contains exactly the 35 seeded codes, all with valid code format/domain and a label.",
        "provenance.md §2; migration 0042; D-09; M-04",
    ),
    CheckSpec(
        "P-01",
        "Ledger source completeness",
        "gate",
        "Every post-cutover POSTED inventory transaction with a registered source_doc_type and non-null source_doc_id has exactly one LEDGER_SOURCE edge matching (from_type, from_id, INVENTORY_TRANSACTION, transaction id); inactive/retired codes are gated for non-reversal rows, inherited legacy pass-through reversals are exempt.",
        "provenance.md §3.1; D-09; M-04",
    ),
    CheckSpec(
        "P-02",
        "Ledger reversal completeness",
        "gate",
        "Every post-cutover transaction with reversal_of_transaction_id has one LEDGER_REVERSAL edge from the original transaction to the reversal.",
        "provenance.md §3.2; D-09",
    ),
    CheckSpec(
        "P-03",
        "Post-cutover source typing",
        "gate",
        "Post-cutover non-reversal transactions carrying a source label use a registered source_doc_type (no new free-text/untyped source labels); inherited legacy reversals pass through.",
        "provenance.md §3.4, §4; D-09",
    ),
    CheckSpec(
        "P-04",
        "Ledger-edge integrity",
        "gate",
        "LEDGER_SOURCE/LEDGER_REVERSAL edges use the right entity types, registered source codes, existing target transactions, headers that match the edge, and abs header qty/amount.",
        "provenance.md §3.1-§3.4; D-09",
    ),
    CheckSpec(
        "P-05",
        "Known document-link families",
        "gate",
        "Every post-cutover platform.document_link link_type is a known repo family (exact set plus legacy QUALITY_HOLD:<status id>); free-text link types fail.",
        "provenance.md §3.5; P4-3b",
    ),
    CheckSpec(
        "P-06",
        "Document-link endpoint vocabulary",
        "gate",
        "Every post-cutover document_link from_type/to_type is a registered source-document code or a known platform entity type.",
        "provenance.md §3.5; P4-3b",
    ),
    CheckSpec(
        "P-07",
        "Document-link reference integrity",
        "gate",
        "Post-cutover transaction-target links reference an existing inventory transaction; known boundary link families reference existing source/target documents (no orphans).",
        "provenance.md §3.5, §9; P4-3b",
    ),
    CheckSpec(
        "R-01",
        "Legacy/pre-cutover provenance report",
        "report-only",
        "Pre-cutover unlinked registered-source transactions and reversals, legacy unregistered source labels, and post-cutover inherited legacy reversal pass-throughs are reported for backfill planning.",
        "provenance.md §3.4, §4; backfill policy",
    ),
    CheckSpec(
        "R-02",
        "Registry usage report",
        "report-only",
        "Active/inactive registry codes, references to inactive codes and unreferenced codes (boundary/event labels).",
        "provenance.md §2.2; D-09",
    ),
    CheckSpec(
        "R-03",
        "Pre-cutover link anomalies report",
        "report-only",
        "Pre-cutover links with unknown families/endpoints or orphan references are reported, not gated (legacy compatibility window).",
        "provenance.md §3.4, §4",
    ),
)

_CHECK_BY_ID = {spec.id: spec for spec in CHECK_SPECS}
CHECK_BY_ID = _CHECK_BY_ID

# --------------------------------------------------------------------------- SQL fragments
_LEDGER_ISSUE_CTE = """
WITH issues AS (
    SELECT 'source_endpoint' AS reason, l.id AS link_id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
     WHERE l.link_type = 'LEDGER_SOURCE'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.to_type <> 'INVENTORY_TRANSACTION'
    UNION ALL
    SELECT 'source_unregistered', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
      LEFT JOIN platform.source_document_type r ON r.code = l.from_type
     WHERE l.link_type = 'LEDGER_SOURCE'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.to_type = 'INVENTORY_TRANSACTION'
       AND r.code IS NULL
    UNION ALL
    SELECT 'source_missing_target', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
      LEFT JOIN inventory_ledger.inventory_transaction t
             ON t.tenant_id = l.tenant_id AND t.id = l.to_id
     WHERE l.link_type = 'LEDGER_SOURCE'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.to_type = 'INVENTORY_TRANSACTION'
       AND t.id IS NULL
    UNION ALL
    SELECT 'source_header_mismatch', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
      JOIN inventory_ledger.inventory_transaction t
        ON t.tenant_id = l.tenant_id AND t.id = l.to_id
     WHERE l.link_type = 'LEDGER_SOURCE'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.to_type = 'INVENTORY_TRANSACTION'
       AND (t.source_doc_type IS DISTINCT FROM l.from_type
            OR t.source_doc_id IS DISTINCT FROM l.from_id)
    UNION ALL
    SELECT 'source_value_mismatch', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
      JOIN inventory_ledger.inventory_transaction t
        ON t.tenant_id = l.tenant_id AND t.id = l.to_id
     WHERE l.link_type = 'LEDGER_SOURCE'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.to_type = 'INVENTORY_TRANSACTION'
       AND (l.qty IS DISTINCT FROM abs(t.total_qty_base)
            OR l.amount_base IS DISTINCT FROM abs(t.total_value_base))
    UNION ALL
    SELECT 'reversal_endpoint', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
     WHERE l.link_type = 'LEDGER_REVERSAL'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND (l.from_type <> 'INVENTORY_TRANSACTION'
            OR l.to_type <> 'INVENTORY_TRANSACTION'
            OR l.from_id = l.to_id)
    UNION ALL
    SELECT 'reversal_missing_endpoint', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
      LEFT JOIN inventory_ledger.inventory_transaction ft
             ON ft.tenant_id = l.tenant_id AND ft.id = l.from_id
      LEFT JOIN inventory_ledger.inventory_transaction tt
             ON tt.tenant_id = l.tenant_id AND tt.id = l.to_id
     WHERE l.link_type = 'LEDGER_REVERSAL'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.from_type = 'INVENTORY_TRANSACTION'
       AND l.to_type = 'INVENTORY_TRANSACTION'
       AND l.from_id <> l.to_id
       AND (ft.id IS NULL OR tt.id IS NULL)
    UNION ALL
    SELECT 'reversal_header_mismatch', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
      JOIN inventory_ledger.inventory_transaction tt
        ON tt.tenant_id = l.tenant_id AND tt.id = l.to_id
     WHERE l.link_type = 'LEDGER_REVERSAL'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.from_type = 'INVENTORY_TRANSACTION'
       AND l.to_type = 'INVENTORY_TRANSACTION'
       AND l.from_id <> l.to_id
       AND tt.reversal_of_transaction_id IS DISTINCT FROM l.from_id
    UNION ALL
    SELECT 'reversal_value_mismatch', l.id, l.tenant_id, l.link_type,
           l.from_type, l.from_id, l.to_type, l.to_id, l.created_at
      FROM platform.document_link l
      JOIN inventory_ledger.inventory_transaction tt
        ON tt.tenant_id = l.tenant_id AND tt.id = l.to_id
     WHERE l.link_type = 'LEDGER_REVERSAL'
       AND l.created_at >= $2
       AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
       AND l.from_type = 'INVENTORY_TRANSACTION'
       AND l.to_type = 'INVENTORY_TRANSACTION'
       AND l.from_id <> l.to_id
       AND (l.qty IS DISTINCT FROM abs(tt.total_qty_base)
            OR l.amount_base IS DISTINCT FROM abs(tt.total_value_base))
)
"""


def _not_exists(table: str, column: str) -> str:
    """Correlated anti-join predicate for the known document tables (constants only)."""
    if not re.fullmatch(r"[a-z_]+\.[a-z_]+", table):
        raise ToolError(f"invalid table name in orphan mapping: {table!r}")
    if column not in {"from_id", "to_id"}:
        raise ToolError(f"invalid column in orphan mapping: {column!r}")
    return f"NOT EXISTS (SELECT 1 FROM {table} ref WHERE ref.tenant_id = l.tenant_id AND ref.id = l.{column})"


def orphan_predicate() -> str:
    """SQL predicate for P-07 (transaction targets + known boundary family source/target docs)."""
    parts: list[str] = []
    for target in _TXN_TARGET_TYPES:
        table = ORPHAN_TARGET_TABLES[target]
        parts.append(f"(l.to_type = '{target}' AND {_not_exists(table, 'to_id')})")
    for target, table in sorted(ORPHAN_TARGET_TABLES.items()):
        if target in _TXN_TARGET_TYPES:
            continue
        parts.append(f"(l.to_type = '{target}' AND {_not_exists(table, 'to_id')})")
    boundary_sources = " OR ".join(
        f"(l.from_type = '{source}' AND {_not_exists(table, 'from_id')})"
        for source, table in sorted(ORPHAN_SOURCE_TABLES.items())
    )
    parts.append(f"(l.link_type NOT IN ('LEDGER_SOURCE','LEDGER_REVERSAL') AND ({boundary_sources}))")
    return "(" + " OR ".join(parts) + ")"


# --------------------------------------------------------------------------- query helpers
async def _fetch(conn: Any, sql: str, *args: Any) -> list[Any]:
    checked = assert_read_only_sql(sql)
    return list(await conn.fetch(checked, *args))


async def _fetchrow(conn: Any, sql: str, *args: Any) -> Any:
    checked = assert_read_only_sql(sql)
    return await conn.fetchrow(checked, *args)


async def _fetchval(conn: Any, sql: str, *args: Any) -> Any:
    checked = assert_read_only_sql(sql)
    return await conn.fetchval(checked, *args)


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


def _check_payload(
    spec: CheckSpec,
    *,
    violations: int,
    metrics: Mapping[str, Any],
    samples: Sequence[Mapping[str, Any]],
    notes: str | None = None,
) -> dict[str, Any]:
    return {
        "id": spec.id,
        "title": spec.title,
        "kind": spec.kind,
        "rule": spec.rule,
        "authority": spec.authority,
        "status": "FAIL" if spec.kind == "gate" and violations > 0 else "PASS",
        "violations": int(violations),
        "metrics": _jsonable(dict(metrics)),
        "samples": [_jsonable(dict(sample)) for sample in samples],
        "notes": notes,
    }


# --------------------------------------------------------------------------- P-00
async def check_p00(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-00"]
    rows = await _fetch(
        conn,
        "SELECT code, label, domain, is_active FROM platform.source_document_type ORDER BY code",
    )
    by_code = {str(row["code"]): row for row in rows}
    present = set(by_code)
    missing = sorted(EXPECTED_SOURCE_DOCUMENT_TYPES - present)
    unexpected = sorted(present - EXPECTED_SOURCE_DOCUMENT_TYPES)
    invalid = [
        str(row["code"])
        for row in rows
        if str(row["domain"]) not in SOURCE_DOCUMENT_TYPE_DOMAINS
        or not SOURCE_DOCUMENT_CODE_PATTERN.match(str(row["code"]))
        or not str(row["label"] or "").strip()
    ]
    samples: list[dict[str, Any]] = []
    samples.extend({"code": code, "issue": "missing"} for code in missing)
    samples.extend({"code": code, "issue": "unexpected"} for code in unexpected)
    samples.extend({"code": code, "issue": "invalid_format_domain_or_label"} for code in invalid)
    metrics = {
        "codes_expected": len(EXPECTED_SOURCE_DOCUMENT_TYPES),
        "codes_present": len(rows),
        "active": sum(1 for row in rows if bool(row["is_active"])),
        "inactive": sum(1 for row in rows if not bool(row["is_active"])),
        "missing": len(missing),
        "unexpected": len(unexpected),
        "invalid": len(invalid),
    }
    violations = len(missing) + len(unexpected) + len(invalid)
    return _check_payload(spec, violations=violations, metrics=metrics, samples=samples[:sample_limit])


# --------------------------------------------------------------------------- P-01
async def check_p01(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-01"]
    scope = """
          FROM inventory_ledger.inventory_transaction t
          JOIN platform.source_document_type r ON r.code = t.source_doc_type
         WHERE t.source_doc_id IS NOT NULL
           AND t.created_at >= $2
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND (r.is_active OR t.reversal_of_transaction_id IS NULL)
    """
    missing_edge = """
           AND NOT EXISTS (
               SELECT 1 FROM platform.document_link l
                WHERE l.tenant_id = t.tenant_id
                  AND l.link_type = 'LEDGER_SOURCE'
                  AND l.from_type = t.source_doc_type
                  AND l.from_id = t.source_doc_id
                  AND l.to_type = 'INVENTORY_TRANSACTION'
                  AND l.to_id = t.id
           )
    """
    row = await _fetchrow(
        conn,
        "SELECT count(*) AS checked, "
        "count(*) FILTER (WHERE NOT EXISTS ("
        "  SELECT 1 FROM platform.document_link l"
        "   WHERE l.tenant_id = t.tenant_id AND l.link_type = 'LEDGER_SOURCE'"
        "     AND l.from_type = t.source_doc_type AND l.from_id = t.source_doc_id"
        "     AND l.to_type = 'INVENTORY_TRANSACTION' AND l.to_id = t.id)) AS violations "
        + scope,
        tenant,
        legacy_before,
    )
    samples = await _fetch(
        conn,
        "SELECT t.tenant_id, t.id AS transaction_id, t.transaction_type, t.source_doc_type, "
        "t.source_doc_id, t.created_at "
        + scope
        + missing_edge
        + " ORDER BY t.created_at, t.id LIMIT $3",
        tenant,
        legacy_before,
        sample_limit,
    )
    metrics = {
        "scope_transactions": int(row["checked"]),
        "violations": int(row["violations"]),
    }
    return _check_payload(
        spec,
        violations=int(row["violations"]),
        metrics=metrics,
        samples=[_record(s) for s in samples],
        notes="Scope: post-cutover transactions with a registered source_doc_type and a non-null source_doc_id; active codes for any row, inactive/retired codes for non-reversal rows only (inherited legacy pass-through reversals are exempt). Pre-cutover rows are report-only (R-01); unregistered labels are P-03/R-01.",
    )


# --------------------------------------------------------------------------- P-02
async def check_p02(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-02"]
    base_from = """
          FROM inventory_ledger.inventory_transaction t
         WHERE t.reversal_of_transaction_id IS NOT NULL
           AND t.created_at >= $2
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
    """
    missing_edge = """
           AND NOT EXISTS (
               SELECT 1 FROM platform.document_link l
                WHERE l.tenant_id = t.tenant_id
                  AND l.link_type = 'LEDGER_REVERSAL'
                  AND l.from_type = 'INVENTORY_TRANSACTION'
                  AND l.from_id = t.reversal_of_transaction_id
                  AND l.to_type = 'INVENTORY_TRANSACTION'
                  AND l.to_id = t.id
           )
    """
    row = await _fetchrow(
        conn,
        "SELECT count(*) AS checked, "
        "count(*) FILTER (WHERE NOT EXISTS ("
        "  SELECT 1 FROM platform.document_link l"
        "   WHERE l.tenant_id = t.tenant_id AND l.link_type = 'LEDGER_REVERSAL'"
        "     AND l.from_type = 'INVENTORY_TRANSACTION'"
        "     AND l.from_id = t.reversal_of_transaction_id"
        "     AND l.to_type = 'INVENTORY_TRANSACTION' AND l.to_id = t.id)) AS violations "
        + base_from,
        tenant,
        legacy_before,
    )
    samples = await _fetch(
        conn,
        "SELECT t.tenant_id, t.id AS transaction_id, t.transaction_type, "
        "t.reversal_of_transaction_id, t.created_at "
        + base_from
        + missing_edge
        + " ORDER BY t.created_at, t.id LIMIT $3",
        tenant,
        legacy_before,
        sample_limit,
    )
    metrics = {"scope_reversals": int(row["checked"]), "violations": int(row["violations"])}
    return _check_payload(spec, violations=int(row["violations"]), metrics=metrics, samples=[_record(s) for s in samples])


# --------------------------------------------------------------------------- P-03
async def check_p03(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-03"]
    base = """
          FROM inventory_ledger.inventory_transaction t
          LEFT JOIN platform.source_document_type r ON r.code = t.source_doc_type
         WHERE t.created_at >= $2
           AND t.reversal_of_transaction_id IS NULL
           AND (t.source_doc_type IS NOT NULL OR t.source_doc_id IS NOT NULL)
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
    """
    bad = """
           AND ((t.source_doc_type IS NOT NULL AND r.code IS NULL)
                OR (t.source_doc_type IS NULL AND t.source_doc_id IS NOT NULL))
    """
    row = await _fetchrow(
        conn,
        "SELECT count(*) AS checked, "
        "count(*) FILTER (WHERE (t.source_doc_type IS NOT NULL AND r.code IS NULL) "
        "OR (t.source_doc_type IS NULL AND t.source_doc_id IS NOT NULL)) AS violations "
        + base,
        tenant,
        legacy_before,
    )
    samples = await _fetch(
        conn,
        "SELECT t.tenant_id, t.id AS transaction_id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
        "CASE WHEN t.source_doc_type IS NULL THEN 'source_doc_id_without_type' "
        "ELSE 'unregistered_source_doc_type' END AS reason, t.created_at "
        + base
        + bad
        + " ORDER BY t.created_at, t.id LIMIT $3",
        tenant,
        legacy_before,
        sample_limit,
    )
    metrics = {"source_labeled_transactions": int(row["checked"]), "violations": int(row["violations"])}
    return _check_payload(
        spec,
        violations=int(row["violations"]),
        metrics=metrics,
        samples=[_record(s) for s in samples],
        notes="Inherited legacy/retired-source reversals are exempt (provenance.md §3.4) and reported by R-01.",
    )


# --------------------------------------------------------------------------- P-04
async def check_p04(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-04"]
    component_rows = await _fetch(
        conn,
        _LEDGER_ISSUE_CTE + " SELECT reason, count(*) AS n FROM issues GROUP BY reason ORDER BY reason",
        tenant,
        legacy_before,
    )
    components = {str(row["reason"]): int(row["n"]) for row in component_rows}
    violations = sum(components.values())
    samples = await _fetch(
        conn,
        _LEDGER_ISSUE_CTE
        + " SELECT reason, link_id, tenant_id, link_type, from_type, from_id, to_type, to_id, created_at "
        "FROM issues ORDER BY reason, created_at, link_id LIMIT $3",
        tenant,
        legacy_before,
        sample_limit,
    )
    edge_count = await _fetchval(
        conn,
        "SELECT count(*) FROM platform.document_link l "
        "WHERE l.link_type IN ('LEDGER_SOURCE','LEDGER_REVERSAL') "
        "AND l.created_at >= $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)",
        tenant,
        legacy_before,
    )
    metrics = {
        "ledger_edges_checked": int(edge_count or 0),
        "violations": violations,
        "components": components,
    }
    return _check_payload(spec, violations=violations, metrics=metrics, samples=[_record(s) for s in samples])


# --------------------------------------------------------------------------- P-05
async def check_p05(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-05"]
    rows = await _fetch(
        conn,
        "SELECT l.link_type, count(*) AS n FROM platform.document_link l "
        "WHERE l.created_at >= $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
        "GROUP BY l.link_type ORDER BY l.link_type",
        tenant,
        legacy_before,
    )
    unknown = [(str(row["link_type"]), int(row["n"])) for row in rows if not is_known_document_link_type(str(row["link_type"]))]
    total_links = sum(int(row["n"]) for row in rows)
    violations = sum(n for _, n in unknown)
    samples: list[dict[str, Any]] = []
    if unknown and sample_limit > 0:
        sample_rows = await _fetch(
            conn,
            "SELECT l.id, l.tenant_id, l.link_type, l.from_type, l.from_id, l.to_type, l.to_id, l.created_at "
            "FROM platform.document_link l "
            "WHERE l.created_at >= $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
            "AND l.link_type = ANY($3::text[]) ORDER BY l.created_at, l.id LIMIT $4",
            tenant,
            legacy_before,
            [link_type for link_type, _ in unknown],
            sample_limit,
        )
        samples = [_record(row) for row in sample_rows]
    metrics = {
        "links_checked": total_links,
        "link_types_total": len(rows),
        "unknown_link_types": sorted(link_type for link_type, _ in unknown),
        "unknown_links": violations,
    }
    return _check_payload(spec, violations=violations, metrics=metrics, samples=samples)


# --------------------------------------------------------------------------- P-06
async def check_p06(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-06"]
    registry_rows = await _fetch(conn, "SELECT code FROM platform.source_document_type")
    registered = {str(row["code"]) for row in registry_rows}
    allowed = registered | set(KNOWN_PLATFORM_ENTITY_TYPES)
    groups = await _fetch(
        conn,
        "SELECT l.from_type, l.to_type, count(*) AS n FROM platform.document_link l "
        "WHERE l.created_at >= $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
        "GROUP BY l.from_type, l.to_type ORDER BY l.from_type, l.to_type",
        tenant,
        legacy_before,
    )
    unknown_from: set[str] = set()
    unknown_to: set[str] = set()
    total_links = 0
    violations = 0
    samples: list[dict[str, Any]] = []
    for row in groups:
        n = int(row["n"])
        total_links += n
        from_type = str(row["from_type"])
        to_type = str(row["to_type"])
        bad_from = from_type not in allowed
        bad_to = to_type not in allowed
        if bad_from:
            unknown_from.add(from_type)
        if bad_to:
            unknown_to.add(to_type)
        if bad_from or bad_to:
            violations += n
            if len(samples) < sample_limit:
                samples.append({"from_type": from_type, "to_type": to_type, "links": n})
    metrics = {
        "links_checked": total_links,
        "allowed_entity_types": len(allowed),
        "registered_source_codes": len(registered),
        "known_platform_entity_types": len(KNOWN_PLATFORM_ENTITY_TYPES),
        "unknown_from_types": sorted(unknown_from),
        "unknown_to_types": sorted(unknown_to),
        "violations": violations,
    }
    return _check_payload(spec, violations=violations, metrics=metrics, samples=samples[:sample_limit])


# --------------------------------------------------------------------------- P-07
async def check_p07(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["P-07"]
    predicate = orphan_predicate()
    row = await _fetchrow(
        conn,
        "SELECT count(*) AS checked, count(*) FILTER (WHERE " + predicate + ") AS violations "
        "FROM platform.document_link l "
        "WHERE l.created_at >= $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)",
        tenant,
        legacy_before,
    )
    samples = await _fetch(
        conn,
        "SELECT l.id, l.tenant_id, l.link_type, l.from_type, l.from_id, l.to_type, l.to_id, l.created_at "
        "FROM platform.document_link l "
        "WHERE l.created_at >= $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
        "AND " + predicate + " ORDER BY l.created_at, l.id LIMIT $3",
        tenant,
        legacy_before,
        sample_limit,
    )
    metrics = {"links_checked": int(row["checked"]), "violations": int(row["violations"])}
    return _check_payload(
        spec,
        violations=int(row["violations"]),
        metrics=metrics,
        samples=[_record(s) for s in samples],
        notes="Known source/target tables checked: "
        + ", ".join(sorted({*ORPHAN_SOURCE_TABLES.values(), *ORPHAN_TARGET_TABLES.values()})),
    )


# --------------------------------------------------------------------------- R-01
async def check_r01(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["R-01"]
    unlinked_legacy = await _fetchval(
        conn,
        "SELECT count(*) FROM inventory_ledger.inventory_transaction t "
        "JOIN platform.source_document_type r ON r.code = t.source_doc_type AND r.is_active "
        "WHERE t.source_doc_id IS NOT NULL AND t.created_at < $2 "
        "AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid) "
        "AND NOT EXISTS (SELECT 1 FROM platform.document_link l "
        "  WHERE l.tenant_id = t.tenant_id AND l.link_type = 'LEDGER_SOURCE' "
        "    AND l.from_type = t.source_doc_type AND l.from_id = t.source_doc_id "
        "    AND l.to_type = 'INVENTORY_TRANSACTION' AND l.to_id = t.id)",
        tenant,
        legacy_before,
    )
    unlinked_legacy_reversals = await _fetchval(
        conn,
        "SELECT count(*) FROM inventory_ledger.inventory_transaction t "
        "WHERE t.reversal_of_transaction_id IS NOT NULL AND t.created_at < $2 "
        "AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid) "
        "AND NOT EXISTS (SELECT 1 FROM platform.document_link l "
        "  WHERE l.tenant_id = t.tenant_id AND l.link_type = 'LEDGER_REVERSAL' "
        "    AND l.from_type = 'INVENTORY_TRANSACTION' AND l.from_id = t.reversal_of_transaction_id "
        "    AND l.to_type = 'INVENTORY_TRANSACTION' AND l.to_id = t.id)",
        tenant,
        legacy_before,
    )
    legacy_labels = await _fetchrow(
        conn,
        "SELECT count(*) AS rows, count(*) FILTER (WHERE t.source_doc_id IS NOT NULL) AS rows_with_id "
        "FROM inventory_ledger.inventory_transaction t "
        "LEFT JOIN platform.source_document_type r ON r.code = t.source_doc_type "
        "WHERE (t.source_doc_type IS NOT NULL OR t.source_doc_id IS NOT NULL) "
        "AND r.code IS NULL AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)",
        tenant,
    )
    passthrough = await _fetchval(
        conn,
        "SELECT count(*) FROM inventory_ledger.inventory_transaction t "
        "LEFT JOIN platform.source_document_type r ON r.code = t.source_doc_type "
        "WHERE t.reversal_of_transaction_id IS NOT NULL AND t.created_at >= $2 "
        "AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid) "
        "AND (t.source_doc_type IS NOT NULL OR t.source_doc_id IS NOT NULL) "
        "AND (r.code IS NULL OR NOT r.is_active)",
        tenant,
        legacy_before,
    )
    samples = await _fetch(
        conn,
        "SELECT t.tenant_id, t.id AS transaction_id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
        "t.created_at, 'legacy_unlinked_or_unregistered' AS note "
        "FROM inventory_ledger.inventory_transaction t "
        "LEFT JOIN platform.source_document_type r ON r.code = t.source_doc_type "
        "WHERE (t.source_doc_type IS NOT NULL OR t.source_doc_id IS NOT NULL) "
        "AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid) "
        "AND (r.code IS NULL OR (t.source_doc_id IS NOT NULL AND NOT EXISTS ("
        "  SELECT 1 FROM platform.document_link l WHERE l.tenant_id = t.tenant_id "
        "  AND l.link_type = 'LEDGER_SOURCE' AND l.from_type = t.source_doc_type "
        "  AND l.from_id = t.source_doc_id AND l.to_type = 'INVENTORY_TRANSACTION' AND l.to_id = t.id))) "
        "ORDER BY t.created_at, t.id LIMIT $2",
        tenant,
        sample_limit,
    )
    metrics = {
        "legacy_unlinked_registered_source_txns": int(unlinked_legacy or 0),
        "legacy_unlinked_reversal_txns": int(unlinked_legacy_reversals or 0),
        "legacy_unregistered_label_txns": int(legacy_labels["rows"]),
        "legacy_unregistered_label_txns_with_source_id": int(legacy_labels["rows_with_id"]),
        "post_cutover_legacy_passthrough_reversals": int(passthrough or 0),
    }
    return _check_payload(
        spec,
        violations=0,
        metrics=metrics,
        samples=[_record(s) for s in samples],
        notes="Report-only: no backfill is performed by the gate or migration; see provenance.md backfill/repair policy.",
    )


# --------------------------------------------------------------------------- R-02
async def check_r02(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["R-02"]
    rows = await _fetch(
        conn,
        "SELECT domain, is_active, count(*) AS n FROM platform.source_document_type "
        "GROUP BY domain, is_active ORDER BY domain, is_active",
    )
    codes = await _fetch(conn, "SELECT code, domain, is_active FROM platform.source_document_type ORDER BY domain, code")
    inactive = [str(row["code"]) for row in codes if not bool(row["is_active"])]
    txn_codes = {
        str(row["source_doc_type"])
        for row in await _fetch(
            conn,
            "SELECT DISTINCT source_doc_type FROM inventory_ledger.inventory_transaction "
            "WHERE source_doc_type IS NOT NULL AND ($1::uuid IS NULL OR tenant_id = $1::uuid)",
            tenant,
        )
    }
    link_codes = {
        str(row["from_type"])
        for row in await _fetch(
            conn,
            "SELECT DISTINCT from_type FROM platform.document_link "
            "WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)",
            tenant,
        )
    }
    referenced = txn_codes | link_codes
    active_codes = {str(row["code"]) for row in codes if bool(row["is_active"])}
    inactive_txns = await _fetchval(
        conn,
        "SELECT count(*) FROM inventory_ledger.inventory_transaction t "
        "JOIN platform.source_document_type r ON r.code = t.source_doc_type AND NOT r.is_active "
        "WHERE ($1::uuid IS NULL OR t.tenant_id = $1::uuid)",
        tenant,
    )
    inactive_links = await _fetchval(
        conn,
        "SELECT count(*) FROM platform.document_link l "
        "JOIN platform.source_document_type r ON r.code = l.from_type AND NOT r.is_active "
        "WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)",
        tenant,
    )
    unreferenced = sorted(active_codes - referenced)
    metrics = {
        "registry_rows": len(codes),
        "active_codes": len(active_codes),
        "inactive_codes": inactive,
        "by_domain_active": {
            f"{row['domain']}:{'active' if row['is_active'] else 'inactive'}": int(row["n"]) for row in rows
        },
        "inactive_code_transactions": int(inactive_txns or 0),
        "inactive_code_links": int(inactive_links or 0),
        "active_codes_unreferenced": unreferenced,
    }
    samples = [
        {"code": str(row["code"]), "domain": row["domain"], "is_active": bool(row["is_active"])}
        for row in codes
        if not bool(row["is_active"])
    ][:sample_limit] if sample_limit else []
    return _check_payload(
        spec,
        violations=0,
        metrics=metrics,
        samples=samples,
        notes="Unreferenced active codes are boundary/event labels (e.g. SALES_ORDER, PURCHASE_ORDER, STANDALONE) or externally supplied sources; informational only.",
    )


# --------------------------------------------------------------------------- R-03
async def check_r03(conn: Any, *, tenant: Any, legacy_before: datetime, sample_limit: int) -> dict[str, Any]:
    spec = _CHECK_BY_ID["R-03"]
    registry_rows = await _fetch(conn, "SELECT code FROM platform.source_document_type")
    allowed = {str(row["code"]) for row in registry_rows} | set(KNOWN_PLATFORM_ENTITY_TYPES)
    family_rows = await _fetch(
        conn,
        "SELECT l.link_type, count(*) AS n FROM platform.document_link l "
        "WHERE l.created_at < $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
        "GROUP BY l.link_type ORDER BY l.link_type",
        tenant,
        legacy_before,
    )
    endpoint_rows = await _fetch(
        conn,
        "SELECT l.from_type, l.to_type, count(*) AS n FROM platform.document_link l "
        "WHERE l.created_at < $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) "
        "GROUP BY l.from_type, l.to_type ORDER BY l.from_type, l.to_type",
        tenant,
        legacy_before,
    )
    orphan_count = await _fetchval(
        conn,
        "SELECT count(*) FROM platform.document_link l "
        "WHERE l.created_at < $2 AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid) AND " + orphan_predicate(),
        tenant,
        legacy_before,
    )
    total_links = sum(int(row["n"]) for row in family_rows)
    unknown_family = [(str(row["link_type"]), int(row["n"])) for row in family_rows if not is_known_document_link_type(str(row["link_type"]))]
    bad_endpoints = [
        {"from_type": str(row["from_type"]), "to_type": str(row["to_type"]), "links": int(row["n"])}
        for row in endpoint_rows
        if str(row["from_type"]) not in allowed or str(row["to_type"]) not in allowed
    ]
    metrics = {
        "pre_cutover_links": total_links,
        "unknown_link_family_links": sum(n for _, n in unknown_family),
        "unknown_link_families": sorted(link_type for link_type, _ in unknown_family),
        "bad_endpoint_links": sum(row["links"] for row in bad_endpoints),
        "orphan_links": int(orphan_count or 0),
    }
    samples: list[dict[str, Any]] = []
    for link_type, n in unknown_family[:sample_limit]:
        samples.append({"issue": "unknown_link_family", "link_type": link_type, "links": n})
    for row in bad_endpoints[: max(0, sample_limit - len(samples))]:
        samples.append({"issue": "unknown_link_endpoint", **row})
    return _check_payload(spec, violations=0, metrics=metrics, samples=samples[:sample_limit])


# --------------------------------------------------------------------------- runner
_CHECK_FUNCS: dict[str, Any] = {
    "P-00": check_p00,
    "P-01": check_p01,
    "P-02": check_p02,
    "P-03": check_p03,
    "P-04": check_p04,
    "P-05": check_p05,
    "P-06": check_p06,
    "P-07": check_p07,
    "R-01": check_r01,
    "R-02": check_r02,
    "R-03": check_r03,
}
CHECK_FUNCS = _CHECK_FUNCS


def _normalise_check_id(raw: str) -> str:
    token = str(raw).strip().upper()
    if re.fullmatch(r"P-?\d+", token):
        return "P-" + token[1:].lstrip("-").zfill(2)
    if re.fullmatch(r"R-?\d+", token):
        return "R-" + token[1:].lstrip("-").zfill(2)
    raise ValueError(f"unknown check id {raw!r} (known: {', '.join(_CHECK_BY_ID)})")


def select_check_ids(
    include: Sequence[str] | None, exclude: Sequence[str] | None, kind: str | None
) -> list[str]:
    all_ids = [spec.id for spec in CHECK_SPECS]
    if kind is not None:
        all_ids = [spec.id for spec in CHECK_SPECS if spec.kind == kind]
    if include:
        selected = []
        for raw in include:
            for part in str(raw).split(","):
                if part.strip():
                    check_id = _normalise_check_id(part)
                    if check_id not in _CHECK_BY_ID:
                        raise ValueError(f"unknown check id {part!r}")
                    if check_id not in selected:
                        selected.append(check_id)
    else:
        selected = list(all_ids)
    excluded: set[str] = set()
    for raw in exclude or []:
        for part in str(raw).split(","):
            if part.strip():
                excluded.add(_normalise_check_id(part))
    selected = [check_id for check_id in selected if check_id not in excluded]
    return selected


async def run_checks(
    conn: Any,
    check_ids: Sequence[str],
    *,
    tenant: Any = None,
    legacy_before: datetime | None = None,
    sample_limit: int = 10,
) -> list[dict[str, Any]]:
    cutover = legacy_before or _parse_legacy_before(None)
    results: list[dict[str, Any]] = []
    for check_id in check_ids:
        func = _CHECK_FUNCS[check_id]
        results.append(
            await func(conn, tenant=tenant, legacy_before=cutover, sample_limit=int(sample_limit))
        )
    return results


# --------------------------------------------------------------------------- report
def build_report(
    results: Sequence[Mapping[str, Any]],
    *,
    label: str,
    dsn_redacted: str,
    database: Mapping[str, Any],
    read_only: Mapping[str, Any],
    filters: Mapping[str, Any],
) -> dict[str, Any]:
    checks = [dict(result) for result in results]
    gates = [check for check in checks if check["kind"] == "gate"]
    reports = [check for check in checks if check["kind"] == "report-only"]
    gate_failures = [check["id"] for check in gates if check["status"] == "FAIL"]
    gate_violations = sum(int(check["violations"]) for check in gates)
    report_findings = sum(int(check["violations"]) for check in reports)
    summary = {
        "selected": len(checks),
        "gates": len(gates),
        "gates_passed": sum(1 for check in gates if check["status"] == "PASS"),
        "gates_failed": len(gate_failures),
        "gate_failures": gate_failures,
        "gate_violations": gate_violations,
        "report_only": len(reports),
        "report_only_findings": report_findings,
        "overall": "PASS" if not gate_failures else "FAIL",
    }
    return {
        "schema": REPORT_SCHEMA,
        "tool_version": TOOL_VERSION,
        "label": label,
        "generated_at": datetime.now(UTC).isoformat(),
        "dsn_redacted": dsn_redacted,
        "database": dict(database),
        "read_only": dict(read_only),
        "filters": dict(filters),
        "summary": summary,
        "checks": checks,
        "ok": not gate_failures,
    }


def format_human(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        f"Provenance completeness checks ({report['schema']}) label={report['label']}",
        f"database={report['database'].get('database')} legacy_before={report['filters'].get('legacy_before')}",
    ]
    for check in report["checks"]:
        marker = "PASS" if check["status"] == "PASS" else "FAIL"
        kind = "gate" if check["kind"] == "gate" else "report"
        lines.append(
            f"{check['id']:<5} {marker:<4} {kind:<6} violations={check['violations']:<4} {check['title']}"
        )
    lines.append(
        f"Summary: selected={summary['selected']} gates={summary['gates']} passed={summary['gates_passed']} "
        f"failed={summary['gates_failed']} gate_violations={summary['gate_violations']} "
        f"report_only_findings={summary['report_only_findings']} — overall {summary['overall']}"
    )
    if summary["gate_failures"]:
        lines.append("Failed gates: " + ", ".join(summary["gate_failures"]))
    return "\n".join(lines)


def report_exit_code(report: Mapping[str, Any]) -> int:
    return 0 if report.get("ok") else 1


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="provenance_checks.py",
        description=(
            "Read-only Phase 4 P4-3b provenance completeness gates (source registry, ledger "
            "DocumentLink completeness/integrity, link vocabulary/references) for SCM Suite "
            "inventory. Prints PASS/FAIL/REPORT; never writes."
        ),
        epilog=(
            "Exit codes: 0 = all selected gate checks PASS (report-only findings do not fail); "
            "1 = at least one selected gate FAILED; 2 = usage/connection/query/output/read-only error. "
            "See inventory-data-model/phase4/provenance.md."
        ),
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN (default: $DATABASE_URL, then $ALEMBIC_DATABASE_URL, then $TEST_DATABASE_URL); asyncpg or +asyncpg URL accepted.",
    )
    parser.add_argument("--json", action="store_true", help="Print the full JSON report to stdout instead of the human summary.")
    parser.add_argument("--output", default=None, help="Optional path to write the JSON report (atomic write).")
    parser.add_argument(
        "--checks",
        action="append",
        default=None,
        metavar="IDS",
        help="Comma-separated check ids to run (e.g. P-01,P-04 or p1,4); repeatable. Default: all.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="IDS",
        help="Comma-separated check ids to exclude from the selection; repeatable.",
    )
    parser.add_argument("--kind", choices=("gate", "report-only"), default=None, help="Only run checks of this kind.")
    parser.add_argument("--tenant", default=None, help="Restrict row checks to one tenant UUID (registry P-00 stays global).")
    parser.add_argument(
        "--legacy-before",
        default=DEFAULT_LEGACY_BEFORE,
        help=f"ISO-8601 cutover instant; earlier rows are legacy/report-only (default {DEFAULT_LEGACY_BEFORE}).",
    )
    parser.add_argument("--list", action="store_true", help="List registered checks and exit.")
    parser.add_argument("--label", default="unlabelled", help="Free-text label stored in the report.")
    parser.add_argument("--sample-limit", type=int, default=10, help="Maximum samples per check (0..100; default 10).")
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


def _flatten_filters(values: Sequence[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for raw in values:
        for part in str(raw).split(","):
            if part.strip():
                out.append(part.strip())
    return out


async def run_report(args: argparse.Namespace, check_ids: Sequence[str]) -> dict[str, Any]:
    dsn = _resolve_dsn(args)
    tenant: Any = None
    if args.tenant:
        try:
            import uuid as _uuid

            tenant = _uuid.UUID(str(args.tenant))
        except (ValueError, TypeError) as exc:
            raise ToolError(f"--tenant is not a valid UUID: {args.tenant!r}") from exc
    cutover = _parse_legacy_before(args.legacy_before)
    try:
        conn = await asyncpg.connect(
            dsn,
            timeout=float(args.connect_timeout),
            server_settings={
                "default_transaction_read_only": "on",
                "statement_timeout": str(int(args.statement_timeout_ms)),
                "application_name": "provenance_checks",
            },
        )
    except (TimeoutError, OSError, asyncpg.PostgresError) as exc:
        raise ToolError(f"cannot connect: {_short_error(exc)}") from exc
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            observed = await conn.fetchval("SELECT current_setting('transaction_read_only') AS value")
            observed_default = await conn.fetchval("SELECT current_setting('default_transaction_read_only') AS value")
            if str(observed).lower() != "on":
                raise ToolError(
                    f"read-only guarantee not observed: transaction_read_only={observed!r}; refusing to run checks"
                )
            dbinfo = await conn.fetchrow(
                "SELECT current_database() AS database, current_setting('server_version') AS server_version"
            )
            results = await run_checks(
                conn,
                check_ids,
                tenant=tenant,
                legacy_before=cutover,
                sample_limit=int(args.sample_limit),
            )
    except ToolError:
        raise
    except (TimeoutError, asyncpg.PostgresError, OSError) as exc:
        raise ToolError(f"query failed: {_short_error(exc)}") from exc
    finally:
        await conn.close()

    read_only = {
        "enforced": True,
        "observed_transaction_read_only": "on" if str(observed).lower() == "on" else str(observed),
        "observed_default_transaction_read_only": "on" if str(observed_default).lower() == "on" else str(observed_default),
        "writes_issued": False,
        "sql_guard": "assert_read_only_sql on every query; REPEATABLE READ READ ONLY transaction",
    }
    database = {
        "database": dbinfo["database"] if dbinfo is not None else None,
        "server_version": dbinfo["server_version"] if dbinfo is not None else None,
    }
    filters = {
        "checks": list(check_ids),
        "exclude": _flatten_filters(args.exclude),
        "kind": args.kind,
        "tenant": str(tenant) if tenant is not None else None,
        "legacy_before": cutover.isoformat(),
        "sample_limit": int(args.sample_limit),
    }
    return build_report(
        results,
        label=args.label,
        dsn_redacted=redact_dsn(dsn),
        database=database,
        read_only=read_only,
        filters=filters,
    )


def _list_checks(as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                [
                    {"id": spec.id, "title": spec.title, "kind": spec.kind, "rule": spec.rule, "authority": spec.authority}
                    for spec in CHECK_SPECS
                ],
                indent=2,
                sort_keys=True,
            )
        )
        return
    for spec in CHECK_SPECS:
        print(f"{spec.id}\t{spec.kind}\t{spec.title}\t{spec.rule}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.list:
        _list_checks(bool(args.json))
        return 0
    if not 0 <= int(args.sample_limit) <= 100:
        parser.error("--sample-limit must be between 0 and 100")
    if int(args.statement_timeout_ms) < 1000:
        parser.error("--statement-timeout-ms must be at least 1000")
    if float(args.connect_timeout) <= 0:
        parser.error("--connect-timeout must be positive")
    try:
        _parse_legacy_before(args.legacy_before)
        check_ids = select_check_ids(args.checks, args.exclude, args.kind)
    except ValueError as exc:
        print(f"provenance_checks: error: {exc}", file=sys.stderr)
        return 2
    except ToolError as exc:
        print(f"provenance_checks: error: {exc}", file=sys.stderr)
        return 2
    if not check_ids:
        print("provenance_checks: error: no checks selected by the given filters", file=sys.stderr)
        return 2
    try:
        report = asyncio.run(run_report(args, check_ids))
    except ToolError as exc:
        print(f"provenance_checks: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("provenance_checks: interrupted", file=sys.stderr)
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
            print(f"provenance_checks: error: cannot write {output_path}: {_short_error(exc)}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2, default=_jsonable))
    else:
        print(format_human(report))
    return report_exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
