#!/usr/bin/env python3
"""Phase 3 read-only reconciliation and legal-state gates (C-01..C-21, relevant subset).

Authority: ``inventory-data-model/GAP-REMEDIATION-PLAN.md`` Revision 2 §2, with the corrections
recorded in ``inventory-data-model/phase3/DECISIONS.md`` and the Phase 3 workstream handoffs.
This tool **audits row data and a small set of installed catalog facts**; it never writes.

Scope of this runner
--------------------
Gated (PASS/FAIL):
    C-01 header totals, C-02a detail quantity, C-02b new-row detail value allocation,
    C-03 balance quantity (detail truth), C-04 bin conservation, C-05 lot projection
    (``qty_on_hand`` only), C-06 commitments, C-07 allocation, C-08 serial projection,
    C-09 in-transit, C-10 cost (incl. the W1 derived ``inventory_balance.value_base``
    projection; canonical item_cost only — no group-average mirror since P4-1/0041),
    C-11 posting links, C-12 imports, C-13 counts,
    C-14 orphans, C-15 identity, C-16 partitions, C-17 legal state, C-18 TO stage links,
    C-19 WIP close/commitments/events, C-20 fiscal period (incl. cost-entry
    ``period_shifted`` and ``cost_variance.fiscal_period_id``), C-21 cost version.
Report-only components (never gate):
    C-02b pre-cutover legacy all-zero details; C-04 unbinned remainder; C-05 lot-master
    expiry source; C-06 policy over-commitment; C-15 null/blank document numbers;
    C-20 non-OPEN-period references / unposted landed costs; C-21 unpublished events;
    C-09/C-13 informational metrics.  (``inventory_balance_lot.qty_committed`` /
    ``expiry_date``, serial ``customer_ref`` / ``specific_cost`` and the legacy TO
    ``posted_transaction_id`` / line ``qty_committed`` columns were retired in 0040 —
    see ``inventory-data-model/phase3/OPEN-DECISIONS.md`` W1.)

All 22 checks C-01..C-21 are delivered (``not_evaluated=[]``). This runner does not claim NetSuite
parity; allowed state sets are the repo's declared/delivered sets, and known repo extension states
(e.g. count ``CANCELLED``) are allowed.

Read-only guarantees
--------------------
* The connection requests ``default_transaction_read_only=on`` as a startup setting.
* All queries run in one ``REPEATABLE READ READ ONLY`` transaction.
* Every statement passes :func:`assert_read_only_sql` (single SELECT/WITH, no DML/DDL keywords).
* The run refuses to continue unless ``transaction_read_only`` is observed as ``on``.

Usage
-----
    python3 tools/phase3_checks.py --dsn postgresql://... --json
    python3 tools/phase3_checks.py --dsn postgresql://... --checks C-04,C-05,C-17
    python3 tools/phase3_checks.py --dsn postgresql://... --exclude C-16 --tenant <uuid>
    python3 tools/phase3_checks.py --list

Exit codes: 0 = all selected gated checks PASS (report-only findings never fail); 1 = at least one
selected gate FAILED; 2 = usage, connection, query, read-only-guarantee or output error.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
REPORT_SCHEMA = "inventory-phase3-gates/1"
TOOL_VERSION = "1.0.0"
DEFAULT_MODEL = ROOT / "inventory-data-model" / "inventory-data-model.json"
VERSIONS_DIR = ROOT / "app" / "migrations" / "versions"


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


# --------------------------------------------------------------------------- JSON/identifier helpers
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
    if isinstance(value, list | tuple | set):
        return [_jsonable(item) for item in value]
    if isinstance(value, bytes | bytearray):
        return bytes(value).hex()
    return str(value)


def _record(row: Any) -> dict[str, Any]:
    return {key: _jsonable(value) for key, value in dict(row).items()}


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_qualified(name: str) -> str:
    parts = name.split(".")
    if len(parts) != 2 or not all(parts):
        raise ToolError(f"expected schema-qualified relation, got {name!r}")
    return f"{quote_ident(parts[0])}.{quote_ident(parts[1])}"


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
        "C-01",
        "Header totals",
        "gate",
        "inventory_transaction.total_qty_base/value_base = sum(lines), null-safe.",
        "GAP §2 C-01",
    ),
    CheckSpec(
        "C-02a",
        "Detail quantity",
        "gate",
        "Every physical line (qty_base <> 0) has detail(s) and SUM(detail.qty_base) = line.qty_base; no value comparison.",
        "GAP §2 C-02a",
    ),
    CheckSpec(
        "C-02b",
        "Detail value",
        "gate",
        "GATE for new rows: every physical line (qty_base <> 0, including value_base = 0 lines) created at/after the allocation cutover has SUM(detail.value_base) = line.value_base. Documented legacy all-zero rows before the cutover are a report-only exception.",
        "GAP §2 C-02b / G-03 / M-23 allocation (task-33)",
    ),
    CheckSpec(
        "C-03",
        "Balance quantity",
        "gate",
        "Detail truth (line qty_class, detail status/ownership/lot/serial, physical lines only) equals inventory_balance.qty_on_hand at the full key, including qty_class.",
        "GAP §2 C-03 + §2.1 corrected SQL",
    ),
    CheckSpec(
        "C-04",
        "Bin conservation",
        "gate",
        "inventory_balance_bin equals ON_HAND detail truth for bin_id IS NOT NULL at (tenant,item,location,bin,status,ownership,lot,serial); SUM(bin) <= balance ON_HAND qty. Unbinned remainder is reported, not gated.",
        "GAP §2 C-04 / D-06",
    ),
    CheckSpec(
        "C-05",
        "Lot projection",
        "gate",
        "inventory_balance_lot.qty_on_hand equals inventory_balance.qty_on_hand aggregated across BOTH qty_class and serial_id at (tenant,item,location,lot,status,ownership). qty_committed/expiry_date retired in 0040 (commitment is key-level; expiry is read from the lot master).",
        "GAP §2 C-05 / M-08 / W1 0040",
    ),
    CheckSpec(
        "C-06",
        "Commitments",
        "gate",
        "balance.qty_committed = sum(outstanding) over ACTIVE/PARTIALLY_FULFILLED commitments; bounds; status/quantity identity; qty_backordered projection. Over-commit is judged at the stock key against total ON_HAND (aggregate+lot+serial rows) and allowed only with a backordered commitment (COMPLETE mode); over-commit without backorder is gated.",
        "GAP §2 C-06 / D-03",
    ),
    CheckSpec(
        "C-07",
        "Allocations",
        "gate",
        "Per commitment: active allocation sum <= outstanding; qty_backordered = GREATEST(outstanding - active_allocated, 0); terminal commitments have no active allocation; one active allocation per serial; qty > 0.",
        "GAP §2 C-07 / D-03 / G-09 / M-10",
    ),
    CheckSpec(
        "C-08",
        "Serial projections",
        "gate",
        "Serials in scope (history or state<>UNKNOWN): SUM(balance.qty_on_hand) <= 1 and >= 0; latest positioning event (COMMITTED/RELEASED excluded) defines expected state/location/bin/status/ownership; expected state FULFILLED/SCRAPPED/COMMITTED/IN_TRANSIT/AVAILABLE; allocation-state and missing-positioning checks. Reuses p3-ledger serial_c08 helper (M-18).",
        "GAP §2 C-08 / M-18 / p3-ledger 0039_serial_projection_writers + serial_c08.py",
    ),
    CheckSpec(
        "C-09",
        "In-transit",
        "gate",
        "TO line / inventory_in_transit projection / T-10+T-11 ledger legs / IN_TRANSIT balance at the D-02 holder reconcile; no closed/cancelled order with in-transit; qty 0 iff RECEIVED.",
        "GAP §2 C-09 / D-02 (holder interpretation)",
    ),
    CheckSpec(
        "C-10",
        "Cost",
        "gate",
        "D-07 cost store: item_cost qty/value reconcile to cost_ledger_entry facts (COGS_ADJUST/VARIANCE excluded from value); canonical group-average item_cost rows derive avg_cost = value/qty (12 dp); group qty equals ledger qty across group locations (in-transit per configured flag); layer-method layer projection — at qty_on_hand >= 0 remaining layers sum to item_cost qty/value, at qty_on_hand < 0 (underwater negative position) remaining layers must sum to 0 qty and 0 value (never negative or stranded); non-layer cost objects have no open layers; item method/group fallback grain. No group-average mirror store (P4-1/0041).",
        "GAP §2 C-10 / D-07 / D-08 / M-20 / W1 balance value (0040) / P4-1 0041",
    ),
    CheckSpec(
        "C-11",
        "Posting links",
        "gate",
        "POSTED documents carry a real posted transaction; links resolve; source-document links match the family (landed bridge allows VENDOR_BILL/ITEM_RECEIPT); no duplicate posted links; partial unique indexes installed. Transfer orders use stage links (D-09), not a posted_transaction_id.",
        "GAP §2 C-11 / G-01 / R-02",
    ),
    CheckSpec(
        "C-12",
        "Imports",
        "gate",
        "POSTED import row -> real batch-linked T-07 transaction -> linked IMPORT adjustment; batch/row counts and statuses coherent; INVALID rows never under a POSTED batch; non-POSTED rows carry no transaction.",
        "GAP §2 C-12 / D-10 / imports handoff",
    ),
    CheckSpec(
        "C-13",
        "Counts",
        "gate",
        "line.snapshot_qty = latest snapshot for the position; snapshot uom_id/qty_class = ON_HAND; T-20/T-23 lines = approved variance per owned/consigned key; zero-variance POSTED count may have NULL txn.",
        "GAP §2 C-13 / D-05 / D-12 / D-15",
    ),
    CheckSpec(
        "C-14",
        "Orphans",
        "gate",
        "Expected FKs (43 migration-only + C-14/systematic additions + key existing) are installed and validated; no orphan rows for their composite keys.",
        "GAP §2 C-14 / 0035/0037/0038",
    ),
    CheckSpec(
        "C-15",
        "Identity",
        "gate",
        "Document-number duplicates per table (null/blank counts report-only, M-05 backfill pending); canonical ownership (OWNED|CONSIGNED) on position/commitment/projection/document-line rows; qty_class in ON_HAND|IN_TRANSIT and snapshot qty_class=ON_HAND; transaction-line ownership/qty_class sets and no legacy ownership='IN_TRANSIT' alongside qty_class='IN_TRANSIT'; in_transit_ownership EXW|DAP.",
        "GAP §2 C-15 / M-05 / ownership+qty_class enums",
    ),
    CheckSpec(
        "C-16",
        "Partitions",
        "gate",
        "All 6 partitioned parents have exactly one DEFAULT partition, contiguous one-month partitions covering at least the minimum window (costing 24 months 2026-01..2027-12, replenishment demand 24 months 2026-01..2027-12; anchored serial >=6, platform audit/outbox >=4), extensions accepted, zero rows in DEFAULT.",
        "GAP §2 C-16 / D-01 / P4-4a 0043",
    ),
    CheckSpec(
        "C-17",
        "Legal state",
        "gate",
        "Every audited status column is in its explicit allowed set (state machines + writers + DB CHECKs). Known repo extension/declared-only states are allowed. TO line derived states are audited separately. Not a NetSuite parity claim.",
        "GAP §2 C-17 / DECISIONS",
    ),
    CheckSpec(
        "C-18",
        "TO stage links",
        "gate",
        "M-14 stage links resolve to T-10/T-11 source/order/line/qty/legs; exactly one FULFILL link iff qty_fulfilled>0 and one RECEIPT link iff qty_received>0; link line_number/source refs match; header FULFILLED/PARTIALLY_FULFILLED/RECEIVED/PARTIALLY_RECEIVED states agree with fulfilled/received lines. CLOSED does not require a T-10 link.",
        "GAP §2 C-18 / M-14 / D-09 / D-04",
    ),
    CheckSpec(
        "C-19",
        "Manufacturing/WIP",
        "gate",
        "Every POSTED CLOSE wip transaction has a real T-19 value-only transaction (qty 0, residual value, COST_ONLY, source WIP_TRANSACTION/close id) and closes the WO + wip balance to zero; CLOSED WOs carry no residual wip value; WO component commitments/qty_committed reconcile and terminal WOs leave no outstanding commitment; T-15..T-19 + close events are present (target-only events excluded).",
        "GAP §2 C-19 / M-22",
    ),
    CheckSpec(
        "C-20",
        "Fiscal period",
        "gate",
        "Every inventory_transaction has a fiscal_period_id resolving to a period containing its effective transaction_date; is_backdated/backdated_original_date/period_shifted invariants; cost_ledger_entry has a period and period_shifted matching its transaction; cost_variance.fiscal_period_id resolves to a period matching its transaction; POSTED landed_cost has a period matching its transaction; AUTO-YYYY-MM periods have exact month bounds. Non-OPEN period references are report-only (posting-time OPEN cannot be inferred).",
        "GAP §2 C-20 / M-23 / R-06 / AUTO default-period extension / F2 + W1 0040",
    ),
    CheckSpec(
        "C-21",
        "Cost versions",
        "gate",
        "At most one ACTIVE cost_version per tenant (one ACTIVE if any SUPERSEDED exists); ACTIVE/SUPERSEDED versions have activated_at; standard_cost effective windows do not overlap per (item,category); STANDARD_CHANGE cost_revaluation documents are POSTED with cost_version/T-24/line/REVALUE links; standard_cost.revalued event exists per ACTIVE/SUPERSEDED version.",
        "GAP §2 C-21 / M-24",
    ),
)

CHECK_BY_ID: dict[str, CheckSpec] = {spec.id: spec for spec in CHECK_SPECS}

NOT_EVALUATED: tuple[dict[str, str], ...] = ()

# --------------------------------------------------------------------------- C-17 legal-state registry
@dataclass(frozen=True)
class StateRule:
    relation: str
    column: str
    allowed: tuple[str, ...]
    basis: str
    source: str
    extension_states: tuple[str, ...] = ()
    declared_only_states: tuple[str, ...] = ()
    notes: str = ""


ALLOWED_STATES: tuple[StateRule, ...] = (
    # ---- counts -----------------------------------------------------------------------------
    StateRule(
        "counts.count_plan",
        "status",
        ("ACTIVE", "PAUSED", "ARCHIVED"),
        "engine-declared + writer",
        "counts.engine.PLAN_TRANSITIONS / counts.tables.PLAN_STATUSES / ck_count_plan_status",
        notes="Count plan lifecycle.",
    ),
    StateRule(
        "counts.inventory_count",
        "status",
        ("DRAFT", "OPEN", "COUNTING", "PENDING_REVIEW", "APPROVED", "REJECTED", "POSTED", "CANCELLED"),
        "engine-declared + writer",
        "counts.engine.COUNT_TRANSITIONS / counts.tables.COUNT_STATUSES / ck_inventory_count_status",
        extension_states=("CANCELLED",),
        notes="CANCELLED is a repo extension for internal stale-DRAFT cleanup only (D-12); it is not a public NetSuite-like cancel endpoint. Legal, not illegal.",
    ),
    StateRule(
        "counts.inventory_count_line",
        "count_status",
        ("PENDING", "COUNTED", "RECOUNT_REQUIRED", "APPROVED", "REJECTED"),
        "engine-declared + writer",
        "counts.engine.LINE_TRANSITIONS / counts.tables.LINE_STATUSES / ck_inventory_count_line_status",
        declared_only_states=("RECOUNT_REQUIRED", "APPROVED", "REJECTED"),
        notes="The current count service writes COUNTED (PENDING default). RECOUNT_REQUIRED/APPROVED/REJECTED are declared in the state machine/tables but not delivered by current writers: allowed, not illegal.",
    ),
    # ---- inventory ledger documents ---------------------------------------------------------
    StateRule(
        "inventory_ledger.transfer_order",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "FULFILLED", "CLOSED", "CANCELLED"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents writers / ck_to_status (0035)",
        notes="Header status; FULFILLED is set when every line is fulfilled.",
    ),
    StateRule(
        "inventory_ledger.transfer_order",
        "fulfilment_status",
        ("PENDING", "PARTIALLY_FULFILLED", "FULFILLED"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents / ck_to_fulfilment_status (0035)",
        notes="Header-level partiality across different lines is allowed; individual lines are whole-line (D-04).",
    ),
    StateRule(
        "inventory_ledger.transfer_order",
        "receipt_status",
        ("PENDING", "PARTIALLY_RECEIVED", "RECEIVED", "CLOSED"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents / ck_to_receipt_status (0035)",
        notes="Header-level partial receipt across different lines; CLOSED is set by close/cancel transitions.",
    ),
    StateRule(
        "inventory_ledger.inventory_in_transit",
        "status",
        ("IN_TRANSIT", "PARTIALLY_RECEIVED", "RECEIVED"),
        "declared + writer",
        "inventory_ledger.documents T-10/T-11 writers / ck_in_transit_status (0035)",
        declared_only_states=("PARTIALLY_RECEIVED",),
        notes="PARTIALLY_RECEIVED is declared in the CHECK but unreachable under whole-line D-04 processing; it is legal, not illegal.",
    ),
    StateRule(
        "inventory_ledger.inventory_adjustment",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents writers / ck_adj_status (0035)",
    ),
    StateRule(
        "inventory_ledger.inventory_worksheet",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents writers / ck_ws_status (0035)",
    ),
    StateRule(
        "inventory_ledger.inventory_distribution",
        "status",
        ("DRAFT", "APPROVED", "POSTED", "REVERSED"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents writers / ck_dist_status (0035)",
        notes="Distribution has no PENDING_APPROVAL/VOID state in the delivered writer or CHECK.",
    ),
    StateRule(
        "inventory_ledger.import_batch",
        "status",
        ("UPLOADED", "VALIDATING", "VALIDATED", "POSTING", "POSTED", "PARTIAL", "FAILED"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents import writers / ck_import_status",
        notes="PARTIAL is used both for a validation mix (VALID+INVALID, success_count=0) and a posting mix (some POSTED, some not) — both are legal; C-12 checks the count semantics.",
    ),
    StateRule(
        "inventory_ledger.import_batch_row",
        "status",
        ("PENDING", "VALID", "INVALID", "POSTED", "FAILED"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents import writers / ck_import_row_status",
    ),
    StateRule(
        "inventory_ledger.inventory_commitment",
        "status",
        ("ACTIVE", "PARTIALLY_FULFILLED", "FULFILLED", "RELEASED"),
        "writer-delivered + CHECK",
        "inventory_ledger.documents.commitment_status / ck_commitment_status",
        notes="Status is quantity-derived; C-06 checks status/quantity identity.",
    ),
    # ---- costing documents / projections ----------------------------------------------------
    StateRule(
        "costing.item_cost",
        "status",
        ("CURRENT", "PENDING_RECALC", "UNDERWATER"),
        "writer-delivered + CHECK",
        "costing.tables.COST_STATUSES / ck_item_cost_status",
    ),
    StateRule(
        "costing.cost_layer",
        "status",
        ("OPEN", "EXHAUSTED", "REVALUED"),
        "writer-delivered + CHECK",
        "costing.tables.LAYER_STATUSES / ck_layer_status (+ EXHAUSTED iff qty_remaining=0)",
    ),
    StateRule(
        "costing.cost_variance",
        "status",
        ("OPEN", "CLOSED"),
        "writer-delivered + CHECK",
        "costing.tables / ck_variance_status",
    ),
    StateRule(
        "costing.cogs_adjustment",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED"),
        "writer-delivered + CHECK",
        "costing.service transitions / ck_cogs_adjustment_status",
    ),
    StateRule(
        "costing.landed_cost",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
        "writer-delivered + CHECK",
        "costing.service transitions / ck_landed_status",
    ),
    StateRule(
        "costing.cost_version",
        "status",
        ("PLANNED", "ACTIVE", "SUPERSEDED"),
        "writer-delivered + CHECK",
        "costing.service activation (M-24) / ck_cost_version_status",
        notes="Activation atomically supersedes the prior ACTIVE version; one ACTIVE per scope is enforced by the service.",
    ),
    StateRule(
        "costing.cost_rollup_run",
        "status",
        ("QUEUED", "RUNNING", "SUCCEEDED", "FAILED"),
        "writer-delivered + CHECK",
        "costing.tables / ck_rollup_status",
    ),
    StateRule(
        "costing.cost_revaluation",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
        "writer-delivered + CHECK",
        "costing.service transitions / ck_revaluation_status",
    ),
    StateRule(
        "costing.location_costing_group",
        "status",
        ("ACTIVE", "BALANCING", "INACTIVE"),
        "writer-delivered + CHECK",
        "costing.tables.GROUP_STATUSES / ck_group_status",
    ),
    # ---- manufacturing key states (as feasible) ---------------------------------------------
    StateRule(
        "manufacturing.work_order",
        "status",
        ("PLANNED", "FIRM_PLANNED", "RELEASED", "IN_PROCESS", "BUILT", "CLOSED", "CANCELLED", "VOID"),
        "engine-declared + writer + CHECK",
        "manufacturing.state_machines.WORK_ORDER_TRANSITIONS / WO_STATUSES / ck_work_order_status",
        notes="IN_PROCESS -> CLOSED is an M-22 documented deviation for WIP close; all listed states are legal.",
    ),
    StateRule(
        "manufacturing.work_order_line",
        "status",
        ("PLANNED", "RELEASED", "IN_PROCESS", "BUILT", "CLOSED", "CANCELLED"),
        "declared + writer + CHECK",
        "manufacturing.tables.WO_LINE_STATUSES / ck_work_order_line_status",
    ),
    StateRule(
        "manufacturing.work_order_operation",
        "status",
        ("PENDING", "IN_PROGRESS", "COMPLETED", "CANCELLED"),
        "declared + writer + CHECK",
        "manufacturing.tables.OPERATION_STATUSES / ck_work_order_operation_status",
    ),
    StateRule(
        "manufacturing.wip_transaction",
        "status",
        ("DRAFT", "POSTED", "REVERSED", "VOID"),
        "engine-declared + writer + CHECK",
        "manufacturing.state_machines.WIP_TRANSITIONS / WIP_STATUSES / ck_wip_transaction_status",
    ),
    StateRule(
        "manufacturing.assembly_build",
        "status",
        ("DRAFT", "POSTED", "REVERSED", "VOID"),
        "engine-declared + writer + CHECK",
        "manufacturing.state_machines.BUILD_TRANSITIONS / BUILD_STATUSES / ck_assembly_build_status",
    ),
    StateRule(
        "manufacturing.assembly_unbuild",
        "status",
        ("DRAFT", "POSTED", "REVERSED", "VOID"),
        "engine-declared + writer + CHECK",
        "manufacturing.state_machines.UNBUILD_TRANSITIONS / BUILD_STATUSES / ck_assembly_unbuild_status",
    ),
    StateRule(
        "manufacturing.outsourced_operation",
        "status",
        ("PLANNED", "ORDERED", "IN_PROCESS", "RECEIVED", "CLOSED", "CANCELLED"),
        "engine-declared + writer + CHECK",
        "manufacturing.state_machines.OUTSOURCED_TRANSITIONS / OUTSOURCED_STATUSES",
    ),
    StateRule(
        "manufacturing.eco",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "IMPLEMENTED", "CANCELLED"),
        "engine-declared + writer + CHECK",
        "manufacturing.state_machines.ECO_TRANSITIONS / ECO_STATUSES",
    ),
    StateRule(
        "manufacturing.eco_line",
        "status",
        ("PROPOSED", "APPROVED", "REJECTED", "APPLIED"),
        "declared + writer + CHECK",
        "manufacturing.tables.ECO_LINE_STATUSES / ck_eco_line_status",
    ),
    StateRule(
        "manufacturing.scheduling_run",
        "status",
        ("QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"),
        "engine-declared + writer + CHECK",
        "manufacturing.state_machines.SCHEDULING_RUN_TRANSITIONS / SCHEDULING_RUN_STATUSES",
    ),
    StateRule(
        "manufacturing.work_order_wip_balance",
        "status",
        ("OPEN", "CLOSED", "BALANCING"),
        "declared + writer + CHECK",
        "manufacturing.tables.WIP_BALANCE_STATUSES / ck_work_order_wip_balance_status",
    ),
    # ---- consigned transfer document --------------------------------------------------------
    StateRule(
        "consigned.consignment_ownership_transfer",
        "status",
        ("DRAFT", "PENDING_APPROVAL", "APPROVED", "POSTED", "REVERSED", "VOID"),
        "writer-delivered + CHECK",
        "consigned.service transitions / ck_consignment_transfer_status",
    ),
)

STATE_RULE_BY_KEY: dict[tuple[str, str], StateRule] = {(rule.relation, rule.column): rule for rule in ALLOWED_STATES}

#: Derived `transfer_order_line` lifecycle states reachable from the delivered close/cancel/fulfil/
#: receipt writers (there is no `status` column). This is a writer-derived audit, not a CHECK.
TRANSFER_LINE_DERIVED_STATES: tuple[str, ...] = (
    "OPEN",
    "IN_TRANSIT",
    "RECEIVED_OPEN",
    "RECEIVED_CLOSED",
    "SHORT_CLOSED",
    "CANCELLED_DRAFT",
)


def classify_transfer_line_state(
    qty_requested: Any,
    qty_fulfilled: Any,
    qty_received: Any,
    qty_closed: Any,
    is_closed: Any,
) -> str | None:
    """Classify a TO line from its quantities using the delivered writer semantics.

    Returns one of :data:`TRANSFER_LINE_DERIVED_STATES` or ``None`` when the combination is not
    reachable from the delivered writers. ``CANCELLED_DRAFT`` is the known extension for an
    unapproved order cancelled before start (``is_closed`` set true without any qty movement).
    """
    requested = Decimal(str(qty_requested))
    fulfilled = Decimal(str(qty_fulfilled))
    received = Decimal(str(qty_received))
    closed = Decimal(str(qty_closed))
    closed_flag = bool(is_closed)
    if requested <= 0 or fulfilled < 0 or received < 0 or closed < 0:
        return None
    if received > fulfilled or closed > requested - fulfilled or fulfilled - received < 0:
        return None
    # Untouched / draft-cancelled line: no fulfilment, no receipt, no short-close quantity.
    if fulfilled == 0 and received == 0 and closed == 0:
        return "CANCELLED_DRAFT" if closed_flag else "OPEN"
    # Whole-line fulfilled (D-04): exact requested quantity, nothing received yet -> in transit.
    if fulfilled == requested and received == 0 and closed == 0:
        return None if closed_flag else "IN_TRANSIT"
    # Whole-line received: fulfilled and received exactly; close may follow receipt (qty_closed=0).
    if fulfilled == requested and received == requested and closed == 0:
        return "RECEIVED_CLOSED" if closed_flag else "RECEIVED_OPEN"
    # Unfulfilled line short-closed / cancelled after approval: qty_closed == requested.
    if fulfilled == 0 and received == 0 and closed == requested:
        return "SHORT_CLOSED" if closed_flag else None
    return None


def canonical_check_id(raw: str) -> str:
    """Normalise user input like ``c-4`` / ``4`` / ``C-02A`` to a registry id (or raise ValueError)."""
    text = (raw or "").strip().upper().replace("_", "-")
    if text.startswith("C-"):
        text = text[2:]
    elif text.startswith("C") and text[1:].isdigit():
        text = text[1:]
    match = re.fullmatch(r"(\d{1,2})([A-Z]?)", text)
    if match is None:
        raise ValueError(f"unknown check id {raw!r}")
    number = int(match.group(1))
    suffix = match.group(2).lower()
    candidate = f"C-{number:02d}{suffix}"
    if candidate not in CHECK_BY_ID:
        raise ValueError(f"unknown check id {raw!r} (normalised to {candidate})")
    return candidate


def select_check_ids(
    checks: Sequence[str] | None, exclude: Sequence[str] | None, kind: str | None = None
) -> list[str]:
    """Resolve `--checks` / `--exclude` / `--kind` filters to ordered registry ids."""
    selected = [spec.id for spec in CHECK_SPECS]
    if checks:
        wanted: list[str] = []
        for raw in checks:
            for part in raw.split(","):
                if part.strip():
                    cid = canonical_check_id(part)
                    if cid not in wanted:
                        wanted.append(cid)
        selected = [cid for cid in selected if cid in wanted]
    if exclude:
        excluded = set()
        for raw in exclude:
            for part in raw.split(","):
                if part.strip():
                    excluded.add(canonical_check_id(part))
        selected = [cid for cid in selected if cid not in excluded]
    if kind:
        selected = [cid for cid in selected if CHECK_BY_ID[cid].kind == kind]
    return selected


# --------------------------------------------------------------------------- DB helpers
async def _rows(conn: Any, sql: str, *args: Any) -> list[Mapping[str, Any]]:
    assert_read_only_sql(sql)
    return list(await conn.fetch(sql, *args))


async def _row(conn: Any, sql: str, *args: Any) -> Mapping[str, Any] | None:
    assert_read_only_sql(sql)
    return await conn.fetchrow(sql, *args)


#: ``$1`` is always the optional tenant UUID (``NULL`` = all tenants).
TENANT_PARAM = "$1::uuid"


def _tenant(alias: str) -> str:
    return f"({TENANT_PARAM} IS NULL OR {alias}.tenant_id = {TENANT_PARAM})"


def _sample_limit(value: int) -> int:
    return max(0, min(int(value), 100))


async def _samples(
    conn: Any, sql: str, *, tenant: Any, limit: int, extra: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    rows = await _rows(conn, sql, tenant, limit, *extra)
    return [_record(row) for row in rows]


# --------------------------------------------------------------------------- C-01
async def check_c01(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    count_sql = """
        WITH line_sums AS (
            SELECT tenant_id, inventory_transaction_id,
                   COALESCE(SUM(qty_base), 0) AS qty, COALESCE(SUM(value_base), 0) AS value
              FROM inventory_ledger.inventory_transaction_line
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, inventory_transaction_id
        )
        SELECT count(*) AS violations,
               count(*) FILTER (WHERE t.total_qty_base IS DISTINCT FROM COALESCE(ls.qty, 0)) AS qty_mismatches,
               count(*) FILTER (WHERE t.total_value_base IS DISTINCT FROM COALESCE(ls.value, 0)) AS value_mismatches
          FROM inventory_ledger.inventory_transaction t
          LEFT JOIN line_sums ls
            ON ls.tenant_id = t.tenant_id AND ls.inventory_transaction_id = t.id
         WHERE ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND (t.total_qty_base IS DISTINCT FROM COALESCE(ls.qty, 0)
                OR t.total_value_base IS DISTINCT FROM COALESCE(ls.value, 0))
    """
    sample_sql = """
        WITH line_sums AS (
            SELECT tenant_id, inventory_transaction_id,
                   COALESCE(SUM(qty_base), 0) AS qty, COALESCE(SUM(value_base), 0) AS value
              FROM inventory_ledger.inventory_transaction_line
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, inventory_transaction_id
        )
        SELECT t.tenant_id, t.id AS transaction_id, t.ledger_sequence, t.transaction_type,
               t.total_qty_base, COALESCE(ls.qty, 0) AS line_qty_sum,
               t.total_value_base, COALESCE(ls.value, 0) AS line_value_sum
          FROM inventory_ledger.inventory_transaction t
          LEFT JOIN line_sums ls
            ON ls.tenant_id = t.tenant_id AND ls.inventory_transaction_id = t.id
         WHERE ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND (t.total_qty_base IS DISTINCT FROM COALESCE(ls.qty, 0)
                OR t.total_value_base IS DISTINCT FROM COALESCE(ls.value, 0))
         ORDER BY t.tenant_id, t.ledger_sequence, t.id
         LIMIT $2
    """
    row = await _row(conn, count_sql, tenant)
    assert row is not None
    violations = int(row["violations"])
    return {
        "components": [
            {
                "name": "header_totals",
                "gating": True,
                "violations": violations,
                "metrics": {
                    "qty_mismatches": int(row["qty_mismatches"]),
                    "value_mismatches": int(row["value_mismatches"]),
                },
                "samples": await _samples(conn, sample_sql, tenant=tenant, limit=sample_limit),
                "note": "null-safe comparison of header totals to line sums; a zero-total header with no lines passes.",
            }
        ]
    }


# --------------------------------------------------------------------------- C-02a / C-02b
async def check_c02a(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    count_sql = """
        WITH detail_sums AS (
            SELECT tenant_id, inventory_transaction_line_id,
                   COUNT(*) AS detail_rows, COALESCE(SUM(qty_base), 0) AS detail_qty
              FROM inventory_ledger.inventory_transaction_detail
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, inventory_transaction_line_id
        )
        SELECT count(*) AS violations,
               count(*) FILTER (WHERE ds.detail_rows IS NULL) AS lines_without_any_detail,
               count(*) FILTER (WHERE ds.detail_rows IS NOT NULL AND ds.detail_qty IS DISTINCT FROM l.qty_base) AS qty_mismatch_lines
          FROM inventory_ledger.inventory_transaction_line l
          LEFT JOIN detail_sums ds
            ON ds.tenant_id = l.tenant_id AND ds.inventory_transaction_line_id = l.id
         WHERE l.qty_base <> 0
           AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
           AND (ds.detail_rows IS NULL OR ds.detail_qty IS DISTINCT FROM l.qty_base)
    """
    sample_sql = """
        WITH detail_sums AS (
            SELECT tenant_id, inventory_transaction_line_id,
                   COUNT(*) AS detail_rows, COALESCE(SUM(qty_base), 0) AS detail_qty
              FROM inventory_ledger.inventory_transaction_detail
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, inventory_transaction_line_id
        )
        SELECT l.tenant_id, l.id AS line_id, l.inventory_transaction_id, l.line_number,
               l.item_id, l.qty_base, ds.detail_rows, ds.detail_qty
          FROM inventory_ledger.inventory_transaction_line l
          LEFT JOIN detail_sums ds
            ON ds.tenant_id = l.tenant_id AND ds.inventory_transaction_line_id = l.id
         WHERE l.qty_base <> 0
           AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
           AND (ds.detail_rows IS NULL OR ds.detail_qty IS DISTINCT FROM l.qty_base)
         ORDER BY l.tenant_id, l.inventory_transaction_id, l.line_number, l.id
         LIMIT $2
    """
    row = await _row(conn, count_sql, tenant)
    assert row is not None
    violations = int(row["violations"] or 0)
    return {
        "components": [
            {
                "name": "physical_line_detail_sum",
                "gating": True,
                "violations": violations,
                "metrics": {
                    "lines_without_any_detail": int(row["lines_without_any_detail"]),
                    "qty_mismatch_lines": int(row["qty_mismatch_lines"]),
                    "physical_lines_flagged": violations,
                },
                "samples": await _samples(conn, sample_sql, tenant=tenant, limit=sample_limit),
                "note": "physical lines only (line.qty_base <> 0); value-only lines are excluded; lines with no detail row are a separately counted exception, not a silent pass.",
            }
        ]
    }


DEFAULT_C02B_LEGACY_CUTOFF = "2026-12-24T00:00:00+00:00"


def c02b_legacy_cutoff() -> datetime:
    """Allocation cutover used to exempt documented legacy all-zero detail rows from C-02b.

    Rows created before the detail-value allocation change (cutover) may legitimately have
    ``detail.value_base = 0`` on a value-bearing line and cannot be backfilled (append-only detail
    table). New rows must allocate. Override with ``PHASE3_C02B_LEGACY_CUTOFF`` (ISO-8601, UTC) when
    the deployment cutover differs from the repo change date.
    """
    raw = os.environ.get("PHASE3_C02B_LEGACY_CUTOFF", DEFAULT_C02B_LEGACY_CUTOFF).strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolError(f"PHASE3_C02B_LEGACY_CUTOFF is not a valid ISO-8601 timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


async def check_c02b(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    """Gate new-row detail value allocation; report legacy all-zero rows as a documented exception.

    Physical value-bearing lines must have ``SUM(detail.value_base) = line.value_base``. The only
    exempt shape is the pre-allocation legacy row: transaction created before the cutover, at least
    one detail row, and every detail value is zero. That shape is reported (not gated); any other
    mismatch (new row with zero/partial/wrong allocation, line without details) fails C-02b.
    Value-only lines (qty_base = 0) are excluded (their value stays on the line).
    """
    cutoff = c02b_legacy_cutoff()
    base_cte = """
        WITH detail_values AS (
            SELECT tenant_id, inventory_transaction_line_id,
                   COUNT(*) AS detail_rows,
                   COUNT(*) FILTER (WHERE value_base <> 0) AS nonzero_detail_rows,
                   COALESCE(SUM(value_base), 0) AS detail_value
              FROM inventory_ledger.inventory_transaction_detail
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, inventory_transaction_line_id
        ),
        mismatches AS (
            SELECT l.tenant_id, l.id AS line_id, l.inventory_transaction_id, l.qty_base,
                   l.value_base, COALESCE(dv.detail_rows, 0) AS detail_rows,
                   COALESCE(dv.nonzero_detail_rows, 0) AS nonzero_detail_rows,
                   COALESCE(dv.detail_value, 0) AS detail_value,
                   t.created_at AS transaction_created_at,
                   (COALESCE(dv.detail_rows, 0) > 0
                    AND COALESCE(dv.nonzero_detail_rows, 0) = 0
                    AND t.created_at < $2::timestamptz) AS legacy_zero
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = l.tenant_id AND t.id = l.inventory_transaction_id
              LEFT JOIN detail_values dv
                ON dv.tenant_id = l.tenant_id AND dv.inventory_transaction_line_id = l.id
             WHERE l.qty_base <> 0
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
               AND COALESCE(dv.detail_value, 0) IS DISTINCT FROM l.value_base
        )
    """
    count_sql = base_cte + """
        SELECT count(*) FILTER (WHERE NOT legacy_zero) AS new_row_violations,
               count(*) FILTER (WHERE legacy_zero) AS legacy_zero_rows,
               COALESCE(SUM(value_base - detail_value) FILTER (WHERE NOT legacy_zero), 0) AS new_value_gap,
               COALESCE(SUM(value_base - detail_value) FILTER (WHERE legacy_zero), 0) AS legacy_zero_value_gap,
               count(*) AS mismatch_rows
          FROM mismatches
    """
    new_sample_sql = base_cte + """
        SELECT tenant_id, line_id, inventory_transaction_id, qty_base, value_base, detail_rows,
               nonzero_detail_rows, detail_value, transaction_created_at
          FROM mismatches
         WHERE NOT legacy_zero
         ORDER BY tenant_id, inventory_transaction_id, line_id
         LIMIT $3
    """
    legacy_sample_sql = base_cte + """
        SELECT tenant_id, line_id, inventory_transaction_id, qty_base, value_base, detail_rows,
               nonzero_detail_rows, detail_value, transaction_created_at
          FROM mismatches
         WHERE legacy_zero
         ORDER BY tenant_id, inventory_transaction_id, line_id
         LIMIT $3
    """
    row = await _row(conn, count_sql, tenant, cutoff)
    assert row is not None
    new_samples = (
        [_record(item) for item in await _rows(conn, new_sample_sql, tenant, cutoff, _sample_limit(sample_limit))]
        if sample_limit > 0
        else []
    )
    legacy_samples = (
        [_record(item) for item in await _rows(conn, legacy_sample_sql, tenant, cutoff, _sample_limit(sample_limit))]
        if sample_limit > 0
        else []
    )
    return {
        "components": [
            {
                "name": "new_row_detail_value_allocation",
                "gating": True,
                "violations": int(row["new_row_violations"]),
                "metrics": {
                    "new_row_violations": int(row["new_row_violations"]),
                    "new_value_gap": _jsonable(row["new_value_gap"]),
                    "legacy_cutoff": cutoff.isoformat(),
                },
                "samples": new_samples,
                "note": "GATE for new rows: physical value-bearing lines created at/after the allocation cutover must have SUM(detail.value_base) = line.value_base (exact, residual on last detail). A new all-zero allocation or a line with no details fails.",
            },
            {
                "name": "legacy_zero_detail_exception",
                "gating": False,
                "violations": int(row["legacy_zero_rows"]),
                "metrics": {
                    "legacy_zero_rows": int(row["legacy_zero_rows"]),
                    "legacy_zero_value_gap": _jsonable(row["legacy_zero_value_gap"]),
                    "legacy_cutoff": cutoff.isoformat(),
                },
                "samples": legacy_samples,
                "note": "REPORT ONLY (legacy zeros exception): transaction created BEFORE the allocation cutover with all detail values zero cannot be backfilled (append-only detail table) and is not gated. Set PHASE3_C02B_LEGACY_CUTOFF to the actual deployment cutover; on a fresh rebuild this count should be 0.",
            },
        ],
        "notes": "C-02b is now a gate for new rows; legacy all-zero detail rows are a reported exception (cutover via PHASE3_C02B_LEGACY_CUTOFF, default 2026-12-24T00:00:00Z). Value-only lines (qty_base=0) are excluded.",
    }


# --------------------------------------------------------------------------- C-03 / C-04 / C-05
async def check_c03(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    count_sql = """
        WITH truth AS (
            SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                   l.qty_class, d.lot_id, d.serial_id, SUM(d.qty_base) AS qty
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction_detail d
                ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
             WHERE l.qty_base <> 0
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                      l.qty_class, d.lot_id, d.serial_id
        )
        SELECT count(*) FILTER (WHERE b.id IS NULL) AS missing_balances,
               count(*) FILTER (WHERE b.id IS NOT NULL) AS mismatched_balances,
               count(*) AS violations
          FROM inventory_ledger.inventory_balance b
          FULL JOIN truth t
            ON t.tenant_id = b.tenant_id AND t.item_id = b.item_id
           AND t.location_id = b.location_id AND t.inventory_status_id = b.inventory_status_id
           AND t.ownership = b.ownership AND t.qty_class = b.qty_class
           AND t.lot_id IS NOT DISTINCT FROM b.lot_id
           AND t.serial_id IS NOT DISTINCT FROM b.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, t.tenant_id) = $1::uuid)
           AND ((b.id IS NULL AND COALESCE(t.qty, 0) <> 0)
                OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(t.qty, 0)))
    """
    sample_sql = """
        WITH truth AS (
            SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                   l.qty_class, d.lot_id, d.serial_id, SUM(d.qty_base) AS qty
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction_detail d
                ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
             WHERE l.qty_base <> 0
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                      l.qty_class, d.lot_id, d.serial_id
        )
        SELECT COALESCE(b.tenant_id, t.tenant_id) AS tenant_id,
               b.id AS balance_id, COALESCE(b.item_id, t.item_id) AS item_id,
               COALESCE(b.location_id, t.location_id) AS location_id,
               COALESCE(b.inventory_status_id, t.inventory_status_id) AS inventory_status_id,
               COALESCE(b.ownership, t.ownership) AS ownership,
               COALESCE(b.qty_class, t.qty_class) AS qty_class,
               COALESCE(b.lot_id, t.lot_id) AS lot_id,
               COALESCE(b.serial_id, t.serial_id) AS serial_id,
               b.qty_on_hand, COALESCE(t.qty, 0) AS detail_qty
          FROM inventory_ledger.inventory_balance b
          FULL JOIN truth t
            ON t.tenant_id = b.tenant_id AND t.item_id = b.item_id
           AND t.location_id = b.location_id AND t.inventory_status_id = b.inventory_status_id
           AND t.ownership = b.ownership AND t.qty_class = b.qty_class
           AND t.lot_id IS NOT DISTINCT FROM b.lot_id
           AND t.serial_id IS NOT DISTINCT FROM b.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, t.tenant_id) = $1::uuid)
           AND ((b.id IS NULL AND COALESCE(t.qty, 0) <> 0)
                OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(t.qty, 0)))
         ORDER BY 1, 2 NULLS LAST, 3, 4, 5, 6, 7, 8
         LIMIT $2
    """
    row = await _row(conn, count_sql, tenant)
    assert row is not None
    return {
        "components": [
            {
                "name": "detail_truth_vs_balance",
                "gating": True,
                "violations": int(row["violations"]),
                "metrics": {
                    "missing_balances": int(row["missing_balances"]),
                    "mismatched_balances": int(row["mismatched_balances"]),
                },
                "samples": await _samples(conn, sample_sql, tenant=tenant, limit=sample_limit),
                "note": "truth = SUM(detail.qty_base) at line.qty_class and detail status/ownership/lot/serial; physical lines only; qty_class includes IN_TRANSIT; null-safe FULL JOIN key.",
            }
        ]
    }


async def check_c04(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    bin_count_sql = """
        WITH truth AS (
            SELECT l.tenant_id, l.item_id, l.location_id, d.bin_id, d.inventory_status_id,
                   d.ownership, d.lot_id, d.serial_id, SUM(d.qty_base) AS qty
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction_detail d
                ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
             WHERE l.qty_base <> 0 AND l.qty_class = 'ON_HAND' AND d.bin_id IS NOT NULL
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.item_id, l.location_id, d.bin_id, d.inventory_status_id,
                      d.ownership, d.lot_id, d.serial_id
        )
        SELECT count(*) FILTER (WHERE b.id IS NULL) AS missing_bin_rows,
               count(*) FILTER (WHERE b.id IS NOT NULL) AS mismatched_bin_rows,
               count(*) AS violations
          FROM inventory_ledger.inventory_balance_bin b
          FULL JOIN truth t
            ON t.tenant_id = b.tenant_id AND t.item_id = b.item_id
           AND t.location_id = b.location_id AND t.bin_id = b.bin_id
           AND t.inventory_status_id = b.inventory_status_id AND t.ownership = b.ownership
           AND t.lot_id IS NOT DISTINCT FROM b.lot_id
           AND t.serial_id IS NOT DISTINCT FROM b.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, t.tenant_id) = $1::uuid)
           AND ((b.id IS NULL AND COALESCE(t.qty, 0) <> 0)
                OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(t.qty, 0)))
    """
    bin_sample_sql = """
        WITH truth AS (
            SELECT l.tenant_id, l.item_id, l.location_id, d.bin_id, d.inventory_status_id,
                   d.ownership, d.lot_id, d.serial_id, SUM(d.qty_base) AS qty
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction_detail d
                ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
             WHERE l.qty_base <> 0 AND l.qty_class = 'ON_HAND' AND d.bin_id IS NOT NULL
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.item_id, l.location_id, d.bin_id, d.inventory_status_id,
                      d.ownership, d.lot_id, d.serial_id
        )
        SELECT COALESCE(b.tenant_id, t.tenant_id) AS tenant_id,
               b.id AS bin_row_id, COALESCE(b.item_id, t.item_id) AS item_id,
               COALESCE(b.location_id, t.location_id) AS location_id,
               COALESCE(b.bin_id, t.bin_id) AS bin_id,
               COALESCE(b.inventory_status_id, t.inventory_status_id) AS inventory_status_id,
               COALESCE(b.ownership, t.ownership) AS ownership,
               COALESCE(b.lot_id, t.lot_id) AS lot_id,
               COALESCE(b.serial_id, t.serial_id) AS serial_id,
               b.qty_on_hand, COALESCE(t.qty, 0) AS detail_qty
          FROM inventory_ledger.inventory_balance_bin b
          FULL JOIN truth t
            ON t.tenant_id = b.tenant_id AND t.item_id = b.item_id
           AND t.location_id = b.location_id AND t.bin_id = b.bin_id
           AND t.inventory_status_id = b.inventory_status_id AND t.ownership = b.ownership
           AND t.lot_id IS NOT DISTINCT FROM b.lot_id
           AND t.serial_id IS NOT DISTINCT FROM b.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, t.tenant_id) = $1::uuid)
           AND ((b.id IS NULL AND COALESCE(t.qty, 0) <> 0)
                OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(t.qty, 0)))
         ORDER BY 1, 2 NULLS LAST, 3, 4, 5, 6, 7, 8, 9
         LIMIT $2
    """
    bound_sql = """
        WITH bin_sums AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id,
                   SUM(qty_on_hand) AS bin_qty, COUNT(*) AS bin_rows
              FROM inventory_ledger.inventory_balance_bin
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id
        ),
        bal AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id,
                   qty_on_hand
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'ON_HAND'
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
        )
        SELECT count(*) AS violations,
               COALESCE(SUM(GREATEST(bs.bin_qty - COALESCE(b.qty_on_hand, 0), 0)), 0) AS excess_qty
          FROM bin_sums bs
          LEFT JOIN bal b
            ON b.tenant_id = bs.tenant_id AND b.item_id = bs.item_id
           AND b.location_id = bs.location_id AND b.inventory_status_id = bs.inventory_status_id
           AND b.ownership = bs.ownership
           AND b.lot_id IS NOT DISTINCT FROM bs.lot_id
           AND b.serial_id IS NOT DISTINCT FROM bs.serial_id
         WHERE ($1::uuid IS NULL OR bs.tenant_id = $1::uuid)
           AND bs.bin_qty > COALESCE(b.qty_on_hand, 0)
    """
    bound_sample_sql = """
        WITH bin_sums AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id,
                   SUM(qty_on_hand) AS bin_qty, COUNT(*) AS bin_rows
              FROM inventory_ledger.inventory_balance_bin
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id
        ),
        bal AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id,
                   qty_on_hand
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'ON_HAND'
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
        )
        SELECT bs.tenant_id, bs.item_id, bs.location_id, bs.inventory_status_id, bs.ownership,
               bs.lot_id, bs.serial_id, bs.bin_qty, COALESCE(b.qty_on_hand, 0) AS balance_qty_on_hand
          FROM bin_sums bs
          LEFT JOIN bal b
            ON b.tenant_id = bs.tenant_id AND b.item_id = bs.item_id
           AND b.location_id = bs.location_id AND b.inventory_status_id = bs.inventory_status_id
           AND b.ownership = bs.ownership
           AND b.lot_id IS NOT DISTINCT FROM bs.lot_id
           AND b.serial_id IS NOT DISTINCT FROM bs.serial_id
         WHERE ($1::uuid IS NULL OR bs.tenant_id = $1::uuid)
           AND bs.bin_qty > COALESCE(b.qty_on_hand, 0)
         ORDER BY 1, 2, 3, 4, 5, 6 NULLS LAST, 7 NULLS LAST
         LIMIT $2
    """
    unbinned_sql = """
        WITH bin_sums AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id,
                   SUM(qty_on_hand) AS bin_qty
              FROM inventory_ledger.inventory_balance_bin
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id
        ),
        unbinned AS (
            SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                   d.lot_id, d.serial_id, SUM(d.qty_base) AS qty
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction_detail d
                ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
             WHERE l.qty_base <> 0 AND l.qty_class = 'ON_HAND' AND d.bin_id IS NULL
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                      d.lot_id, d.serial_id
        ),
        bal AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id,
                   qty_on_hand
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'ON_HAND'
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
        ),
        keys AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id FROM bal
            UNION
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership, lot_id, serial_id FROM unbinned
        )
        SELECT count(*) FILTER (
                   WHERE (COALESCE(b.qty_on_hand, 0) - COALESCE(bs.bin_qty, 0))
                         IS DISTINCT FROM COALESCE(u.qty, 0)
               ) AS mismatch_keys,
               COALESCE(SUM(COALESCE(b.qty_on_hand, 0)), 0) AS on_hand_balance_qty,
               COALESCE(SUM(COALESCE(bs.bin_qty, 0)), 0) AS binned_qty,
               COALESCE(SUM(COALESCE(u.qty, 0)), 0) AS unbinned_detail_qty
          FROM keys k
          LEFT JOIN bal b
            ON b.tenant_id = k.tenant_id AND b.item_id = k.item_id
           AND b.location_id = k.location_id AND b.inventory_status_id = k.inventory_status_id
           AND b.ownership = k.ownership
           AND b.lot_id IS NOT DISTINCT FROM k.lot_id AND b.serial_id IS NOT DISTINCT FROM k.serial_id
          LEFT JOIN bin_sums bs
            ON bs.tenant_id = k.tenant_id AND bs.item_id = k.item_id
           AND bs.location_id = k.location_id AND bs.inventory_status_id = k.inventory_status_id
           AND bs.ownership = k.ownership
           AND bs.lot_id IS NOT DISTINCT FROM k.lot_id AND bs.serial_id IS NOT DISTINCT FROM k.serial_id
          LEFT JOIN unbinned u
            ON u.tenant_id = k.tenant_id AND u.item_id = k.item_id
           AND u.location_id = k.location_id AND u.inventory_status_id = k.inventory_status_id
           AND u.ownership = k.ownership
           AND u.lot_id IS NOT DISTINCT FROM k.lot_id AND u.serial_id IS NOT DISTINCT FROM k.serial_id
         WHERE ($1::uuid IS NULL OR k.tenant_id = $1::uuid)
    """
    transit_bin_sql = """
        SELECT count(*) AS in_transit_binned_details_excluded
          FROM inventory_ledger.inventory_transaction_line l
          JOIN inventory_ledger.inventory_transaction_detail d
            ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
         WHERE l.qty_base <> 0 AND l.qty_class = 'IN_TRANSIT' AND d.bin_id IS NOT NULL
           AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
    """
    bin_row = await _row(conn, bin_count_sql, tenant)
    assert bin_row is not None
    bound_row = await _row(conn, bound_sql, tenant)
    assert bound_row is not None
    unbinned_row = await _row(conn, unbinned_sql, tenant)
    assert unbinned_row is not None
    transit_row = await _row(conn, transit_bin_sql, tenant)
    assert transit_row is not None
    bin_component = {
        "name": "bin_vs_detail",
        "gating": True,
        "violations": int(bin_row["violations"]),
        "metrics": {
            "missing_bin_rows": int(bin_row["missing_bin_rows"]),
            "mismatched_bin_rows": int(bin_row["mismatched_bin_rows"]),
            "in_transit_binned_details_excluded": int(transit_row["in_transit_binned_details_excluded"]),
        },
        "samples": await _samples(conn, bin_sample_sql, tenant=tenant, limit=sample_limit),
        "note": "ON_HAND detail truth only (bin_id IS NOT NULL); IN_TRANSIT details never create bin rows and are excluded; null-safe FULL JOIN at (tenant,item,location,bin,status,ownership,lot,serial).",
    }
    bound_component = {
        "name": "sum_bin_le_balance_on_hand",
        "gating": True,
        "violations": int(bound_row["violations"]),
        "metrics": {
            "excess_qty": _jsonable(bound_row["excess_qty"]),
        },
        "samples": await _samples(conn, bound_sample_sql, tenant=tenant, limit=sample_limit),
        "note": "SUM(inventory_balance_bin.qty_on_hand) at (tenant,item,location,status,ownership,lot,serial) must be <= inventory_balance.qty_on_hand for qty_class='ON_HAND'.",
    }
    unbinned_component = {
        "name": "unbinned_remainder",
        "gating": False,
        "violations": int(unbinned_row["mismatch_keys"]),
        "metrics": {
            "mismatch_keys": int(unbinned_row["mismatch_keys"]),
            "on_hand_balance_qty": _jsonable(unbinned_row["on_hand_balance_qty"]),
            "binned_qty": _jsonable(unbinned_row["binned_qty"]),
            "unbinned_detail_qty": _jsonable(unbinned_row["unbinned_detail_qty"]),
            "bin_required_on_txn_enforced": False,
        },
        "samples": [],
        "note": "REPORT ONLY: unbinned remainder = ON_HAND detail sum with bin_id IS NULL; compared to balance.qty_on_hand - SUM(bin) for visibility. bin_required_on_txn is not enforced today, so this is not a gate; a mismatch here does not fail C-04.",
    }
    return {"components": [bin_component, bound_component, unbinned_component]}


async def check_c05(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    count_sql = """
        WITH truth AS (
            SELECT tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership,
                   SUM(qty_on_hand) AS qty
              FROM inventory_ledger.inventory_balance
             WHERE lot_id IS NOT NULL
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership
        )
        SELECT count(*) FILTER (WHERE l.id IS NULL) AS missing_lot_rows,
               count(*) FILTER (WHERE l.id IS NOT NULL) AS mismatched_lot_rows,
               count(*) AS violations
          FROM inventory_ledger.inventory_balance_lot l
          FULL JOIN truth t
            ON t.tenant_id = l.tenant_id AND t.item_id = l.item_id
           AND t.location_id = l.location_id AND t.lot_id = l.lot_id
           AND t.inventory_status_id = l.inventory_status_id AND t.ownership = l.ownership
         WHERE ($1::uuid IS NULL OR COALESCE(l.tenant_id, t.tenant_id) = $1::uuid)
           AND ((l.id IS NULL AND COALESCE(t.qty, 0) <> 0)
                OR (l.id IS NOT NULL AND l.qty_on_hand IS DISTINCT FROM COALESCE(t.qty, 0)))
    """
    sample_sql = """
        WITH truth AS (
            SELECT tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership,
                   SUM(qty_on_hand) AS qty
              FROM inventory_ledger.inventory_balance
             WHERE lot_id IS NOT NULL
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership
        )
        SELECT COALESCE(l.tenant_id, t.tenant_id) AS tenant_id, l.id AS lot_balance_id,
               COALESCE(l.item_id, t.item_id) AS item_id, COALESCE(l.location_id, t.location_id) AS location_id,
               COALESCE(l.lot_id, t.lot_id) AS lot_id,
               COALESCE(l.inventory_status_id, t.inventory_status_id) AS inventory_status_id,
               COALESCE(l.ownership, t.ownership) AS ownership,
               l.qty_on_hand, COALESCE(t.qty, 0) AS balance_aggregate_qty
          FROM inventory_ledger.inventory_balance_lot l
          FULL JOIN truth t
            ON t.tenant_id = l.tenant_id AND t.item_id = l.item_id
           AND t.location_id = l.location_id AND t.lot_id = l.lot_id
           AND t.inventory_status_id = l.inventory_status_id AND t.ownership = l.ownership
         WHERE ($1::uuid IS NULL OR COALESCE(l.tenant_id, t.tenant_id) = $1::uuid)
           AND ((l.id IS NULL AND COALESCE(t.qty, 0) <> 0)
                OR (l.id IS NOT NULL AND l.qty_on_hand IS DISTINCT FROM COALESCE(t.qty, 0)))
         ORDER BY 1, 2 NULLS LAST, 3, 4, 5, 6, 7
         LIMIT $2
    """
    metrics_sql = """
        SELECT
            (SELECT count(*) FROM inventory_ledger.inventory_balance
              WHERE lot_id IS NOT NULL AND qty_class = 'IN_TRANSIT'
                AND ($1::uuid IS NULL OR tenant_id = $1::uuid)) AS in_transit_lot_balance_rows,
            (SELECT count(*) FROM inventory_ledger.inventory_balance
              WHERE lot_id IS NOT NULL AND serial_id IS NOT NULL
                AND ($1::uuid IS NULL OR tenant_id = $1::uuid)) AS serial_lot_balance_rows,
            (SELECT count(*) FROM inventory_ledger.inventory_balance_lot
              WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)) AS lot_rows,
            (SELECT count(*) FROM inventory_ledger.inventory_balance_lot bl
               JOIN traceability.lot l ON l.tenant_id = bl.tenant_id AND l.id = bl.lot_id
              WHERE l.expiry_date IS NOT NULL
                AND ($1::uuid IS NULL OR bl.tenant_id = $1::uuid)) AS lot_rows_with_master_expiry
    """
    row = await _row(conn, count_sql, tenant)
    assert row is not None
    metrics_row = await _row(conn, metrics_sql, tenant)
    assert metrics_row is not None
    metrics = {key: _jsonable(value) for key, value in dict(metrics_row).items()}
    return {
        "components": [
            {
                "name": "balance_lot_projection",
                "gating": True,
                "violations": int(row["violations"]),
                "metrics": {
                    "missing_lot_rows": int(row["missing_lot_rows"]),
                    "mismatched_lot_rows": int(row["mismatched_lot_rows"]),
                },
                "samples": await _samples(conn, sample_sql, tenant=tenant, limit=sample_limit),
                "note": "qty_on_hand only; inventory_balance aggregated across BOTH qty_class (ON_HAND + IN_TRANSIT) and serial_id at (tenant,item,location,lot,status,ownership); null-safe FULL JOIN. Since 0040 the lot balance projection has no qty_committed/expiry_date columns: commitment is derived at the balance key (D-03) and expiry is read from the lot master (NetSuite 'On the lot number record, you can identify an expiration date').",
            },
            {
                "name": "lot_master_expiry_source",
                "gating": False,
                "violations": 0,
                "metrics": metrics,
                "samples": [],
                "note": "REPORT ONLY: expiry is owned by traceability.lot and derived by the by-lot API join (W1/0040); this reports how many lot balances resolve to a lot master with an expiry date. In-transit and serial-grain lot balances are included in the qty_on_hand projection above.",
            },
        ]
    }


# --------------------------------------------------------------------------- C-06
async def check_c06(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    projection_sql = """
        WITH outstanding AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership,
                   SUM(GREATEST(qty_committed - qty_fulfilled - released_qty, 0)) AS committed,
                   SUM(qty_backordered) AS backordered
              FROM inventory_ledger.inventory_commitment
             WHERE status IN ('ACTIVE', 'PARTIALLY_FULFILLED')
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership
        ),
        bal AS (
            SELECT id, tenant_id, item_id, location_id, inventory_status_id, ownership,
                   qty_on_hand, qty_committed, qty_backordered
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
        )
        SELECT count(*) FILTER (WHERE b.id IS NULL) AS missing_balance_rows,
               count(*) FILTER (WHERE b.id IS NOT NULL AND b.qty_committed IS DISTINCT FROM COALESCE(o.committed, 0)) AS committed_mismatches,
               count(*) FILTER (WHERE b.id IS NOT NULL AND b.qty_backordered IS DISTINCT FROM COALESCE(o.backordered, 0)) AS backordered_mismatches,
               count(*) AS violations
          FROM bal b
          FULL JOIN outstanding o
            ON o.tenant_id = b.tenant_id AND o.item_id = b.item_id
           AND o.location_id = b.location_id AND o.inventory_status_id = b.inventory_status_id
           AND o.ownership = b.ownership
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, o.tenant_id) = $1::uuid)
           AND (
                (b.id IS NULL AND (COALESCE(o.committed, 0) <> 0 OR COALESCE(o.backordered, 0) <> 0))
             OR (b.id IS NOT NULL AND (
                    b.qty_committed IS DISTINCT FROM COALESCE(o.committed, 0)
                 OR b.qty_backordered IS DISTINCT FROM COALESCE(o.backordered, 0)))
           )
    """
    projection_sample_sql = """
        WITH outstanding AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership,
                   SUM(GREATEST(qty_committed - qty_fulfilled - released_qty, 0)) AS committed,
                   SUM(qty_backordered) AS backordered
              FROM inventory_ledger.inventory_commitment
             WHERE status IN ('ACTIVE', 'PARTIALLY_FULFILLED')
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership
        ),
        bal AS (
            SELECT id, tenant_id, item_id, location_id, inventory_status_id, ownership,
                   qty_on_hand, qty_committed, qty_backordered
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
        )
        SELECT COALESCE(b.tenant_id, o.tenant_id) AS tenant_id,
               COALESCE(b.item_id, o.item_id) AS item_id,
               COALESCE(b.location_id, o.location_id) AS location_id,
               COALESCE(b.inventory_status_id, o.inventory_status_id) AS inventory_status_id,
               COALESCE(b.ownership, o.ownership) AS ownership,
               b.id AS balance_id, b.qty_on_hand, b.qty_committed, b.qty_backordered,
               COALESCE(o.committed, 0) AS outstanding_commitment_qty,
               COALESCE(o.backordered, 0) AS commitment_backordered_qty
          FROM bal b
          FULL JOIN outstanding o
            ON o.tenant_id = b.tenant_id AND o.item_id = b.item_id
           AND o.location_id = b.location_id AND o.inventory_status_id = b.inventory_status_id
           AND o.ownership = b.ownership
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, o.tenant_id) = $1::uuid)
           AND (
                (b.id IS NULL AND (COALESCE(o.committed, 0) <> 0 OR COALESCE(o.backordered, 0) <> 0))
             OR (b.id IS NOT NULL AND (
                    b.qty_committed IS DISTINCT FROM COALESCE(o.committed, 0)
                 OR b.qty_backordered IS DISTINCT FROM COALESCE(o.backordered, 0)))
           )
         ORDER BY 1, 2, 3, 4, 5
         LIMIT $2
    """
    bounds_sql = """
        SELECT count(*) AS violations,
               count(*) FILTER (WHERE released_qty > qty_committed) AS release_over_commit,
               count(*) FILTER (WHERE qty_fulfilled + released_qty + qty_backordered > qty_committed) AS over_committed,
               count(*) FILTER (WHERE qty_committed <= 0) AS nonpositive_committed,
               count(*) FILTER (WHERE qty_fulfilled < 0 OR released_qty < 0 OR qty_backordered < 0) AS negative_quantities,
               count(*) FILTER (
                   WHERE status IS DISTINCT FROM (
                       CASE
                           WHEN qty_committed - qty_fulfilled - released_qty > 0
                               THEN CASE WHEN qty_fulfilled > 0 THEN 'PARTIALLY_FULFILLED' ELSE 'ACTIVE' END
                           WHEN qty_fulfilled >= qty_committed THEN 'FULFILLED'
                           ELSE 'RELEASED'
                       END
                   )
               ) AS status_qty_identity
          FROM inventory_ledger.inventory_commitment
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND (
                released_qty > qty_committed
             OR qty_fulfilled + released_qty + qty_backordered > qty_committed
             OR qty_committed <= 0
             OR qty_fulfilled < 0 OR released_qty < 0 OR qty_backordered < 0
             OR status IS DISTINCT FROM (
                    CASE
                        WHEN qty_committed - qty_fulfilled - released_qty > 0
                            THEN CASE WHEN qty_fulfilled > 0 THEN 'PARTIALLY_FULFILLED' ELSE 'ACTIVE' END
                        WHEN qty_fulfilled >= qty_committed THEN 'FULFILLED'
                        ELSE 'RELEASED'
                    END
                )
           )
    """
    bounds_sample_sql = """
        SELECT tenant_id, id AS commitment_id, source_type, source_line_ref, status,
               qty_committed, qty_fulfilled, qty_backordered, released_qty,
               qty_committed - qty_fulfilled - released_qty AS outstanding_qty
          FROM inventory_ledger.inventory_commitment
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND (
                released_qty > qty_committed
             OR qty_fulfilled + released_qty + qty_backordered > qty_committed
             OR qty_committed <= 0
             OR qty_fulfilled < 0 OR released_qty < 0 OR qty_backordered < 0
             OR status IS DISTINCT FROM (
                    CASE
                        WHEN qty_committed - qty_fulfilled - released_qty > 0
                            THEN CASE WHEN qty_fulfilled > 0 THEN 'PARTIALLY_FULFILLED' ELSE 'ACTIVE' END
                        WHEN qty_fulfilled >= qty_committed THEN 'FULFILLED'
                        ELSE 'RELEASED'
                    END
                )
           )
         ORDER BY tenant_id, id
         LIMIT $2
    """
    policy_sql = """
        WITH key_onhand AS (
            -- B1: qty_committed lives on the ON_HAND aggregate row (lot/serial NULL) while the
            -- actual on-hand stock may sit on lot/serial rows. Overcommit is a stock-KEY fact:
            -- compare aggregate committed with total ON_HAND across aggregate + lot + serial rows.
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership,
                   COALESCE(SUM(qty_on_hand), 0) AS key_qty_on_hand
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'ON_HAND'
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership
        ),
        commitment_backorders AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership,
                   COUNT(*) FILTER (WHERE qty_backordered > 0) AS backordered_commitments
              FROM inventory_ledger.inventory_commitment
             WHERE status IN ('ACTIVE', 'PARTIALLY_FULFILLED')
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership
        )
        SELECT count(*) FILTER (WHERE b.qty_committed > 0 AND b.qty_committed > k.key_qty_on_hand) AS over_committed_positions,
               count(*) FILTER (WHERE b.qty_committed > 0 AND b.qty_committed > k.key_qty_on_hand AND COALESCE(cb.backordered_commitments, 0) > 0) AS over_committed_with_backorder,
               count(*) FILTER (WHERE b.qty_committed > 0 AND b.qty_committed > k.key_qty_on_hand AND COALESCE(cb.backordered_commitments, 0) = 0) AS over_committed_without_backorder
          FROM inventory_ledger.inventory_balance b
          JOIN key_onhand k
            ON k.tenant_id = b.tenant_id AND k.item_id = b.item_id
           AND k.location_id = b.location_id AND k.inventory_status_id = b.inventory_status_id
           AND k.ownership = b.ownership
          LEFT JOIN commitment_backorders cb
            ON cb.tenant_id = b.tenant_id AND cb.item_id = b.item_id
           AND cb.location_id = b.location_id AND cb.inventory_status_id = b.inventory_status_id
           AND cb.ownership = b.ownership
         WHERE b.qty_class = 'ON_HAND' AND b.lot_id IS NULL AND b.serial_id IS NULL
           AND ($1::uuid IS NULL OR b.tenant_id = $1::uuid)
    """
    policy_sample_sql = """
        WITH key_onhand AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership,
                   COALESCE(SUM(qty_on_hand), 0) AS key_qty_on_hand
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'ON_HAND'
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership
        ),
        commitment_backorders AS (
            SELECT tenant_id, item_id, location_id, inventory_status_id, ownership,
                   COUNT(*) FILTER (WHERE qty_backordered > 0) AS backordered_commitments
              FROM inventory_ledger.inventory_commitment
             WHERE status IN ('ACTIVE', 'PARTIALLY_FULFILLED')
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, inventory_status_id, ownership
        )
        SELECT b.tenant_id, b.item_id, b.location_id, b.inventory_status_id, b.ownership,
               b.qty_committed, k.key_qty_on_hand,
               COALESCE(cb.backordered_commitments, 0) AS backordered_commitments
          FROM inventory_ledger.inventory_balance b
          JOIN key_onhand k
            ON k.tenant_id = b.tenant_id AND k.item_id = b.item_id
           AND k.location_id = b.location_id AND k.inventory_status_id = b.inventory_status_id
           AND k.ownership = b.ownership
          LEFT JOIN commitment_backorders cb
            ON cb.tenant_id = b.tenant_id AND cb.item_id = b.item_id
           AND cb.location_id = b.location_id AND cb.inventory_status_id = b.inventory_status_id
           AND cb.ownership = b.ownership
         WHERE b.qty_class = 'ON_HAND' AND b.lot_id IS NULL AND b.serial_id IS NULL
           AND ($1::uuid IS NULL OR b.tenant_id = $1::uuid)
           AND b.qty_committed > 0 AND b.qty_committed > k.key_qty_on_hand
           AND COALESCE(cb.backordered_commitments, 0) = 0
         ORDER BY b.tenant_id, b.item_id, b.location_id, b.inventory_status_id, b.ownership
         LIMIT $2
    """
    projection_row = await _row(conn, projection_sql, tenant)
    assert projection_row is not None
    bounds_row = await _row(conn, bounds_sql, tenant)
    assert bounds_row is not None
    policy_row = await _row(conn, policy_sql, tenant)
    assert policy_row is not None
    return {
        "components": [
            {
                "name": "balance_commitment_projection",
                "gating": True,
                "violations": int(projection_row["violations"]),
                "metrics": {
                    "missing_balance_rows": int(projection_row["missing_balance_rows"]),
                    "committed_mismatches": int(projection_row["committed_mismatches"]),
                    "backordered_mismatches": int(projection_row["backordered_mismatches"]),
                },
                "samples": await _samples(conn, projection_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "balance qty_committed = SUM(GREATEST(qty_committed - qty_fulfilled - released_qty, 0)) over ACTIVE/PARTIALLY_FULFILLED commitments at (tenant,item,location,status,ownership) on the ON_HAND aggregate row (lot/serial NULL); qty_backordered is derived from the same rows.",
            },
            {
                "name": "commitment_bounds_and_status",
                "gating": True,
                "violations": int(bounds_row["violations"]),
                "metrics": {
                    "release_over_commit": int(bounds_row["release_over_commit"]),
                    "over_committed": int(bounds_row["over_committed"]),
                    "nonpositive_committed": int(bounds_row["nonpositive_committed"]),
                    "negative_quantities": int(bounds_row["negative_quantities"]),
                    "status_qty_identity": int(bounds_row["status_qty_identity"]),
                },
                "samples": await _samples(conn, bounds_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "bounds: released_qty <= qty_committed; qty_fulfilled + released_qty + qty_backordered <= qty_committed; status must be the quantity-derived ACTIVE/PARTIALLY_FULFILLED/FULFILLED/RELEASED state (terminal contributes 0 outstanding).",
            },
            {
                "name": "policy_over_commitment",
                "gating": True,
                "violations": int(policy_row["over_committed_without_backorder"]),
                "metrics": {
                    "over_committed_positions": int(policy_row["over_committed_positions"]),
                    "over_committed_with_backorder": int(policy_row["over_committed_with_backorder"]),
                    "over_committed_without_backorder": int(policy_row["over_committed_without_backorder"]),
                },
                "samples": await _samples(conn, policy_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "W5/B1: over-commit is judged at the stock key against total ON_HAND across aggregate+lot+serial rows (qty_committed is projected on the ON_HAND aggregate row, so comparing it to the aggregate row's own qty_on_hand false-positived lot/serial stock). Over-commit requires qty_committed > 0; a negative underwater position with zero commitments is not over-commitment (C-06 follow-up 2026-12-28). A key with positive commitments may be over-committed only when a backordered commitment exists there (COMPLETE mode; NetSuite: available is never negative, backordered quantity is committed demand with no stock). Over-commit WITHOUT a backordered commitment is gated (over_committed_without_backorder); samples list those violating aggregate rows with key_qty_on_hand.",
            },
        ],
        "notes": "C-06 gates committed/backordered projections and the over-commit policy (allowed only with a backordered commitment); allocation bounds are C-07.",
    }


# --------------------------------------------------------------------------- C-09
async def check_c09(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    projection_count_sql = """
        WITH joined AS (
            SELECT COALESCE(it.tenant_id, l.tenant_id) AS tenant_id,
                   it.id AS it_id, l.id AS line_id, o.id AS order_id,
                   it.qty_in_transit AS it_qty, l.qty_in_transit AS line_qty,
                   l.qty_fulfilled, l.qty_received,
                   it.status AS it_status, it.in_transit_ownership AS it_own,
                   it.holder_location_id AS it_holder, it.value_base AS it_value,
                   o.in_transit_ownership AS order_own,
                   o.from_location_id AS order_from, o.to_location_id AS order_to
              FROM inventory_ledger.inventory_in_transit it
              FULL JOIN inventory_ledger.transfer_order_line l
                ON l.tenant_id = it.tenant_id AND l.id = it.transfer_order_line_id
              LEFT JOIN inventory_ledger.transfer_order o
                ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
             WHERE ($1::uuid IS NULL OR COALESCE(it.tenant_id, l.tenant_id) = $1::uuid)
        )
        SELECT count(*) FILTER (
                   WHERE it_id IS NULL AND (line_qty > 0 OR qty_fulfilled > 0)
               ) AS missing_projection_rows,
               count(*) FILTER (WHERE it_id IS NOT NULL AND line_id IS NULL) AS projection_without_line_rows,
               count(*) FILTER (
                   WHERE it_id IS NOT NULL AND line_id IS NOT NULL AND it_qty IS DISTINCT FROM line_qty
               ) AS qty_vs_line_mismatches,
               count(*) FILTER (
                   WHERE it_id IS NOT NULL AND order_id IS NOT NULL AND (
                       it_own IS DISTINCT FROM order_own
                       OR it_holder IS DISTINCT FROM (
                           CASE WHEN order_own = 'EXW' THEN order_to ELSE order_from END
                       )
                   )
               ) AS holder_or_ownership_mismatches,
               count(*) FILTER (
                   WHERE it_id IS NOT NULL AND ((it_status = 'RECEIVED') <> (it_qty = 0))
               ) AS status_qty_mismatches,
               count(*) FILTER (
                   WHERE it_id IS NOT NULL AND (it_own IS NULL OR it_own NOT IN ('EXW', 'DAP'))
               ) AS invalid_ownership_rows,
               count(*) FILTER (
                   WHERE it_id IS NOT NULL AND it_qty = 0 AND it_value <> 0
               ) AS zero_qty_nonzero_value_rows
          FROM joined
    """
    projection_sample_sql = """
        WITH joined AS (
            SELECT COALESCE(it.tenant_id, l.tenant_id) AS tenant_id,
                   it.id AS it_id, l.id AS line_id, l.line_number, o.id AS order_id,
                   it.qty_in_transit AS it_qty, l.qty_in_transit AS line_qty,
                   l.qty_fulfilled, l.qty_received,
                   it.status AS it_status, it.in_transit_ownership AS it_own,
                   it.holder_location_id AS it_holder, it.value_base AS it_value,
                   o.in_transit_ownership AS order_own,
                   o.from_location_id AS order_from, o.to_location_id AS order_to
              FROM inventory_ledger.inventory_in_transit it
              FULL JOIN inventory_ledger.transfer_order_line l
                ON l.tenant_id = it.tenant_id AND l.id = it.transfer_order_line_id
              LEFT JOIN inventory_ledger.transfer_order o
                ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
             WHERE ($1::uuid IS NULL OR COALESCE(it.tenant_id, l.tenant_id) = $1::uuid)
        )
        SELECT *
          FROM joined
         WHERE (it_id IS NULL AND (line_qty > 0 OR qty_fulfilled > 0))
            OR (it_id IS NOT NULL AND line_id IS NULL)
            OR (it_id IS NOT NULL AND line_id IS NOT NULL AND it_qty IS DISTINCT FROM line_qty)
            OR (it_id IS NOT NULL AND order_id IS NOT NULL AND (
                    it_own IS DISTINCT FROM order_own
                 OR it_holder IS DISTINCT FROM (
                        CASE WHEN order_own = 'EXW' THEN order_to ELSE order_from END)))
            OR (it_id IS NOT NULL AND ((it_status = 'RECEIVED') <> (it_qty = 0)))
            OR (it_id IS NOT NULL AND (it_own IS NULL OR it_own NOT IN ('EXW', 'DAP')))
            OR (it_id IS NOT NULL AND it_qty = 0 AND it_value <> 0)
         ORDER BY tenant_id, order_id NULLS LAST, line_id NULLS LAST, it_id NULLS LAST
         LIMIT $2
    """
    ledger_count_sql = """
        WITH proj AS (
            SELECT l.tenant_id, it.item_id, it.holder_location_id AS location_id, l.lot_id,
                   SUM(it.qty_in_transit) AS qty
              FROM inventory_ledger.inventory_in_transit it
              JOIN inventory_ledger.transfer_order_line l
                ON l.tenant_id = it.tenant_id AND l.id = it.transfer_order_line_id
             WHERE ($1::uuid IS NULL OR it.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, it.item_id, it.holder_location_id, l.lot_id
        ),
        ledger AS (
            SELECT tenant_id, item_id, location_id, lot_id, SUM(qty_on_hand) AS qty
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'IN_TRANSIT'
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, lot_id
        )
        SELECT count(*) FILTER (WHERE lg.tenant_id IS NOT NULL AND p.tenant_id IS NULL AND lg.qty <> 0) AS transit_balances_without_projection,
               count(*) FILTER (WHERE p.tenant_id IS NOT NULL AND lg.tenant_id IS NULL AND p.qty <> 0) AS projections_without_transit_balance,
               count(*) FILTER (WHERE p.tenant_id IS NOT NULL AND lg.tenant_id IS NOT NULL AND p.qty IS DISTINCT FROM lg.qty) AS qty_mismatches,
               count(*) AS violations
          FROM ledger lg
          FULL JOIN proj p
            ON p.tenant_id = lg.tenant_id AND p.item_id = lg.item_id
           AND p.location_id = lg.location_id AND p.lot_id IS NOT DISTINCT FROM lg.lot_id
         WHERE ($1::uuid IS NULL OR COALESCE(lg.tenant_id, p.tenant_id) = $1::uuid)
           AND (
                (lg.tenant_id IS NOT NULL AND p.tenant_id IS NULL AND lg.qty <> 0)
             OR (p.tenant_id IS NOT NULL AND lg.tenant_id IS NULL AND p.qty <> 0)
             OR (p.tenant_id IS NOT NULL AND lg.tenant_id IS NOT NULL AND p.qty IS DISTINCT FROM lg.qty)
           )
    """
    ledger_sample_sql = """
        WITH proj AS (
            SELECT l.tenant_id, it.item_id, it.holder_location_id AS location_id, l.lot_id,
                   SUM(it.qty_in_transit) AS qty
              FROM inventory_ledger.inventory_in_transit it
              JOIN inventory_ledger.transfer_order_line l
                ON l.tenant_id = it.tenant_id AND l.id = it.transfer_order_line_id
             WHERE ($1::uuid IS NULL OR it.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, it.item_id, it.holder_location_id, l.lot_id
        ),
        ledger AS (
            SELECT tenant_id, item_id, location_id, lot_id, SUM(qty_on_hand) AS qty
              FROM inventory_ledger.inventory_balance
             WHERE qty_class = 'IN_TRANSIT'
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_id, location_id, lot_id
        )
        SELECT COALESCE(lg.tenant_id, p.tenant_id) AS tenant_id,
               COALESCE(lg.item_id, p.item_id) AS item_id,
               COALESCE(lg.location_id, p.location_id) AS location_id,
               COALESCE(lg.lot_id, p.lot_id) AS lot_id,
               lg.qty AS ledger_in_transit_qty, p.qty AS projection_in_transit_qty
          FROM ledger lg
          FULL JOIN proj p
            ON p.tenant_id = lg.tenant_id AND p.item_id = lg.item_id
           AND p.location_id = lg.location_id AND p.lot_id IS NOT DISTINCT FROM lg.lot_id
         WHERE ($1::uuid IS NULL OR COALESCE(lg.tenant_id, p.tenant_id) = $1::uuid)
           AND (
                (lg.tenant_id IS NOT NULL AND p.tenant_id IS NULL AND lg.qty <> 0)
             OR (p.tenant_id IS NOT NULL AND lg.tenant_id IS NULL AND p.qty <> 0)
             OR (p.tenant_id IS NOT NULL AND lg.tenant_id IS NOT NULL AND p.qty IS DISTINCT FROM lg.qty)
           )
         ORDER BY 1, 2, 3, 4 NULLS LAST
         LIMIT $2
    """
    legs_count_sql = """
        WITH legs AS (
            SELECT l.tenant_id, l.id AS line_id, l.line_number, l.item_id,
                   l.qty_requested, l.qty_fulfilled, l.qty_received, l.qty_in_transit,
                   o.id AS order_id, o.from_location_id, o.to_location_id,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-10' AND tl.qty_class = 'IN_TRANSIT' AND tl.item_id = l.item_id
                   ), 0) AS t10_transit,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-10' AND tl.qty_class = 'ON_HAND'
                         AND tl.item_id = l.item_id AND tl.location_id = o.from_location_id
                   ), 0) AS t10_onhand_from,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-11' AND tl.qty_class = 'IN_TRANSIT' AND tl.item_id = l.item_id
                   ), 0) AS t11_transit,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-11' AND tl.qty_class = 'ON_HAND'
                         AND tl.item_id = l.item_id AND tl.location_id = o.to_location_id
                   ), 0) AS t11_onhand_to
              FROM inventory_ledger.transfer_order_line l
              JOIN inventory_ledger.transfer_order o
                ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = l.tenant_id AND t.source_doc_type = 'TRANSFER_ORDER'
               AND t.source_doc_id = o.id AND t.transaction_type IN ('T-10', 'T-11')
              LEFT JOIN inventory_ledger.inventory_transaction_line tl
                ON tl.tenant_id = t.tenant_id AND tl.inventory_transaction_id = t.id
               AND tl.source_line_ref = l.line_number::text AND tl.item_id = l.item_id
             WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.id, l.line_number, l.item_id, l.qty_requested, l.qty_fulfilled,
                      l.qty_received, l.qty_in_transit, o.id, o.from_location_id, o.to_location_id
        )
        SELECT count(*) FILTER (
                   WHERE qty_fulfilled = 0 AND (t10_transit <> 0 OR t10_onhand_from <> 0)
               ) AS unexpected_t10_legs,
               count(*) FILTER (
                   WHERE qty_fulfilled > 0 AND (
                       t10_transit IS DISTINCT FROM qty_fulfilled
                       OR t10_onhand_from IS DISTINCT FROM -qty_fulfilled
                   )
               ) AS t10_leg_mismatches,
               count(*) FILTER (
                   WHERE qty_received = 0 AND (t11_transit <> 0 OR t11_onhand_to <> 0)
               ) AS unexpected_t11_legs,
               count(*) FILTER (
                   WHERE qty_received > 0 AND (
                       t11_transit IS DISTINCT FROM -qty_received
                       OR t11_onhand_to IS DISTINCT FROM qty_received
                   )
               ) AS t11_leg_mismatches
          FROM legs
    """
    legs_sample_sql = """
        WITH legs AS (
            SELECT l.tenant_id, l.id AS line_id, l.line_number, l.item_id, o.id AS order_id,
                   l.qty_requested, l.qty_fulfilled, l.qty_received, l.qty_in_transit,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-10' AND tl.qty_class = 'IN_TRANSIT' AND tl.item_id = l.item_id
                   ), 0) AS t10_transit,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-10' AND tl.qty_class = 'ON_HAND'
                         AND tl.item_id = l.item_id AND tl.location_id = o.from_location_id
                   ), 0) AS t10_onhand_from,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-11' AND tl.qty_class = 'IN_TRANSIT' AND tl.item_id = l.item_id
                   ), 0) AS t11_transit,
                   COALESCE(SUM(tl.qty_base) FILTER (
                       WHERE t.transaction_type = 'T-11' AND tl.qty_class = 'ON_HAND'
                         AND tl.item_id = l.item_id AND tl.location_id = o.to_location_id
                   ), 0) AS t11_onhand_to
              FROM inventory_ledger.transfer_order_line l
              JOIN inventory_ledger.transfer_order o
                ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = l.tenant_id AND t.source_doc_type = 'TRANSFER_ORDER'
               AND t.source_doc_id = o.id AND t.transaction_type IN ('T-10', 'T-11')
              LEFT JOIN inventory_ledger.inventory_transaction_line tl
                ON tl.tenant_id = t.tenant_id AND tl.inventory_transaction_id = t.id
               AND tl.source_line_ref = l.line_number::text AND tl.item_id = l.item_id
             WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.id, l.line_number, l.item_id, o.id, l.qty_requested,
                      l.qty_fulfilled, l.qty_received, l.qty_in_transit
        )
        SELECT *
          FROM legs
         WHERE (qty_fulfilled = 0 AND (t10_transit <> 0 OR t10_onhand_from <> 0))
            OR (qty_fulfilled > 0 AND (t10_transit IS DISTINCT FROM qty_fulfilled
                                       OR t10_onhand_from IS DISTINCT FROM -qty_fulfilled))
            OR (qty_received = 0 AND (t11_transit <> 0 OR t11_onhand_to <> 0))
            OR (qty_received > 0 AND (t11_transit IS DISTINCT FROM -qty_received
                                      OR t11_onhand_to IS DISTINCT FROM qty_received))
         ORDER BY tenant_id, order_id, line_number, line_id
         LIMIT $2
    """
    closed_count_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.transfer_order o
          JOIN inventory_ledger.transfer_order_line l
            ON l.tenant_id = o.tenant_id AND l.transfer_order_id = o.id
          LEFT JOIN inventory_ledger.inventory_in_transit it
            ON it.tenant_id = l.tenant_id AND it.transfer_order_line_id = l.id
         WHERE o.status IN ('CLOSED', 'CANCELLED')
           AND (l.qty_in_transit > 0 OR COALESCE(it.qty_in_transit, 0) > 0)
           AND ($1::uuid IS NULL OR o.tenant_id = $1::uuid)
    """
    closed_sample_sql = """
        SELECT o.tenant_id, o.id AS transfer_order_id, o.status AS order_status,
               l.line_number, l.qty_in_transit AS line_qty_in_transit,
               COALESCE(it.qty_in_transit, 0) AS projection_qty_in_transit
          FROM inventory_ledger.transfer_order o
          JOIN inventory_ledger.transfer_order_line l
            ON l.tenant_id = o.tenant_id AND l.transfer_order_id = o.id
          LEFT JOIN inventory_ledger.inventory_in_transit it
            ON it.tenant_id = l.tenant_id AND it.transfer_order_line_id = l.id
         WHERE o.status IN ('CLOSED', 'CANCELLED')
           AND (l.qty_in_transit > 0 OR COALESCE(it.qty_in_transit, 0) > 0)
           AND ($1::uuid IS NULL OR o.tenant_id = $1::uuid)
         ORDER BY o.tenant_id, o.id, l.line_number
         LIMIT $2
    """
    proj_row = await _row(conn, projection_count_sql, tenant)
    assert proj_row is not None
    proj_metrics = {key: int(value) for key, value in dict(proj_row).items()}
    proj_violations = sum(
        proj_metrics[key]
        for key in (
            "missing_projection_rows",
            "projection_without_line_rows",
            "qty_vs_line_mismatches",
            "holder_or_ownership_mismatches",
            "status_qty_mismatches",
            "invalid_ownership_rows",
            "zero_qty_nonzero_value_rows",
        )
    )
    ledger_row = await _row(conn, ledger_count_sql, tenant)
    assert ledger_row is not None
    legs_row = await _row(conn, legs_count_sql, tenant)
    assert legs_row is not None
    legs_metrics = {key: int(value) for key, value in dict(legs_row).items()}
    legs_violations = sum(legs_metrics.values())
    closed_row = await _row(conn, closed_count_sql, tenant)
    assert closed_row is not None
    return {
        "components": [
            {
                "name": "projection_vs_to_line",
                "gating": True,
                "violations": proj_violations,
                "metrics": proj_metrics,
                "samples": await _samples(conn, projection_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "inventory_in_transit per TO line: qty = line.qty_in_transit; ownership and holder follow D-02 (DAP holder=from, EXW holder=to); RECEIVED iff qty 0; qty 0 => value 0; every fulfilled line has a projection row.",
            },
            {
                "name": "ledger_transit_vs_projection",
                "gating": True,
                "violations": int(ledger_row["violations"]),
                "metrics": {
                    "transit_balances_without_projection": int(ledger_row["transit_balances_without_projection"]),
                    "projections_without_transit_balance": int(ledger_row["projections_without_transit_balance"]),
                    "qty_mismatches": int(ledger_row["qty_mismatches"]),
                },
                "samples": await _samples(conn, ledger_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "ledger qty_class='IN_TRANSIT' balances aggregated at (tenant,item,holder_location,lot) equal the inventory_in_transit projection at holder_location. D-02 interpretation: the balance sits at the holder (source for DAP, destination for EXW), not destination-only; status/ownership are not projection columns and average into the item/holder/lot sum.",
            },
            {
                "name": "t10_t11_ledger_legs",
                "gating": True,
                "violations": legs_violations,
                "metrics": legs_metrics,
                "samples": await _samples(conn, legs_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "(a)/(b): TO line qty_fulfilled/qty_received match T-10/T-11 legs filtered by source_line_ref, item, qty_class (ON_HAND source/destination and IN_TRANSIT), and source location. Unfiltered transaction sums cancel to zero and are NOT used.",
            },
            {
                "name": "closed_or_cancelled_with_transit",
                "gating": True,
                "violations": int(closed_row["violations"]),
                "metrics": {},
                "samples": await _samples(conn, closed_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "(d): CLOSED/CANCELLED transfer orders must have no in-transit line or projection quantity.",
            },
        ],
        "notes": "C-09 (c) uses the D-02 holder; value_base/expected_receipt_date ownership is not gated (M-08). C-18 stage-link authority is covered by test_phase3_c06_c07_c09_c18.py, not duplicated here.",
    }


# --------------------------------------------------------------------------- C-11
#: Families whose POSTED documents must carry a real transaction link. TO is excluded from the
#: required-link rule (its legacy `posted_transaction_id` has no writer; stage links are the
#: authority), but it participates in duplicate-link detection.
POSTED_LINK_FAMILIES: tuple[dict[str, Any], ...] = (
    {
        "key": "inventory_adjustment",
        "relation": "inventory_ledger.inventory_adjustment",
        "source_types": ("INVENTORY_ADJUSTMENT",),
    },
    {
        "key": "inventory_worksheet",
        "relation": "inventory_ledger.inventory_worksheet",
        "source_types": ("INVENTORY_WORKSHEET",),
    },
    {
        "key": "inventory_transfer",
        "relation": "inventory_ledger.inventory_transfer",
        "source_types": ("INVENTORY_TRANSFER",),
    },
    {
        "key": "inventory_distribution",
        "relation": "inventory_ledger.inventory_distribution",
        "source_types": ("INVENTORY_DISTRIBUTION",),
    },
    {
        "key": "inventory_count",
        "relation": "counts.inventory_count",
        "source_types": ("INVENTORY_COUNT",),
        "zero_variance_exception": True,
    },
    {
        "key": "cogs_adjustment",
        "relation": "costing.cogs_adjustment",
        "source_types": ("COGS_ADJUSTMENT", "COGS_ADJUSTMENT_REVERSAL"),
    },
    {
        "key": "landed_cost",
        "relation": "costing.landed_cost",
        "source_types": (),
        "landed_bridge": True,
    },
    {
        "key": "cost_revaluation",
        "relation": "costing.cost_revaluation",
        "source_types": ("COST_REVALUATION", "COST_REVALUATION_REVERSAL"),
    },
    {
        "key": "consignment_transfer",
        "relation": "consigned.consignment_ownership_transfer",
        "source_types": ("CONSIGNMENT_TRANSFER",),
    },
    {
        "key": "wip_transaction",
        "relation": "manufacturing.wip_transaction",
        "source_types": ("WIP_TRANSACTION",),
    },
    {
        "key": "assembly_build",
        "relation": "manufacturing.assembly_build",
        "source_types": ("ASSEMBLY_BUILD",),
    },
    {
        "key": "assembly_unbuild",
        "relation": "manufacturing.assembly_unbuild",
        "source_types": ("ASSEMBLY_UNBUILD",),
    },
)

#: Partial unique indexes required by C-11 / G-01 (one posted transaction per document; many NULLs).
POSTED_LINK_INDEXES: tuple[tuple[str, str], ...] = (
    ("inventory_ledger.inventory_transfer", "uq_inventory_transfer_posted_txn"),
    ("inventory_ledger.inventory_adjustment", "uq_inventory_adjustment_posted_txn"),
    ("inventory_ledger.inventory_worksheet", "uq_inventory_worksheet_posted_txn"),
    ("inventory_ledger.inventory_distribution", "uq_inventory_distribution_posted_txn"),
    ("counts.inventory_count", "uq_inventory_count_posted_txn"),
    ("costing.cogs_adjustment", "uq_cogs_adjustment_posted"),
    ("costing.landed_cost", "uq_landed_posted"),
    ("costing.cost_revaluation", "uq_revaluation_posted"),
    ("consigned.consignment_ownership_transfer", "uq_consignment_transfer_posted"),
)

_LANDED_SOURCE_MATCH = """
    (
        (t.source_doc_type = 'VENDOR_BILL' AND t.source_doc_id = d.vendor_bill_id)
        OR (t.source_doc_type = 'ITEM_RECEIPT' AND EXISTS (
                SELECT 1 FROM jsonb_array_elements(d.receipt_refs) AS e
                 WHERE e->>'item_receipt_id' = t.source_doc_id::text))
        OR (t.source_doc_type IN ('LANDED_COST', 'LANDED_COST_REVERSAL') AND t.source_doc_id = d.id)
    )
"""


def _posted_link_source_match(family: Mapping[str, Any]) -> str:
    if family.get("landed_bridge"):
        return _LANDED_SOURCE_MATCH
    types = ",".join(f"'{value}'" for value in family["source_types"])
    return f"(t.source_doc_type IN ({types}) AND t.source_doc_id = d.id)"


async def check_c11(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    components: list[dict[str, Any]] = []
    for family in POSTED_LINK_FAMILIES:
        relation = family["relation"]
        source_match = _posted_link_source_match(family)
        missing_cond = "d.status = 'POSTED' AND d.posted_transaction_id IS NULL"
        if family.get("zero_variance_exception"):
            # D-05: a zero-variance POSTED count legitimately posts no T-20/T-23 and has NULL txn.
            missing_cond += (
                " AND EXISTS (SELECT 1 FROM counts.inventory_count_line cl"
                " WHERE cl.tenant_id = d.tenant_id AND cl.inventory_count_id = d.id"
                " AND cl.counted_qty IS NOT NULL AND cl.counted_qty <> cl.snapshot_qty)"
            )
        condition = (
            f"(({missing_cond})"
            " OR (d.posted_transaction_id IS NOT NULL AND t.id IS NULL)"
            f" OR (d.posted_transaction_id IS NOT NULL AND t.id IS NOT NULL AND NOT ({source_match})))"
        )
        count_sql = f"""
            SELECT count(*) FILTER (WHERE {missing_cond}) AS posted_missing_link,
                   count(*) FILTER (WHERE d.posted_transaction_id IS NOT NULL AND t.id IS NULL) AS orphan_links,
                   count(*) FILTER (
                       WHERE d.posted_transaction_id IS NOT NULL AND t.id IS NOT NULL
                         AND NOT ({source_match})
                   ) AS source_mismatches,
                   count(*) AS violations
              FROM {relation} d
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = d.tenant_id AND t.id = d.posted_transaction_id
             WHERE ($1::uuid IS NULL OR d.tenant_id = $1::uuid)
               AND {condition}
        """
        sample_sql = f"""
            SELECT d.tenant_id, d.id AS document_id, d.status, d.posted_transaction_id,
                   t.id AS txn_id, t.transaction_type, t.source_doc_type, t.source_doc_id
              FROM {relation} d
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = d.tenant_id AND t.id = d.posted_transaction_id
             WHERE ($1::uuid IS NULL OR d.tenant_id = $1::uuid)
               AND {condition}
             ORDER BY d.tenant_id, d.id
             LIMIT $2
        """
        row = await _row(conn, count_sql, tenant)
        assert row is not None
        components.append(
            {
                "name": f"posted_link:{family['key']}",
                "gating": True,
                "violations": int(row["violations"]),
                "metrics": {
                    "posted_missing_link": int(row["posted_missing_link"]),
                    "orphan_links": int(row["orphan_links"]),
                    "source_mismatches": int(row["source_mismatches"]),
                },
                "samples": await _samples(conn, sample_sql, tenant=tenant, limit=sample_limit),
                "note": (
                    "POSTED document -> real transaction; source doc family matches"
                    + (" (zero-variance POSTED count may have NULL txn per D-05)" if family.get("zero_variance_exception") else "")
                    + (" (landed bridge source: VENDOR_BILL / ITEM_RECEIPT / LANDED_COST[_REVERSAL])" if family.get("landed_bridge") else "")
                ),
            }
        )

    # Duplicate posted links across every family (no transaction may be linked by >1 document).
    union_parts = []
    for family in POSTED_LINK_FAMILIES:
        union_parts.append(
            f"SELECT tenant_id, posted_transaction_id AS txn_id, '{family['key']}' AS family, id::text AS doc_id"
            f" FROM {family['relation']} WHERE posted_transaction_id IS NOT NULL"
            " AND ($1::uuid IS NULL OR tenant_id = $1::uuid)"
        )
    links_union = " UNION ALL ".join(union_parts)
    dup_count_sql = f"""
        WITH links AS ({links_union}),
        dupes AS (
            SELECT tenant_id, txn_id, count(*) AS refs,
                   string_agg(family || ':' || doc_id, ', ' ORDER BY family, doc_id) AS documents
              FROM links
             GROUP BY tenant_id, txn_id
            HAVING count(*) > 1
        )
        SELECT count(*) AS duplicate_link_groups,
               COALESCE(SUM(refs - 1), 0) AS duplicate_references
          FROM dupes
    """
    dup_sample_sql = f"""
        WITH links AS ({links_union}),
        dupes AS (
            SELECT tenant_id, txn_id, count(*) AS refs,
                   string_agg(family || ':' || doc_id, ', ' ORDER BY family, doc_id) AS documents
              FROM links
             GROUP BY tenant_id, txn_id
            HAVING count(*) > 1
        )
        SELECT tenant_id, txn_id, refs, documents
          FROM dupes
         ORDER BY tenant_id, txn_id
         LIMIT $2
    """
    dup_row = await _row(conn, dup_count_sql, tenant)
    assert dup_row is not None
    components.append(
        {
            "name": "duplicate_posted_links",
            "gating": True,
            "violations": int(dup_row["duplicate_link_groups"]),
            "metrics": {
                "duplicate_link_groups": int(dup_row["duplicate_link_groups"]),
                "duplicate_references": int(dup_row["duplicate_references"]),
            },
            "samples": await _samples(conn, dup_sample_sql, tenant=tenant, limit=sample_limit),
            "note": "one transaction is linked by at most one document across all link families; partial unique indexes enforce this per table, this catches cross-family double links. transfer_order is excluded (D-09 stage links; 0040 retired its posted_transaction_id).",
        }
    )

    # Partial unique indexes installed with the G-01 shape (UNIQUE (tenant_id, posted_transaction_id) WHERE ... IS NOT NULL).
    expected_names = [name for _relation, name in POSTED_LINK_INDEXES]
    index_sql = """
        SELECT n.nspname || '.' || c.relname AS table_name,
               i.relname AS index_name,
               ix.indisunique AS is_unique,
               pg_get_expr(ix.indpred, ix.indrelid) AS predicate
          FROM pg_index ix
          JOIN pg_class i ON i.oid = ix.indexrelid
          JOIN pg_class c ON c.oid = ix.indrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE i.relname = ANY($1::text[])
    """
    index_rows = await _rows(conn, index_sql, expected_names)
    by_name = {str(row["index_name"]): row for row in index_rows}
    problems: list[dict[str, Any]] = []
    for relation, name in POSTED_LINK_INDEXES:
        found = by_name.get(name)
        if found is None:
            problems.append({"table": relation, "index_name": name, "problem": "missing"})
        elif str(found["table_name"]) != relation:
            problems.append({"table": relation, "index_name": name, "problem": f"wrong_table:{found['table_name']}"})
        elif not bool(found["is_unique"]):
            problems.append({"table": relation, "index_name": name, "problem": "not_unique"})
        elif not found["predicate"] or "IS NOT NULL" not in str(found["predicate"]).upper():
            problems.append({"table": relation, "index_name": name, "problem": "not_partial_is_not_null"})
    components.append(
        {
            "name": "partial_unique_link_indexes",
            "gating": True,
            "violations": len(problems),
            "metrics": {
                "expected_indexes": len(POSTED_LINK_INDEXES),
                "present_indexes": len(POSTED_LINK_INDEXES) - len(problems),
            },
            "samples": problems[:sample_limit] if sample_limit > 0 else [],
            "note": "G-01/0033/0034: each posting-link header has a partial UNIQUE index on (tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL (many unposted documents allowed).",
        }
    )
    return {
        "components": components,
        "notes": "Transfer orders are not in the POSTED-link union: 0040 retired transfer_order.posted_transaction_id (D-09/M-14); transfer_order_stage_link is the provenance authority. Reversed documents keep the original posting link; landed bridge source rules are family-specific (R-02).",
    }


# --------------------------------------------------------------------------- C-12
IMPORT_SUPPORTED_TYPES: frozenset[str] = frozenset({"ADJUSTMENT", "OPENING_BALANCE"})

_POSTED_ROW_LINK_CONDITION = """
    r.inventory_transaction_id IS NULL
    OR t.id IS NULL
    OR t.import_batch_id IS DISTINCT FROM r.import_batch_id
    OR t.source_doc_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT'
    OR t.source_doc_id IS DISTINCT FROM r.entity_id
    OR r.entity_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT'
    OR r.entity_id IS NULL
    OR a.id IS NULL
    OR a.status IS DISTINCT FROM 'POSTED'
    OR a.adjustment_source IS DISTINCT FROM 'IMPORT'
    OR a.posted_transaction_id IS DISTINCT FROM r.inventory_transaction_id
    OR a.import_batch_id IS DISTINCT FROM r.import_batch_id
    OR a.import_batch_row_id IS DISTINCT FROM r.id
"""

_IMPORT_ADJUSTMENT_CONDITION = """
    a.import_batch_id IS NULL
    OR a.import_batch_row_id IS NULL
    OR r.id IS NULL
    OR a.status IS DISTINCT FROM 'POSTED'
    OR a.posted_transaction_id IS NULL
    OR r.status IS DISTINCT FROM 'POSTED'
    OR r.inventory_transaction_id IS DISTINCT FROM a.posted_transaction_id
    OR r.entity_id IS DISTINCT FROM a.id
    OR r.import_batch_id IS DISTINCT FROM a.import_batch_id
    OR t.id IS NULL
    OR t.import_batch_id IS DISTINCT FROM a.import_batch_id
    OR t.source_doc_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT'
    OR t.source_doc_id IS DISTINCT FROM a.id
"""


def _batch_problems(row: Mapping[str, Any]) -> list[str]:
    """Evaluate C-12 batch invariants from the aggregated row (delivered validate/post semantics)."""
    problems: list[str] = []
    status = str(row["status"])
    import_type = str(row["import_type"])
    actual = int(row["actual_rows"])
    posted = int(row["posted_rows"])
    failed = int(row["failed_rows"])
    valid = int(row["valid_rows"])
    pending = int(row["pending_rows"])
    if int(row["row_count"]) != actual:
        problems.append("row_count_mismatch")
    if int(row["success_count"]) != posted:
        problems.append("success_count_mismatch")
    if int(row["error_count"]) != failed:
        problems.append("error_count_mismatch")
    if actual and import_type not in IMPORT_SUPPORTED_TYPES and posted > 0:
        problems.append("unsupported_type_with_posted_rows")
    if status == "POSTED":
        if actual == 0 or posted != actual or failed != 0 or valid != 0 or pending != 0:
            problems.append("posted_batch_not_all_posted")
        if int(row["success_count"]) != actual or int(row["error_count"]) != 0:
            problems.append("posted_batch_counts")
        if import_type not in IMPORT_SUPPORTED_TYPES:
            problems.append("posted_batch_unsupported_type")
    elif status == "PARTIAL":
        # Two delivered PARTIAL shapes (imports handoff §2.2/§2.3):
        #   validation mix: no POSTED rows, some VALID and some INVALID/FAILED (success_count=0)
        #   posting mix:    some rows POSTED, some not (success_count = posted count < row count)
        validation_mix = posted == 0 and valid > 0 and failed > 0
        posting_mix = 0 < posted < actual
        if actual == 0 or not (validation_mix or posting_mix):
            problems.append("partial_batch_not_a_mix")
        if int(row["success_count"]) != posted:
            problems.append("partial_batch_success_count")
    elif status == "FAILED":
        if posted != 0 or int(row["success_count"]) != 0:
            problems.append("failed_batch_has_posted_rows")
    return problems


async def check_c12(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    posted_count_sql = f"""
        SELECT count(*) FILTER (WHERE r.inventory_transaction_id IS NULL) AS posted_rows_null_txn,
               count(*) FILTER (WHERE r.inventory_transaction_id IS NOT NULL AND t.id IS NULL) AS posted_rows_missing_txn,
               count(*) FILTER (
                   WHERE t.id IS NOT NULL AND t.import_batch_id IS DISTINCT FROM r.import_batch_id
               ) AS posted_rows_wrong_batch,
               count(*) FILTER (
                   WHERE t.id IS NOT NULL AND (
                       t.source_doc_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT'
                       OR t.source_doc_id IS DISTINCT FROM r.entity_id
                   )
               ) AS posted_rows_wrong_source,
               count(*) FILTER (
                   WHERE r.entity_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT' OR r.entity_id IS NULL
               ) AS posted_rows_bad_entity,
               count(*) FILTER (WHERE a.id IS NULL) AS posted_rows_missing_adjustment,
               count(*) AS violations
          FROM inventory_ledger.import_batch_row r
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id
          LEFT JOIN inventory_ledger.inventory_adjustment a
            ON a.tenant_id = r.tenant_id AND a.id = r.entity_id
         WHERE r.status = 'POSTED'
           AND ($1::uuid IS NULL OR r.tenant_id = $1::uuid)
           AND ({_POSTED_ROW_LINK_CONDITION})
    """
    posted_sample_sql = f"""
        SELECT r.tenant_id, r.id AS row_id, r.import_batch_id, r.row_number, r.status,
               r.entity_type, r.entity_id, r.inventory_transaction_id,
               t.id AS txn_found, t.import_batch_id AS txn_batch_id,
               t.source_doc_type AS txn_source_type, t.source_doc_id AS txn_source_id,
               a.id AS adjustment_found, a.status AS adjustment_status,
               a.adjustment_source, a.posted_transaction_id AS adjustment_txn_id,
               a.import_batch_id AS adjustment_batch_id, a.import_batch_row_id AS adjustment_row_id
          FROM inventory_ledger.import_batch_row r
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id
          LEFT JOIN inventory_ledger.inventory_adjustment a
            ON a.tenant_id = r.tenant_id AND a.id = r.entity_id
         WHERE r.status = 'POSTED'
           AND ($1::uuid IS NULL OR r.tenant_id = $1::uuid)
           AND ({_POSTED_ROW_LINK_CONDITION})
         ORDER BY r.tenant_id, r.import_batch_id, r.row_number, r.id
         LIMIT $2
    """
    nonposted_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.import_batch_row r
         WHERE r.status <> 'POSTED'
           AND r.inventory_transaction_id IS NOT NULL
           AND ($1::uuid IS NULL OR r.tenant_id = $1::uuid)
    """
    nonposted_sample_sql = """
        SELECT r.tenant_id, r.id AS row_id, r.import_batch_id, r.row_number, r.status,
               r.inventory_transaction_id
          FROM inventory_ledger.import_batch_row r
         WHERE r.status <> 'POSTED'
           AND r.inventory_transaction_id IS NOT NULL
           AND ($1::uuid IS NULL OR r.tenant_id = $1::uuid)
         ORDER BY r.tenant_id, r.import_batch_id, r.row_number, r.id
         LIMIT $2
    """
    adj_count_sql = f"""
        SELECT count(*) AS violations
          FROM inventory_ledger.inventory_adjustment a
          LEFT JOIN inventory_ledger.import_batch_row r
            ON r.tenant_id = a.tenant_id AND r.id = a.import_batch_row_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = a.tenant_id AND t.id = a.posted_transaction_id
         WHERE a.adjustment_source = 'IMPORT'
           AND ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
           AND ({_IMPORT_ADJUSTMENT_CONDITION})
    """
    adj_sample_sql = f"""
        SELECT a.tenant_id, a.id AS adjustment_id, a.status, a.adjustment_source,
               a.posted_transaction_id, a.import_batch_id, a.import_batch_row_id,
               r.id AS row_found, r.status AS row_status,
               r.inventory_transaction_id AS row_txn_id, r.entity_id AS row_entity_id,
               t.id AS txn_found, t.import_batch_id AS txn_batch_id
          FROM inventory_ledger.inventory_adjustment a
          LEFT JOIN inventory_ledger.import_batch_row r
            ON r.tenant_id = a.tenant_id AND r.id = a.import_batch_row_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = a.tenant_id AND t.id = a.posted_transaction_id
         WHERE a.adjustment_source = 'IMPORT'
           AND ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
           AND ({_IMPORT_ADJUSTMENT_CONDITION})
         ORDER BY a.tenant_id, a.id
         LIMIT $2
    """
    non_import_links_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.inventory_adjustment a
         WHERE a.adjustment_source <> 'IMPORT'
           AND (a.import_batch_id IS NOT NULL OR a.import_batch_row_id IS NOT NULL)
           AND ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
    """
    non_import_links_sample_sql = """
        SELECT a.tenant_id, a.id AS adjustment_id, a.adjustment_source,
               a.import_batch_id, a.import_batch_row_id
          FROM inventory_ledger.inventory_adjustment a
         WHERE a.adjustment_source <> 'IMPORT'
           AND (a.import_batch_id IS NOT NULL OR a.import_batch_row_id IS NOT NULL)
           AND ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
         ORDER BY a.tenant_id, a.id
         LIMIT $2
    """
    txn_ref_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.inventory_transaction t
         WHERE t.import_batch_id IS NOT NULL
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND (
                t.source_doc_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT'
             OR NOT EXISTS (
                    SELECT 1 FROM inventory_ledger.import_batch_row r
                     WHERE r.tenant_id = t.tenant_id AND r.import_batch_id = t.import_batch_id
                       AND r.status = 'POSTED' AND r.inventory_transaction_id = t.id))
    """
    txn_ref_sample_sql = """
        SELECT t.tenant_id, t.id AS transaction_id, t.transaction_type, t.import_batch_id,
               t.source_doc_type, t.source_doc_id
          FROM inventory_ledger.inventory_transaction t
         WHERE t.import_batch_id IS NOT NULL
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND (
                t.source_doc_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT'
             OR NOT EXISTS (
                    SELECT 1 FROM inventory_ledger.import_batch_row r
                     WHERE r.tenant_id = t.tenant_id AND r.import_batch_id = t.import_batch_id
                       AND r.status = 'POSTED' AND r.inventory_transaction_id = t.id))
         ORDER BY t.tenant_id, t.id
         LIMIT $2
    """
    batch_sql = """
        WITH row_counts AS (
            SELECT tenant_id, import_batch_id,
                   COUNT(*) AS actual_rows,
                   COUNT(*) FILTER (WHERE status = 'POSTED') AS posted_rows,
                   COUNT(*) FILTER (WHERE status IN ('INVALID', 'FAILED')) AS failed_rows,
                   COUNT(*) FILTER (WHERE status = 'VALID') AS valid_rows,
                   COUNT(*) FILTER (WHERE status = 'PENDING') AS pending_rows
              FROM inventory_ledger.import_batch_row
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, import_batch_id
        )
        SELECT b.tenant_id, b.id AS batch_id, b.status, b.import_type,
               b.row_count, b.success_count, b.error_count,
               COALESCE(rc.actual_rows, 0) AS actual_rows,
               COALESCE(rc.posted_rows, 0) AS posted_rows,
               COALESCE(rc.failed_rows, 0) AS failed_rows,
               COALESCE(rc.valid_rows, 0) AS valid_rows,
               COALESCE(rc.pending_rows, 0) AS pending_rows
          FROM inventory_ledger.import_batch b
          LEFT JOIN row_counts rc
            ON rc.tenant_id = b.tenant_id AND rc.import_batch_id = b.id
         WHERE ($1::uuid IS NULL OR b.tenant_id = $1::uuid)
         ORDER BY b.tenant_id, b.id
    """
    posted_row = await _row(conn, posted_count_sql, tenant)
    assert posted_row is not None
    nonposted_row = await _row(conn, nonposted_sql, tenant)
    assert nonposted_row is not None
    adj_row = await _row(conn, adj_count_sql, tenant)
    assert adj_row is not None
    non_import_row = await _row(conn, non_import_links_sql, tenant)
    assert non_import_row is not None
    txn_row = await _row(conn, txn_ref_sql, tenant)
    assert txn_row is not None
    batch_rows = await _rows(conn, batch_sql, tenant)
    problem_counter: dict[str, int] = {}
    bad_batches: list[dict[str, Any]] = []
    unsupported_batches = 0
    for row in batch_rows:
        if str(row["import_type"]) not in IMPORT_SUPPORTED_TYPES:
            unsupported_batches += 1
        problems = _batch_problems(row)
        if problems:
            for problem in problems:
                problem_counter[problem] = problem_counter.get(problem, 0) + 1
            bad_batches.append(
                {
                    **_record(row),
                    "problems": problems,
                }
            )
    return {
        "components": [
            {
                "name": "posted_rows_real_txn_links",
                "gating": True,
                "violations": int(posted_row["violations"]),
                "metrics": {
                    "posted_rows_null_txn": int(posted_row["posted_rows_null_txn"]),
                    "posted_rows_missing_txn": int(posted_row["posted_rows_missing_txn"]),
                    "posted_rows_wrong_batch": int(posted_row["posted_rows_wrong_batch"]),
                    "posted_rows_wrong_source": int(posted_row["posted_rows_wrong_source"]),
                    "posted_rows_bad_entity": int(posted_row["posted_rows_bad_entity"]),
                    "posted_rows_missing_adjustment": int(posted_row["posted_rows_missing_adjustment"]),
                },
                "samples": await _samples(conn, posted_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "POSTED row -> non-null inventory_transaction_id -> real T-07 transaction with import_batch_id = row batch and source INVENTORY_ADJUSTMENT / row.entity_id; the adjustment is POSTED, source IMPORT, linked back to this row/batch and the same transaction.",
            },
            {
                "name": "nonposted_rows_without_txn",
                "gating": True,
                "violations": int(nonposted_row["violations"]),
                "metrics": {},
                "samples": await _samples(conn, nonposted_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "PENDING/VALID/INVALID/FAILED rows never carry inventory_transaction_id.",
            },
            {
                "name": "import_adjustment_identity",
                "gating": True,
                "violations": int(adj_row["violations"]) + int(non_import_row["violations"]),
                "metrics": {
                    "bad_import_adjustments": int(adj_row["violations"]),
                    "non_import_adjustments_with_import_links": int(non_import_row["violations"]),
                },
                "samples": (
                    await _samples(conn, adj_sample_sql, tenant=tenant, limit=sample_limit)
                    + await _samples(conn, non_import_links_sample_sql, tenant=tenant, limit=sample_limit)
                ),
                "note": "every IMPORT adjustment is POSTED and bound to one batch row whose POSTED link/txn matches; non-IMPORT adjustments carry no import links (also enforced by CHECKs).",
            },
            {
                "name": "batch_transaction_references",
                "gating": True,
                "violations": int(txn_row["violations"]),
                "metrics": {},
                "samples": await _samples(conn, txn_ref_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "a transaction carrying import_batch_id must be the INVENTORY_ADJUSTMENT transaction referenced by a POSTED row of that batch (count per batch = POSTED rows).",
            },
            {
                "name": "import_batch_invariants",
                "gating": True,
                "violations": len(bad_batches),
                "metrics": {
                    "batches_checked": len(batch_rows),
                    "bad_batches": len(bad_batches),
                    "problem_counts": dict(sorted(problem_counter.items())),
                    "unsupported_type_batches": unsupported_batches,
                },
                "samples": bad_batches[:sample_limit] if sample_limit > 0 else [],
                "note": "row_count/success_count/error_count recomputed from rows; POSTED iff all rows POSTED with a real txn; PARTIAL is either the validation mix (VALID+INVALID, no POSTED) or the posting mix (some POSTED, some not); FAILED has no POSTED rows; unsupported legacy types are allowed to sit unposted but never with POSTED rows.",
            },
        ],
        "notes": "C-12 follows the Phase 3B imports handoff (D-10): validate-stage PARTIAL (success_count=0 mix) and post-stage PARTIAL (0 < success_count < row_count) are both legal and are not flagged.",
    }


# --------------------------------------------------------------------------- C-13
async def check_c13(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    snapshot_count_sql = """
        WITH latest AS (
            SELECT DISTINCT ON (
                       tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id,
                       serial_id, inventory_status_id, ownership)
                   tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id,
                   serial_id, inventory_status_id, ownership, snapshot_qty, snapshot_at, id
              FROM counts.inventory_count_snapshot
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             ORDER BY tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id,
                      serial_id, inventory_status_id, ownership, snapshot_at DESC, id DESC
        )
        SELECT count(*) AS violations,
               count(*) FILTER (WHERE s.id IS NULL) AS missing_snapshot_rows,
               count(*) FILTER (WHERE s.id IS NOT NULL) AS snapshot_qty_mismatches
          FROM counts.inventory_count_line l
          LEFT JOIN latest s
            ON s.tenant_id = l.tenant_id AND s.inventory_count_id = l.inventory_count_id
           AND s.item_id = l.item_id AND s.location_id = l.location_id
           AND s.bin_id IS NOT DISTINCT FROM l.bin_id
           AND s.lot_id IS NOT DISTINCT FROM l.lot_id
           AND s.serial_id IS NOT DISTINCT FROM l.serial_id
           AND s.inventory_status_id = l.inventory_status_id AND s.ownership = l.ownership
         WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
           AND (s.id IS NULL OR s.snapshot_qty IS DISTINCT FROM l.snapshot_qty)
    """
    snapshot_sample_sql = """
        WITH latest AS (
            SELECT DISTINCT ON (
                       tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id,
                       serial_id, inventory_status_id, ownership)
                   tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id,
                   serial_id, inventory_status_id, ownership, snapshot_qty, snapshot_at, id
              FROM counts.inventory_count_snapshot
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             ORDER BY tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id,
                      serial_id, inventory_status_id, ownership, snapshot_at DESC, id DESC
        )
        SELECT l.tenant_id, l.inventory_count_id, l.id AS line_id,
               l.item_id, l.location_id, l.bin_id, l.lot_id, l.serial_id,
               l.inventory_status_id, l.ownership,
               l.snapshot_qty AS line_snapshot_qty,
               s.id AS latest_snapshot_id, s.snapshot_qty AS latest_snapshot_qty, s.snapshot_at
          FROM counts.inventory_count_line l
          LEFT JOIN latest s
            ON s.tenant_id = l.tenant_id AND s.inventory_count_id = l.inventory_count_id
           AND s.item_id = l.item_id AND s.location_id = l.location_id
           AND s.bin_id IS NOT DISTINCT FROM l.bin_id
           AND s.lot_id IS NOT DISTINCT FROM l.lot_id
           AND s.serial_id IS NOT DISTINCT FROM l.serial_id
           AND s.inventory_status_id = l.inventory_status_id AND s.ownership = l.ownership
         WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
           AND (s.id IS NULL OR s.snapshot_qty IS DISTINCT FROM l.snapshot_qty)
         ORDER BY l.tenant_id, l.inventory_count_id, l.id
         LIMIT $2
    """
    dims_sql = """
        SELECT count(*) AS snapshot_rows,
               count(*) FILTER (WHERE uom_id IS NULL) AS missing_uom_rows,
               count(*) FILTER (WHERE qty_class IS DISTINCT FROM 'ON_HAND') AS non_on_hand_qty_class_rows
          FROM counts.inventory_count_snapshot
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    dims_sample_sql = """
        SELECT tenant_id, id AS snapshot_id, inventory_count_id, item_id, location_id,
               uom_id, qty_class, snapshot_at
          FROM counts.inventory_count_snapshot
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND (uom_id IS NULL OR qty_class IS DISTINCT FROM 'ON_HAND')
         ORDER BY tenant_id, inventory_count_id, snapshot_at, id
         LIMIT $2
    """
    variance_sql = """
        WITH lines AS (
            SELECT c.tenant_id, c.id AS count_id, l.ownership, l.item_id, l.location_id,
                   l.inventory_status_id, l.lot_id, l.serial_id,
                   SUM(l.counted_qty - l.snapshot_qty) AS variance
              FROM counts.inventory_count c
              JOIN counts.inventory_count_line l
                ON l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id
             WHERE c.status = 'POSTED' AND l.counted_qty IS NOT NULL
               AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
             GROUP BY c.tenant_id, c.id, l.ownership, l.item_id, l.location_id,
                      l.inventory_status_id, l.lot_id, l.serial_id
        ),
        ledger AS (
            SELECT t.tenant_id, t.source_doc_id AS count_id,
                   CASE t.transaction_type WHEN 'T-20' THEN 'OWNED' ELSE 'CONSIGNED' END AS ownership,
                   tl.item_id, tl.location_id, tl.inventory_status_id, tl.lot_id, tl.serial_id,
                   SUM(tl.qty_base) AS qty
              FROM inventory_ledger.inventory_transaction t
              JOIN inventory_ledger.inventory_transaction_line tl
                ON tl.tenant_id = t.tenant_id AND tl.inventory_transaction_id = t.id
             WHERE t.source_doc_type = 'INVENTORY_COUNT'
               AND t.transaction_type IN ('T-20', 'T-23')
               AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
             GROUP BY t.tenant_id, t.source_doc_id, t.transaction_type,
                      tl.item_id, tl.location_id, tl.inventory_status_id, tl.lot_id, tl.serial_id
        )
        SELECT count(*) FILTER (WHERE ld.count_id IS NULL AND ln.variance <> 0) AS missing_variance_txn_rows,
               count(*) FILTER (WHERE ld.count_id IS NOT NULL AND ln.count_id IS NULL AND ld.qty <> 0) AS variance_txn_for_nonposted_count,
               count(*) FILTER (WHERE ld.count_id IS NOT NULL AND ln.count_id IS NOT NULL AND ld.qty IS DISTINCT FROM ln.variance) AS variance_qty_mismatches,
               count(*) AS violations
          FROM lines ln
          FULL JOIN ledger ld
            ON ld.tenant_id = ln.tenant_id AND ld.count_id = ln.count_id
           AND ld.ownership = ln.ownership AND ld.item_id = ln.item_id
           AND ld.location_id = ln.location_id AND ld.inventory_status_id = ln.inventory_status_id
           AND ld.lot_id IS NOT DISTINCT FROM ln.lot_id
           AND ld.serial_id IS NOT DISTINCT FROM ln.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(ln.tenant_id, ld.tenant_id) = $1::uuid)
           AND (
                (ld.count_id IS NULL AND ln.variance <> 0)
             OR (ld.count_id IS NOT NULL AND ln.count_id IS NULL AND ld.qty <> 0)
             OR (ld.count_id IS NOT NULL AND ln.count_id IS NOT NULL AND ld.qty IS DISTINCT FROM ln.variance)
           )
    """
    variance_sample_sql = """
        WITH lines AS (
            SELECT c.tenant_id, c.id AS count_id, l.ownership, l.item_id, l.location_id,
                   l.inventory_status_id, l.lot_id, l.serial_id,
                   SUM(l.counted_qty - l.snapshot_qty) AS variance
              FROM counts.inventory_count c
              JOIN counts.inventory_count_line l
                ON l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id
             WHERE c.status = 'POSTED' AND l.counted_qty IS NOT NULL
               AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
             GROUP BY c.tenant_id, c.id, l.ownership, l.item_id, l.location_id,
                      l.inventory_status_id, l.lot_id, l.serial_id
        ),
        ledger AS (
            SELECT t.tenant_id, t.source_doc_id AS count_id,
                   CASE t.transaction_type WHEN 'T-20' THEN 'OWNED' ELSE 'CONSIGNED' END AS ownership,
                   tl.item_id, tl.location_id, tl.inventory_status_id, tl.lot_id, tl.serial_id,
                   SUM(tl.qty_base) AS qty
              FROM inventory_ledger.inventory_transaction t
              JOIN inventory_ledger.inventory_transaction_line tl
                ON tl.tenant_id = t.tenant_id AND tl.inventory_transaction_id = t.id
             WHERE t.source_doc_type = 'INVENTORY_COUNT'
               AND t.transaction_type IN ('T-20', 'T-23')
               AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
             GROUP BY t.tenant_id, t.source_doc_id, t.transaction_type,
                      tl.item_id, tl.location_id, tl.inventory_status_id, tl.lot_id, tl.serial_id
        )
        SELECT COALESCE(ln.tenant_id, ld.tenant_id) AS tenant_id,
               COALESCE(ln.count_id, ld.count_id) AS count_id,
               COALESCE(ln.ownership, ld.ownership) AS ownership,
               COALESCE(ln.item_id, ld.item_id) AS item_id,
               COALESCE(ln.location_id, ld.location_id) AS location_id,
               COALESCE(ln.inventory_status_id, ld.inventory_status_id) AS inventory_status_id,
               COALESCE(ln.lot_id, ld.lot_id) AS lot_id,
               COALESCE(ln.serial_id, ld.serial_id) AS serial_id,
               ln.variance AS expected_variance, ld.qty AS ledger_variance_qty
          FROM lines ln
          FULL JOIN ledger ld
            ON ld.tenant_id = ln.tenant_id AND ld.count_id = ln.count_id
           AND ld.ownership = ln.ownership AND ld.item_id = ln.item_id
           AND ld.location_id = ln.location_id AND ld.inventory_status_id = ln.inventory_status_id
           AND ld.lot_id IS NOT DISTINCT FROM ln.lot_id
           AND ld.serial_id IS NOT DISTINCT FROM ln.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(ln.tenant_id, ld.tenant_id) = $1::uuid)
           AND (
                (ld.count_id IS NULL AND ln.variance <> 0)
             OR (ld.count_id IS NOT NULL AND ln.count_id IS NULL AND ld.qty <> 0)
             OR (ld.count_id IS NOT NULL AND ln.count_id IS NOT NULL AND ld.qty IS DISTINCT FROM ln.variance)
           )
         ORDER BY 1, 2, 3, 4, 5, 6, 7 NULLS LAST, 8 NULLS LAST
         LIMIT $2
    """
    orphan_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.inventory_transaction t
         WHERE t.source_doc_type = 'INVENTORY_COUNT'
           AND t.transaction_type IN ('T-20', 'T-23')
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND NOT EXISTS (
                SELECT 1 FROM counts.inventory_count c
                 WHERE c.tenant_id = t.tenant_id AND c.id = t.source_doc_id AND c.status = 'POSTED')
    """
    orphan_sample_sql = """
        SELECT t.tenant_id, t.id AS transaction_id, t.transaction_type,
               t.source_doc_id AS count_id, t.transaction_date
          FROM inventory_ledger.inventory_transaction t
         WHERE t.source_doc_type = 'INVENTORY_COUNT'
           AND t.transaction_type IN ('T-20', 'T-23')
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND NOT EXISTS (
                SELECT 1 FROM counts.inventory_count c
                 WHERE c.tenant_id = t.tenant_id AND c.id = t.source_doc_id AND c.status = 'POSTED')
         ORDER BY t.tenant_id, t.id
         LIMIT $2
    """
    no_lines_sql = """
        SELECT count(*) AS violations
          FROM counts.inventory_count c
         WHERE c.status = 'POSTED'
           AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
           AND NOT EXISTS (
                SELECT 1 FROM counts.inventory_count_line l
                 WHERE l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id)
    """
    no_lines_sample_sql = """
        SELECT c.tenant_id, c.id AS count_id, c.count_number, c.status, c.posted_transaction_id
          FROM counts.inventory_count c
         WHERE c.status = 'POSTED'
           AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
           AND NOT EXISTS (
                SELECT 1 FROM counts.inventory_count_line l
                 WHERE l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id)
         ORDER BY c.tenant_id, c.id
         LIMIT $2
    """
    uncounted_sql = """
        SELECT count(*) AS violations
          FROM counts.inventory_count c
          JOIN counts.inventory_count_line l
            ON l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id
         WHERE c.status = 'POSTED' AND l.counted_qty IS NULL
           AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
    """
    uncounted_sample_sql = """
        SELECT c.tenant_id, c.id AS count_id, c.count_number, l.id AS line_id,
               l.line_number, l.count_status, l.snapshot_qty, l.counted_qty
          FROM counts.inventory_count c
          JOIN counts.inventory_count_line l
            ON l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id
         WHERE c.status = 'POSTED' AND l.counted_qty IS NULL
           AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
         ORDER BY c.tenant_id, c.id, l.line_number, l.id
         LIMIT $2
    """
    null_txn_sql = """
        SELECT count(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM counts.inventory_count_line l
                    WHERE l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id
                      AND l.counted_qty IS NOT NULL AND l.counted_qty <> l.snapshot_qty
               )) AS nonzero_variance_null_txn,
               count(*) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM counts.inventory_count_line l
                    WHERE l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id
                      AND l.counted_qty IS NOT NULL AND l.counted_qty <> l.snapshot_qty
               )) AS zero_variance_null_txn
          FROM counts.inventory_count c
         WHERE c.status = 'POSTED' AND c.posted_transaction_id IS NULL
           AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
    """
    null_txn_sample_sql = """
        SELECT c.tenant_id, c.id AS count_id, c.count_number, c.status
          FROM counts.inventory_count c
         WHERE c.status = 'POSTED' AND c.posted_transaction_id IS NULL
           AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
           AND EXISTS (
                SELECT 1 FROM counts.inventory_count_line l
                 WHERE l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id
                   AND l.counted_qty IS NOT NULL AND l.counted_qty <> l.snapshot_qty)
         ORDER BY c.tenant_id, c.id
         LIMIT $2
    """
    snap_row = await _row(conn, snapshot_count_sql, tenant)
    assert snap_row is not None
    dims_row = await _row(conn, dims_sql, tenant)
    assert dims_row is not None
    variance_row = await _row(conn, variance_sql, tenant)
    assert variance_row is not None
    orphan_row = await _row(conn, orphan_sql, tenant)
    assert orphan_row is not None
    no_lines_row = await _row(conn, no_lines_sql, tenant)
    assert no_lines_row is not None
    uncounted_row = await _row(conn, uncounted_sql, tenant)
    assert uncounted_row is not None
    null_txn_row = await _row(conn, null_txn_sql, tenant)
    assert null_txn_row is not None
    dims_violations = int(dims_row["missing_uom_rows"]) + int(dims_row["non_on_hand_qty_class_rows"])
    return {
        "components": [
            {
                "name": "line_snapshot_vs_latest_revision",
                "gating": True,
                "violations": int(snap_row["violations"]),
                "metrics": {
                    "missing_snapshot_rows": int(snap_row["missing_snapshot_rows"]),
                    "snapshot_qty_mismatches": int(snap_row["snapshot_qty_mismatches"]),
                },
                "samples": await _samples(conn, snapshot_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "line.snapshot_qty must equal the latest snapshot at the line's position (tenant,count,item,location,bin,lot,serial,status,ownership); revision identity is snapshot_at (no revision column), so latest = max(snapshot_at), id tiebreak.",
            },
            {
                "name": "snapshot_dimensions",
                "gating": True,
                "violations": dims_violations,
                "metrics": {
                    "snapshot_rows": int(dims_row["snapshot_rows"]),
                    "missing_uom_rows": int(dims_row["missing_uom_rows"]),
                    "non_on_hand_qty_class_rows": int(dims_row["non_on_hand_qty_class_rows"]),
                },
                "samples": await _samples(conn, dims_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "count snapshots/positions are ON_HAND only (IN_TRANSIT is never counted) and new snapshots must carry a non-empty uom_id; historical NULL qty_class/uom rows are flagged here for an explicit exception/backfill, not silently accepted.",
            },
            {
                "name": "approved_variance_vs_t20_t23",
                "gating": True,
                "violations": int(variance_row["violations"]),
                "metrics": {
                    "missing_variance_txn_rows": int(variance_row["missing_variance_txn_rows"]),
                    "variance_txn_for_nonposted_count": int(variance_row["variance_txn_for_nonposted_count"]),
                    "variance_qty_mismatches": int(variance_row["variance_qty_mismatches"]),
                },
                "samples": await _samples(conn, variance_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "for POSTED counts, T-20 (OWNED) / T-23 (CONSIGNED) ledger line sums per (count,ownership,item,location,status,lot,serial) equal counted_qty - snapshot_qty grouped from the count lines; bin is covered by C-04/C-03. No T-20/T-23 may be sourced to a non-POSTED count.",
            },
            {
                "name": "count_variance_txn_source",
                "gating": True,
                "violations": int(orphan_row["violations"]),
                "metrics": {},
                "samples": await _samples(conn, orphan_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "every INVENTORY_COUNT-sourced T-20/T-23 resolves to a POSTED count (source_doc_id).",
            },
            {
                "name": "posted_count_has_lines",
                "gating": True,
                "violations": int(no_lines_row["violations"]),
                "metrics": {},
                "samples": await _samples(conn, no_lines_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "the delivered approval guard refuses an empty count scope, so a POSTED count without lines is illegal.",
            },
            {
                "name": "posted_count_lines_all_counted",
                "gating": True,
                "violations": int(uncounted_row["violations"]),
                "metrics": {},
                "samples": await _samples(conn, uncounted_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "the delivered approval guard refuses an uncounted line; a POSTED count with counted_qty IS NULL is illegal.",
            },
            {
                "name": "null_txn_zero_variance_policy",
                "gating": True,
                "violations": int(null_txn_row["nonzero_variance_null_txn"]),
                "metrics": {
                    "nonzero_variance_null_txn": int(null_txn_row["nonzero_variance_null_txn"]),
                    "zero_variance_null_txn": int(null_txn_row["zero_variance_null_txn"]),
                },
                "samples": await _samples(conn, null_txn_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "D-05: a POSTED count with NULL posted_transaction_id is legal ONLY when all lines have zero variance (zero-variance count posts no T-20/T-23). The zero-variance count is reported, not flagged.",
            },
        ],
        "notes": "The approval zero/negative on-hand guard is a runtime transition guard and cannot be inferred from final row state; it is covered by counts fixtures, not by this read-only check. Snapshot revision semantics remain snapshot_at-based (no revision column).",
    }


# --------------------------------------------------------------------------- C-14
_EXTRA_EXISTING_FK_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("inventory_ledger.inventory_transaction_line", "fk_line_txn", "inventory_transaction_id", "inventory_ledger.inventory_transaction"),
    ("inventory_ledger.inventory_transaction_detail", "fk_detail_line", "inventory_transaction_line_id", "inventory_ledger.inventory_transaction_line"),
    ("inventory_ledger.transfer_order_line", "fk_to_line_header", "transfer_order_id", "inventory_ledger.transfer_order"),
    ("inventory_ledger.inventory_worksheet_line", "fk_ws_line_header", "inventory_worksheet_id", "inventory_ledger.inventory_worksheet"),
    ("inventory_ledger.inventory_adjustment_line", "fk_adj_line_header", "inventory_adjustment_id", "inventory_ledger.inventory_adjustment"),
    ("inventory_ledger.import_batch_row", "fk_import_row_batch", "import_batch_id", "inventory_ledger.import_batch"),
    ("inventory_ledger.inventory_commitment_allocation", "fk_alloc_commitment", "commitment_id", "inventory_ledger.inventory_commitment"),
    ("inventory_ledger.inventory_transfer_line", "fk_transfer_line_header", "inventory_transfer_id", "inventory_ledger.inventory_transfer"),
    ("inventory_ledger.inventory_distribution_line", "fk_dist_line_header", "inventory_distribution_id", "inventory_ledger.inventory_distribution"),
    ("counts.inventory_count_line", "fk_inventory_count_line_count", "inventory_count_id", "counts.inventory_count"),
    ("counts.inventory_count_line", "fk_bin_bin_id", "bin_id", "traceability.bin"),
    ("counts.inventory_count_line", "fk_inventory_status_inventory_status_id", "inventory_status_id", "traceability.inventory_status"),
    ("counts.inventory_count_line", "fk_item_item_id", "item_id", "item_master.item"),
    ("counts.inventory_count_line", "fk_location_location_id", "location_id", "traceability.location"),
    ("counts.inventory_count_line", "fk_lot_lot_id", "lot_id", "traceability.lot"),
    ("counts.inventory_count_line", "fk_serial_number_serial_id", "serial_id", "traceability.serial_number"),
    ("counts.inventory_count_line", "fk_uom_uom_id", "uom_id", "item_master.uom"),
    ("counts.inventory_count_snapshot", "fk_inventory_count_snapshot_count", "inventory_count_id", "counts.inventory_count"),
    ("counts.inventory_count_snapshot", "fk_bin_bin_id", "bin_id", "traceability.bin"),
    ("counts.inventory_count_snapshot", "fk_inventory_status_inventory_status_id", "inventory_status_id", "traceability.inventory_status"),
    ("counts.inventory_count_snapshot", "fk_item_item_id", "item_id", "item_master.item"),
    ("counts.inventory_count_snapshot", "fk_location_location_id", "location_id", "traceability.location"),
    ("counts.inventory_count_snapshot", "fk_lot_lot_id", "lot_id", "traceability.lot"),
    ("counts.inventory_count_snapshot", "fk_serial_number_serial_id", "serial_id", "traceability.serial_number"),
    ("counts.inventory_count_snapshot", "fk_uom_uom_id", "uom_id", "item_master.uom"),
)

#: 0037 stage-link FKs declared inline in the migration DDL (not in a NEW_FKS constant).
_STAGE_LINK_FK_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("inventory_ledger.transfer_order_stage_link", "fk_to_stage_order", "transfer_order_id", "inventory_ledger.transfer_order"),
    ("inventory_ledger.transfer_order_stage_link", "fk_to_stage_line", "transfer_order_line_id", "inventory_ledger.transfer_order_line"),
    ("inventory_ledger.transfer_order_stage_link", "fk_transfer_order_stage_link_inventory_transaction_id", "inventory_transaction_id", "inventory_ledger.inventory_transaction"),
)

#: Non-composite expected FKs (presence only; tenant FK has no single local/tenant pair shape).
_NONCOMPOSITE_EXPECTED_FKS: tuple[tuple[str, str], ...] = (
    ("inventory_ledger.transfer_order_stage_link", "fk_transfer_order_stage_link_tenant"),
)

_EXPECTED_FK_CACHE: list[dict[str, str]] | None = None


def _load_migration_module(filename: str, alias: str) -> Any:
    path = VERSIONS_DIR / filename
    if not path.is_file():
        raise ToolError(f"migration file not found: {path}")
    spec = importlib.util.spec_from_file_location(alias, path)
    if spec is None or spec.loader is None:
        raise ToolError(f"cannot load migration module {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


def expected_fk_specs() -> list[dict[str, str]]:
    """Expected composite FKs for C-14 from the model appendix + the head migrations' constants.

    Sources: `inventory-data-model.json` migration-only appendix (43), migration 0035's C-14/systematic
    NEW_FKS (33), 0037 holder + stage-link FKs (4), 0038 import link FKs (4), plus the key existing
    line/detail/count FKs that must remain installed.
    """
    global _EXPECTED_FK_CACHE
    if _EXPECTED_FK_CACHE is not None:
        return _EXPECTED_FK_CACHE
    specs: list[dict[str, str]] = []

    def add(child: str, name: str, column: str, target: str, source: str) -> None:
        for existing in specs:
            if existing["child"] == child and existing["name"] == name:
                if (existing["column"], existing["target"]) != (column, target):
                    raise ToolError(
                        f"conflicting expected FK {child}.{name}: "
                        f"{existing['column']}->{existing['target']} vs {column}->{target}"
                    )
                return
        specs.append(
            {"child": child, "name": name, "column": column, "target": target, "source": source}
        )

    try:
        model = json.loads(DEFAULT_MODEL.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f"cannot read expected model {DEFAULT_MODEL}: {exc}") from exc
    for row in (model.get("foreign_key_appendix") or {}).get("migration_only_fks", []):
        local_columns = [column for column in row["child_columns"] if column != "tenant_id"]
        if len(local_columns) != 1 or tuple(row.get("target_columns") or ()) != ("tenant_id", "id"):
            raise ToolError(f"unexpected migration-only FK shape: {row.get('name')!r}")
        add(row["child_table"], row["name"], local_columns[0], row["target_table"], "model:migration_only_fks")

    migration_35 = _load_migration_module("0035_fields_fks_identity.py", "phase3_checks_migration_0035")
    for child, name, column, target in migration_35.NEW_FKS:
        add(child, name, column, target, "migration:0035 NEW_FKS")
    migration_37 = _load_migration_module("0037_transfer_stage_links.py", "phase3_checks_migration_0037")
    holder_fk = tuple(migration_37.HOLDER_FK)
    add(holder_fk[0], holder_fk[1], holder_fk[2], holder_fk[3], "migration:0037 HOLDER_FK")
    for child, name, column, target in _STAGE_LINK_FK_SPECS:
        add(child, name, column, target, "migration:0037 stage-link DDL")
    migration_38 = _load_migration_module("0038_import_batch_links.py", "phase3_checks_migration_0038")
    for child, name, column, target in migration_38.NEW_FKS:
        add(child, name, column, target, "migration:0038 NEW_FKS")
    for child, name, column, target in _EXTRA_EXISTING_FK_SPECS:
        add(child, name, column, target, "existing metadata/DLL FK")

    _EXPECTED_FK_CACHE = specs
    return specs


async def check_c14(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    specs = expected_fk_specs()
    installed_sql = """
        SELECT n.nspname || '.' || c.relname AS child, con.conname AS name,
               con.convalidated AS validated
          FROM pg_constraint con
          JOIN pg_class c ON c.oid = con.conrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE con.contype = 'f'
    """
    installed_rows = await _rows(conn, installed_sql)
    installed = {(str(row["child"]), str(row["name"])): bool(row["validated"]) for row in installed_rows}
    missing: list[dict[str, Any]] = []
    unvalidated: list[dict[str, Any]] = []
    for spec in specs:
        key = (spec["child"], spec["name"])
        if key not in installed:
            missing.append(dict(spec))
        elif not installed[key]:
            unvalidated.append(dict(spec))
    for child, name in _NONCOMPOSITE_EXPECTED_FKS:
        if (child, name) not in installed:
            missing.append({"child": child, "name": name, "column": "(tenant_id)", "target": "platform.tenant", "source": "migration:0037 stage-link DDL"})
        elif not installed[(child, name)]:
            unvalidated.append({"child": child, "name": name, "column": "(tenant_id)", "target": "platform.tenant", "source": "migration:0037 stage-link DDL"})

    orphan_total = 0
    orphan_by_relation: list[dict[str, Any]] = []
    for spec in specs:
        child = _quote_qualified(spec["child"])
        target = _quote_qualified(spec["target"])
        column = quote_ident(spec["column"])
        sql = f"""
            SELECT count(*) AS orphans
              FROM {child} c
             WHERE c.{column} IS NOT NULL
               AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
               AND NOT EXISTS (
                    SELECT 1 FROM {target} t
                     WHERE t.tenant_id = c.tenant_id AND t.id = c.{column})
        """
        row = await _row(conn, sql, tenant)
        count = int(row["orphans"]) if row is not None else 0
        if count:
            orphan_total += count
            orphan_by_relation.append(
                {"child": spec["child"], "name": spec["name"], "column": spec["column"], "target": spec["target"], "orphans": count}
            )
    orphan_by_relation.sort(key=lambda item: (-int(item["orphans"]), item["child"], item["name"]))
    fk_violations = len(missing) + len(unvalidated)
    return {
        "components": [
            {
                "name": "expected_fks_installed_validated",
                "gating": True,
                "violations": fk_violations,
                "metrics": {
                    "expected_composite_fks": len(specs),
                    "expected_noncomposite_fks": len(_NONCOMPOSITE_EXPECTED_FKS),
                    "missing_fks": len(missing),
                    "unvalidated_fks": len(unvalidated),
                    "installed_fk_rows_seen": len(installed),
                },
                "samples": (missing + unvalidated)[:sample_limit] if sample_limit > 0 else [],
                "note": "expected set = 43 migration-only appendix FKs + 0035 C-14/systematic NEW_FKS + 0037 stage-link/holder FKs + 0038 import-link FKs + key existing line/detail/count FKs; every expected constraint must be installed and validated (convalidated).",
            },
            {
                "name": "composite_fk_orphans",
                "gating": True,
                "violations": orphan_total,
                "metrics": {
                    "relations_checked": len(specs),
                    "orphan_total": orphan_total,
                    "relations_with_orphans": len(orphan_by_relation),
                },
                "samples": orphan_by_relation[:sample_limit] if sample_limit > 0 else [],
                "note": "tenant-aware NOT EXISTS scan for every expected (tenant_id, local_col) -> (tenant_id, id) FK. Installed validated FKs make this zero by construction; the scan independently reports row data and also works while diagnosing a missing FK.",
            },
        ]
    }


# --------------------------------------------------------------------------- C-16
@dataclass(frozen=True)
class PartitionParent:
    relation: str
    date_column: str
    min_months: int
    required_start: tuple[int, int] | None = None
    required_end: tuple[int, int] | None = None

    @property
    def window_policy(self) -> str:
        """``fixed_minimum`` (must cover a fixed absolute window) or ``anchored_minimum``."""
        if self.required_start is not None and self.required_end is not None:
            return "fixed_minimum"
        return "anchored_minimum"


PARTITION_PARENTS: tuple[PartitionParent, ...] = (
    PartitionParent(
        "costing.cost_ledger_entry",
        "effective_date",
        24,
        required_start=(2026, 1),
        required_end=(2027, 12),
    ),
    PartitionParent(
        "costing.cost_layer_consumption",
        "created_at",
        24,
        required_start=(2026, 1),
        required_end=(2027, 12),
    ),
    PartitionParent(
        "traceability.serial_number_history",
        "occurred_at",
        6,
    ),
    PartitionParent(
        "platform.audit_event",
        "occurred_at",
        4,
    ),
    PartitionParent(
        "platform.outbox_event",
        "occurred_at",
        4,
    ),
    PartitionParent(
        "replenishment.demand_history",
        "bucket_date",
        24,
        required_start=(2026, 1),
        required_end=(2027, 12),
    ),
)

_BOUND_MONTH = re.compile(r"FROM \('(\d{4})-(\d{2})-\d{2}")
_BOUND_MONTH_TO = re.compile(r"TO \('(\d{4})-(\d{2})-\d{2}")


def _next_month(ym: tuple[int, int]) -> tuple[int, int]:
    year, month = ym
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _ym_text(ym: tuple[int, int]) -> str:
    return f"{ym[0]:04d}-{ym[1]:02d}"


def _parse_partition_bound(bound: str) -> tuple[tuple[int, int], tuple[int, int]] | None:
    start = _BOUND_MONTH.search(bound or "")
    end = _BOUND_MONTH_TO.search(bound or "")
    if start is None or end is None:
        return None
    return ((int(start.group(1)), int(start.group(2))), (int(end.group(1)), int(end.group(2))))


async def check_c16(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    partition_sql = """
        SELECT pn.nspname AS parent_schema, p.relname AS parent_name,
               c.relname AS partition_name,
               pg_get_expr(c.relpartbound, c.oid) AS bound
          FROM pg_inherits i
          JOIN pg_class c ON c.oid = i.inhrelid
          JOIN pg_class p ON p.oid = i.inhparent
          JOIN pg_namespace pn ON pn.oid = p.relnamespace
         WHERE pn.nspname || '.' || p.relname = ANY($1::text[])
         ORDER BY 1, 2, 3
    """
    parent_names = [parent.relation for parent in PARTITION_PARENTS]
    partition_rows = await _rows(conn, partition_sql, parent_names)
    by_parent: dict[str, list[Mapping[str, Any]]] = {name: [] for name in parent_names}
    for row in partition_rows:
        key = f"{row['parent_schema']}.{row['parent_name']}"
        by_parent.setdefault(key, []).append(row)

    problems: list[dict[str, Any]] = []
    parent_metrics: dict[str, Any] = {}
    default_targets: list[tuple[str, str, str]] = []  # (parent, schema, partition)
    row_ranges: dict[str, Any] = {}
    serial_window: dict[str, Any] | None = None
    current_ym = (datetime.now(UTC).year, datetime.now(UTC).month)

    for parent in PARTITION_PARENTS:
        rows = by_parent.get(parent.relation, [])
        defaults = [row for row in rows if str(row["bound"]).strip().upper() == "DEFAULT"]
        months: list[tuple[tuple[int, int], tuple[int, int], str]] = []
        bad_bounds: list[str] = []
        for row in rows:
            if str(row["bound"]).strip().upper() == "DEFAULT":
                continue
            parsed = _parse_partition_bound(str(row["bound"]))
            if parsed is None:
                bad_bounds.append(str(row["partition_name"]))
                continue
            months.append((parsed[0], parsed[1], str(row["partition_name"])))
        months.sort(key=lambda item: item[0])

        if len(defaults) != 1:
            problems.append({"parent": parent.relation, "problem": "default_partition_count", "count": len(defaults)})
        elif len(defaults) == 1:
            default_targets.append(
                (parent.relation, str(defaults[0]["parent_schema"]), str(defaults[0]["partition_name"]))
            )
        if bad_bounds:
            problems.append({"parent": parent.relation, "problem": "unparseable_bound", "partitions": bad_bounds})
        if len(months) < parent.min_months:
            problems.append(
                {
                    "parent": parent.relation,
                    "problem": "minimum_coverage",
                    "required_months": parent.min_months,
                    "actual_months": len(months),
                }
            )
        for index, (start_ym, end_ym, name) in enumerate(months):
            if _next_month(start_ym) != end_ym:
                problems.append(
                    {"parent": parent.relation, "problem": "bound_not_one_month", "partition": name, "from": _ym_text(start_ym), "to": _ym_text(end_ym)}
                )
            if index > 0:
                prev = months[index - 1]
                if prev[1] != start_ym:
                    problems.append(
                        {"parent": parent.relation, "problem": "gap_or_overlap", "previous": prev[2], "current": name}
                    )
        extensions: list[str] = []
        if parent.required_start is not None and parent.required_end is not None:
            covers_start = bool(months) and months[0][0] <= parent.required_start
            covers_end = bool(months) and months[-1][0] >= parent.required_end
            if not (covers_start and covers_end):
                problems.append(
                    {
                        "parent": parent.relation,
                        "problem": "window_coverage",
                        "required_start": _ym_text(parent.required_start),
                        "required_end": _ym_text(parent.required_end),
                        "actual_start": _ym_text(months[0][0]) if months else None,
                        "actual_end": _ym_text(months[-1][0]) if months else None,
                    }
                )
            # Maintenance-created months before the required start or after the required end are
            # accepted extensions (contiguity / one-month bounds are still enforced above).
            extensions = [
                _ym_text(start_ym)
                for start_ym, _end_ym, _name in months
                if start_ym < parent.required_start or start_ym > parent.required_end
            ]
        parent_metrics[parent.relation] = {
            "month_partitions": len(months),
            "default_partitions": len(defaults),
            "first_month": _ym_text(months[0][0]) if months else None,
            "last_month": _ym_text(months[-1][0]) if months else None,
            "date_column": parent.date_column,
            "minimum_months": parent.min_months,
            "window_policy": parent.window_policy,
            "required_start": _ym_text(parent.required_start) if parent.required_start is not None else None,
            "required_end": _ym_text(parent.required_end) if parent.required_end is not None else None,
            "extensions": extensions,
            "extension_count": len(extensions),
        }
        if parent.relation == "traceability.serial_number_history":
            serial_window = {
                "months": len(months),
                "start": _ym_text(months[0][0]) if months else None,
                "end": _ym_text(months[-1][0]) if months else None,
                "covers_current_month": any(
                    start_ym <= current_ym < end_ym for start_ym, end_ym, _name in months
                ),
                "minimum_months": parent.min_months,
                "note": "serial partition window is anchored at migration month: at least 6 contiguous months are required; maintenance extensions are accepted and reported, not compared to the wall clock.",
            }
        # Tenant-scoped row range + DEFAULT rows (rows outside the named partitions land in DEFAULT).
        parent_q = _quote_qualified(parent.relation)
        column_q = quote_ident(parent.date_column)
        range_sql = (
            f"SELECT min({column_q})::text AS min_value, max({column_q})::text AS max_value"
            f" FROM {parent_q} WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)"
        )
        range_row = await _row(conn, range_sql, tenant)
        range_metrics: dict[str, Any] = {
            "min": range_row["min_value"] if range_row is not None else None,
            "max": range_row["max_value"] if range_row is not None else None,
        }
        if len(defaults) == 1:
            default_q = _quote_qualified(f"{defaults[0]['parent_schema']}.{defaults[0]['partition_name']}")
            default_sql = (
                f"SELECT count(*) AS rows_in_default FROM {default_q}"
                " WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)"
            )
            default_row = await _row(conn, default_sql, tenant)
            count = int(default_row["rows_in_default"]) if default_row is not None else 0
            range_metrics["rows_in_default"] = count
            if count:
                problems.append(
                    {"parent": parent.relation, "problem": "rows_outside_partitions", "rows_in_default": count}
                )
        row_ranges[parent.relation] = range_metrics

    default_row_count = sum(int(item.get("rows_in_default") or 0) for item in row_ranges.values())
    default_metrics = {
        parent: {"default_partition": partition, "rows_in_default": int(row_ranges.get(parent, {}).get("rows_in_default") or 0)}
        for parent, _schema, partition in default_targets
    }
    range_report = {
        parent.relation: {
            **row_ranges.get(parent.relation, {}),
            "partition_window": parent_metrics.get(parent.relation),
        }
        for parent in PARTITION_PARENTS
    }
    return {
        "components": [
            {
                "name": "partition_coverage",
                "gating": True,
                "violations": len([p for p in problems if p["problem"] != "rows_outside_partitions"]),
                "metrics": {
                    "parents_checked": len(PARTITION_PARENTS),
                    "total_partitions_seen": len(partition_rows),
                    "minimum_expected_partitions": sum(parent.min_months for parent in PARTITION_PARENTS) + len(PARTITION_PARENTS),
                    "coverage_policy": "minimum",
                    "by_parent": parent_metrics,
                    "serial_window": serial_window,
                },
                "samples": [p for p in problems if p["problem"] != "rows_outside_partitions"][:sample_limit] if sample_limit > 0 else [],
                "note": "All 6 parents must have one DEFAULT partition and contiguous one-month bounds. Fixed-window parents (2 costing + replenishment demand_history) must cover at least 2026-01..2027-12 (24 months each); migration-anchored parents require at least 6 (serial_history) or 4 (audit_event/outbox_event) contiguous months. Maintenance extensions are accepted; gaps/overlaps, bad bounds, missing minimum coverage and missing/duplicate DEFAULT still fail. Minimum total on a fresh rebuild: 92 partitions (86 month + 6 DEFAULT).",
            },
            {
                "name": "rows_outside_partitions",
                "gating": True,
                "violations": default_row_count,
                "metrics": {
                    "rows_in_default_total": default_row_count,
                    "by_parent": default_metrics,
                },
                "samples": [p for p in problems if p["problem"] == "rows_outside_partitions"][:sample_limit] if sample_limit > 0 else [],
                "note": "a row whose partition key falls outside the named month partitions lands in the DEFAULT partition; any DEFAULT row is outside-partition data and fails C-16.",
            },
            {
                "name": "row_ranges_report",
                "gating": False,
                "violations": 0,
                "metrics": {
                    "by_parent": range_report,
                    "current_month": _ym_text(current_ym),
                },
                "samples": [],
                "note": "REPORT ONLY: min/max partition-key values per parent (tenant-scoped) and the migration-anchored serial window; C-16 does not gate against the wall clock. Fixed-window extensions created by maintenance are accepted as contiguous supersets of the required 2026-01..2027-12 baseline.",
            },
        ],
        "notes": "C-16 is catalog coverage + DEFAULT-partition rows; it does not itself extend partitions. Policy is minimum coverage: fixed-window parents must cover 2026-01..2027-12; anchored parents need at least their migration-anchored minimum; extensions created by partition maintenance (0043 functions / jobs) are accepted while gaps, overlaps, bad bounds, missing minimum coverage and DEFAULT rows still fail.",
    }


# --------------------------------------------------------------------------- C-17
async def check_c17(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    components: list[dict[str, Any]] = []
    rules_checked = 0
    rows_checked = 0
    illegal_rows = 0
    extension_allowed: list[str] = []
    declared_only_allowed: list[str] = []
    for rule in ALLOWED_STATES:
        relation = _quote_qualified(rule.relation)
        column = quote_ident(rule.column)
        rows = await _rows(
            conn,
            f"SELECT {column} AS state, count(*) AS n FROM {relation}"
            " WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)"
            f" GROUP BY {column}",
            tenant,
        )
        state_counts: dict[str, int] = {}
        illegal: dict[str, int] = {}
        total = 0
        for row in rows:
            state_raw = row["state"]
            state = "<NULL>" if state_raw is None else str(state_raw)
            count = int(row["n"])
            total += count
            state_counts[state] = count
            if state_raw is None or str(state_raw) not in rule.allowed:
                illegal[state] = count
        violations = sum(illegal.values())
        rules_checked += 1
        rows_checked += total
        illegal_rows += violations
        if violations and sample_limit > 0:
            sample_rows = await _rows(
                conn,
                f"SELECT id::text AS row_id, {column} AS state FROM {relation}"
                " WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)"
                f" AND ({column} IS NULL OR NOT ({column} = ANY($2::text[])))"
                " ORDER BY id LIMIT $3",
                tenant,
                list(rule.allowed),
                sample_limit,
            )
            samples = [_record(row) for row in sample_rows]
        else:
            samples = []
        components.append(
            {
                "name": f"state:{rule.relation}.{rule.column}",
                "gating": True,
                "violations": violations,
                "metrics": {
                    "rows": total,
                    "counts_by_state": dict(sorted(state_counts.items())),
                    "illegal_counts_by_state": dict(sorted(illegal.items())),
                    "allowed_states": list(rule.allowed),
                    "extension_states_allowed": list(rule.extension_states),
                    "declared_only_states_allowed": list(rule.declared_only_states),
                    "basis": rule.basis,
                    "source": rule.source,
                },
                "samples": samples,
                "note": rule.notes or "Explicit allowed set from the repo state machine / writer / DB CHECK; not a NetSuite parity claim.",
            }
        )
    extension_allowed = sorted({state for rule in ALLOWED_STATES for state in rule.extension_states})
    declared_only_allowed = sorted({state for rule in ALLOWED_STATES for state in rule.declared_only_states})

    # transfer_order_line has no status column: audit the writer-derived lifecycle state.
    line_sql = """
        SELECT l.tenant_id, l.id AS line_id, l.transfer_order_id, l.line_number, l.item_id,
               l.qty_requested, l.qty_fulfilled, l.qty_received, l.qty_in_transit,
               l.qty_closed, l.is_closed, o.status AS order_status
          FROM inventory_ledger.transfer_order_line l
          JOIN inventory_ledger.transfer_order o
            ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
         WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
         ORDER BY l.tenant_id, l.transfer_order_id, l.line_number, l.id
    """
    line_rows = await _rows(conn, line_sql, tenant)
    line_state_counts: dict[str, int] = {}
    line_illegal: list[dict[str, Any]] = []
    for row in line_rows:
        derived = classify_transfer_line_state(
            row["qty_requested"],
            row["qty_fulfilled"],
            row["qty_received"],
            row["qty_closed"],
            row["is_closed"],
        )
        key = derived or "ILLEGAL"
        line_state_counts[key] = line_state_counts.get(key, 0) + 1
        if derived is None:
            line_illegal.append(_record(row))
    components.append(
        {
            "name": "derived_state:inventory_ledger.transfer_order_line",
            "gating": True,
            "violations": len(line_illegal),
            "metrics": {
                "rows": len(line_rows),
                "counts_by_state": dict(sorted(line_state_counts.items())),
                "allowed_states": list(TRANSFER_LINE_DERIVED_STATES),
                "extension_states_allowed": ["CANCELLED_DRAFT"],
                "basis": "writer-derived (no status column)",
                "source": "transfer_order_line quantities vs delivered fulfil/receive/close/cancel writers (D-04 whole-line, G-14 qty_closed)",
            },
            "samples": line_illegal[:sample_limit] if sample_limit > 0 else [],
            "note": "Derived from (qty_fulfilled, qty_received, qty_closed, is_closed): OPEN, IN_TRANSIT, RECEIVED_OPEN, RECEIVED_CLOSED, SHORT_CLOSED, CANCELLED_DRAFT. CANCELLED_DRAFT is the known extension for a draft-cancelled order (is_closed=true, no qty movement). Any other quantity/flag combination is flagged as illegal/unknown. C-18 stage links are not evaluated here.",
        }
    )
    total_illegal = illegal_rows + len(line_illegal)
    return {
        "components": components,
        "metrics": {
            "rules_checked": rules_checked,
            "state_rule_rows_checked": rows_checked,
            "state_rule_illegal_rows": illegal_rows,
            "derived_transfer_line_rows": len(line_rows),
            "derived_transfer_line_illegal_rows": len(line_illegal),
            "illegal_rows_total": total_illegal,
            "extension_states_allowed": extension_allowed,
            "declared_only_states_allowed": declared_only_allowed,
            "allowed_state_sets": len(ALLOWED_STATES),
            "note": "Reachable = engine-declared vs delivered is stated in per-rule basis/source/declared_only metadata; extension/declared-only states are allowed, never classified illegal. Unknown values outside the allowed sets fail.",
        },
        "notes": "Explicit allowed sets from the repo's state machines, writers and DB CHECKs; this is not a NetSuite state-label parity claim. CANCELLED (counts), PARTIALLY_RECEIVED (in_transit) and CANCELLED_DRAFT (TO line) are known legal extension/declared-only states.",
    }


# --------------------------------------------------------------------------- C-07
async def check_c07(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    alloc_sql = """
        WITH alloc AS (
            SELECT tenant_id, commitment_id,
                   COALESCE(SUM(qty) FILTER (WHERE released_at IS NULL), 0) AS active_qty,
                   COUNT(*) FILTER (WHERE released_at IS NULL) AS active_rows,
                   COUNT(*) AS allocation_rows,
                   COUNT(*) FILTER (WHERE qty <= 0) AS nonpositive_rows
              FROM inventory_ledger.inventory_commitment_allocation
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, commitment_id
        ),
        comm AS (
            SELECT tenant_id, id AS commitment_id, item_id, location_id, inventory_status_id,
                   ownership, status, qty_committed, qty_fulfilled, released_qty, qty_backordered,
                   GREATEST(qty_committed - qty_fulfilled - released_qty, 0) AS outstanding
              FROM inventory_ledger.inventory_commitment
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
        )
        SELECT count(*) FILTER (WHERE COALESCE(a.active_qty, 0) > c.outstanding) AS over_allocated,
               count(*) FILTER (
                   WHERE c.qty_backordered IS DISTINCT FROM
                         GREATEST(c.outstanding - COALESCE(a.active_qty, 0), 0)
               ) AS backordered_formula_mismatches,
               count(*) FILTER (
                   WHERE c.status IN ('FULFILLED', 'RELEASED') AND COALESCE(a.active_qty, 0) <> 0
               ) AS terminal_with_active_allocations,
               COALESCE(SUM(COALESCE(a.nonpositive_rows, 0)), 0) AS nonpositive_allocation_rows,
               count(*) AS commitments_checked,
               COALESCE(SUM(COALESCE(a.allocation_rows, 0)), 0) AS allocation_rows,
               COALESCE(SUM(COALESCE(a.active_rows, 0)), 0) AS active_allocation_rows,
               COALESCE(SUM(COALESCE(a.active_qty, 0)), 0) AS active_allocated_qty
          FROM comm c
          LEFT JOIN alloc a
            ON a.tenant_id = c.tenant_id AND a.commitment_id = c.commitment_id
    """
    alloc_sample_sql = """
        WITH alloc AS (
            SELECT tenant_id, commitment_id,
                   COALESCE(SUM(qty) FILTER (WHERE released_at IS NULL), 0) AS active_qty,
                   COUNT(*) FILTER (WHERE released_at IS NULL) AS active_rows
              FROM inventory_ledger.inventory_commitment_allocation
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, commitment_id
        ),
        comm AS (
            SELECT tenant_id, id AS commitment_id, status, qty_committed, qty_fulfilled,
                   released_qty, qty_backordered,
                   GREATEST(qty_committed - qty_fulfilled - released_qty, 0) AS outstanding
              FROM inventory_ledger.inventory_commitment
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
        )
        SELECT c.tenant_id, c.commitment_id, c.status, c.qty_committed, c.qty_fulfilled, c.released_qty,
               c.qty_backordered, c.outstanding, COALESCE(a.active_qty, 0) AS active_allocated_qty,
               COALESCE(a.active_rows, 0) AS active_rows,
               COALESCE(a.active_qty, 0) > c.outstanding AS over_allocated,
               (c.qty_backordered IS DISTINCT FROM
                GREATEST(c.outstanding - COALESCE(a.active_qty, 0), 0)) AS backordered_formula_mismatch
          FROM comm c
          LEFT JOIN alloc a
            ON a.tenant_id = c.tenant_id AND a.commitment_id = c.commitment_id
         WHERE COALESCE(a.active_qty, 0) > c.outstanding
            OR c.qty_backordered IS DISTINCT FROM
               GREATEST(c.outstanding - COALESCE(a.active_qty, 0), 0)
            OR (c.status IN ('FULFILLED', 'RELEASED') AND COALESCE(a.active_qty, 0) <> 0)
         ORDER BY c.tenant_id, c.commitment_id
         LIMIT $2
    """
    serial_dup_sql = """
        WITH dupes AS (
            SELECT tenant_id, serial_id, COUNT(*) AS active_rows
              FROM inventory_ledger.inventory_commitment_allocation
             WHERE serial_id IS NOT NULL AND released_at IS NULL
               AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, serial_id
            HAVING COUNT(*) > 1
        )
        SELECT count(*) AS duplicate_serial_groups,
               COALESCE(SUM(active_rows - 1), 0) AS duplicate_serial_rows
          FROM dupes
    """
    serial_dup_sample_sql = """
        SELECT tenant_id, serial_id, COUNT(*) AS active_rows
          FROM inventory_ledger.inventory_commitment_allocation
         WHERE serial_id IS NOT NULL AND released_at IS NULL
           AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
         GROUP BY tenant_id, serial_id
        HAVING COUNT(*) > 1
         ORDER BY tenant_id, serial_id
         LIMIT $2
    """
    alloc_row = await _row(conn, alloc_sql, tenant)
    assert alloc_row is not None
    serial_row = await _row(conn, serial_dup_sql, tenant)
    assert serial_row is not None
    alloc_violations = (
        int(alloc_row["over_allocated"])
        + int(alloc_row["backordered_formula_mismatches"])
        + int(alloc_row["nonpositive_allocation_rows"])
    )
    return {
        "components": [
            {
                "name": "allocation_bounds_and_backorder",
                "gating": True,
                "violations": alloc_violations,
                "metrics": {
                    "commitments_checked": int(alloc_row["commitments_checked"]),
                    "allocation_rows": int(alloc_row["allocation_rows"]),
                    "active_allocation_rows": int(alloc_row["active_allocation_rows"]),
                    "active_allocated_qty": _jsonable(alloc_row["active_allocated_qty"]),
                    "over_allocated": int(alloc_row["over_allocated"]),
                    "backordered_formula_mismatches": int(alloc_row["backordered_formula_mismatches"]),
                    "terminal_with_active_allocations": int(alloc_row["terminal_with_active_allocations"]),
                    "nonpositive_allocation_rows": int(alloc_row["nonpositive_allocation_rows"]),
                },
                "samples": await _samples(conn, alloc_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "G-09/C-07: active allocation sum <= commitment outstanding (terminal outstanding=0 => no active allocations); qty_backordered = GREATEST(outstanding - active allocated, 0); allocation qty > 0. A zero-row allocation report on an empty DB is vacuous (see fixture/real-writer evidence).",
            },
            {
                "name": "active_serial_allocation_uniqueness",
                "gating": True,
                "violations": int(serial_row["duplicate_serial_groups"]),
                "metrics": {
                    "duplicate_serial_groups": int(serial_row["duplicate_serial_groups"]),
                    "duplicate_serial_rows": int(serial_row["duplicate_serial_rows"]),
                },
                "samples": await _samples(conn, serial_dup_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "one active (released_at IS NULL) allocation per serial; also guarded by the partial unique index uq_alloc_active_serial.",
            },
        ],
        "notes": "C-07 is now a gate because the allocation writer is delivered (G-09). Aggregated active allocation qty/rows are reported so an empty-table PASS is obviously vacuous.",
    }


# --------------------------------------------------------------------------- C-10
_TWELVE = Decimal("0.000000000001")
C10_LAYER_PROJECTION_NOTE = (
    "D-07/D-08: for FIFO/LIFO/SPECIFIC/LOT the layer projection depends on the position sign. "
    "At qty_on_hand >= 0 the remaining layers must sum to item_cost qty_on_hand/value_base. At "
    "qty_on_hand < 0 (underwater negative position, e.g. a WARN-policy outbound beyond available "
    "layers) the remaining layers must sum to 0 qty and 0 value: layer quantities/values are never "
    "negative, and any stranded layer qty or value fails; negative item_cost values are estimated "
    "and are not equated to layer sums. AVERAGE/GROUP_AVERAGE/STANDARD cost objects must have no "
    "OPEN layers (DM-COST-02). Layer bounds/status consistency remain DB CHECKs. Metrics: "
    "underwater_layer_method_item_costs counts layer-method item costs with qty_on_hand < 0; "
    "underwater_layer_mismatches counts those failing the zero-layer rule; layer_sum_mismatches "
    "counts all layer-method rule violations (positive/zero and underwater); nonlayer_open_layers "
    "counts non-layer cost objects with OPEN layers."
)


async def check_c10(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    entries_count_sql = """
        WITH entries AS (
            SELECT tenant_id, item_cost_id,
                   COALESCE(SUM(qty_delta), 0) AS qty,
                   COALESCE(SUM(value_delta) FILTER (WHERE movement_type NOT IN ('COGS_ADJUST', 'VARIANCE')), 0) AS value
              FROM costing.cost_ledger_entry
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_cost_id
        )
        SELECT count(*) FILTER (
                   WHERE c.qty_on_hand IS DISTINCT FROM COALESCE(e.qty, 0)
                      OR c.value_base IS DISTINCT FROM COALESCE(e.value, 0)
               ) AS violations,
               count(*) FILTER (WHERE c.qty_on_hand IS DISTINCT FROM COALESCE(e.qty, 0)) AS qty_mismatches,
               count(*) FILTER (WHERE c.value_base IS DISTINCT FROM COALESCE(e.value, 0)) AS value_mismatches,
               count(*) AS item_costs_checked
          FROM costing.item_cost c
          LEFT JOIN entries e
            ON e.tenant_id = c.tenant_id AND e.item_cost_id = c.id
         WHERE ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
    """
    entries_sample_sql = """
        WITH entries AS (
            SELECT tenant_id, item_cost_id,
                   COALESCE(SUM(qty_delta), 0) AS qty,
                   COALESCE(SUM(value_delta) FILTER (WHERE movement_type NOT IN ('COGS_ADJUST', 'VARIANCE')), 0) AS value
              FROM costing.cost_ledger_entry
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_cost_id
        )
        SELECT c.tenant_id, c.id AS item_cost_id, c.item_id, c.location_id,
               c.location_costing_group_id, c.costing_method, c.qty_on_hand, c.value_base,
               COALESCE(e.qty, 0) AS ledger_qty, COALESCE(e.value, 0) AS ledger_value
          FROM costing.item_cost c
          LEFT JOIN entries e
            ON e.tenant_id = c.tenant_id AND e.item_cost_id = c.id
         WHERE ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
           AND (c.qty_on_hand IS DISTINCT FROM COALESCE(e.qty, 0)
                OR c.value_base IS DISTINCT FROM COALESCE(e.value, 0))
         ORDER BY c.tenant_id, c.item_id, c.location_id NULLS FIRST, c.id
         LIMIT $2
    """
    group_canonical_sql = """
        SELECT id, tenant_id, item_id, location_costing_group_id, qty_on_hand, value_base, avg_cost
          FROM costing.item_cost
         WHERE costing_method = 'GROUP_AVERAGE' AND location_id IS NULL
           AND location_costing_group_id IS NOT NULL
           AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    group_ledger_sql = """
        WITH groups AS (
            SELECT c.id AS item_cost_id, c.tenant_id, c.item_id,
                   c.location_costing_group_id AS group_id, c.qty_on_hand AS cost_qty,
                   (g.include_in_transit_value
                    OR LOWER(COALESCE(ts.value #>> '{}', 'false')) IN ('1', 'true', 'yes', 'on')) AS include_transit
              FROM costing.item_cost c
              JOIN costing.location_costing_group g
                ON g.tenant_id = c.tenant_id AND g.id = c.location_costing_group_id
              LEFT JOIN LATERAL (
                    SELECT value FROM platform.tenant_setting
                     WHERE tenant_id = c.tenant_id AND namespace = 'costing'
                       AND key = 'group_average.include_in_transit'
                     LIMIT 1
              ) ts ON true
             WHERE c.costing_method = 'GROUP_AVERAGE' AND c.location_id IS NULL
               AND c.location_costing_group_id IS NOT NULL
               AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
        ),
        ledger AS (
            SELECT g.tenant_id, g.item_cost_id,
                   COALESCE(SUM(b.qty_on_hand) FILTER (
                       WHERE g.include_transit OR b.qty_class = 'ON_HAND'
                   ), 0) AS balance_qty
              FROM groups g
              JOIN costing.location_costing_group_member m
                ON m.tenant_id = g.tenant_id AND m.location_costing_group_id = g.group_id
              LEFT JOIN inventory_ledger.inventory_balance b
                ON b.tenant_id = g.tenant_id AND b.item_id = g.item_id AND b.location_id = m.location_id
             GROUP BY g.tenant_id, g.item_cost_id
        )
        SELECT (SELECT count(*) FROM groups) AS groups_checked,
               count(*) FILTER (WHERE g.cost_qty IS DISTINCT FROM COALESCE(l.balance_qty, 0)) AS violations
          FROM groups g
          LEFT JOIN ledger l
            ON l.tenant_id = g.tenant_id AND l.item_cost_id = g.item_cost_id
    """
    group_ledger_sample_sql = """
        WITH groups AS (
            SELECT c.id AS item_cost_id, c.tenant_id, c.item_id,
                   c.location_costing_group_id AS group_id, c.qty_on_hand AS cost_qty,
                   (g.include_in_transit_value
                    OR LOWER(COALESCE(ts.value #>> '{}', 'false')) IN ('1', 'true', 'yes', 'on')) AS include_transit
              FROM costing.item_cost c
              JOIN costing.location_costing_group g
                ON g.tenant_id = c.tenant_id AND g.id = c.location_costing_group_id
              LEFT JOIN LATERAL (
                    SELECT value FROM platform.tenant_setting
                     WHERE tenant_id = c.tenant_id AND namespace = 'costing'
                       AND key = 'group_average.include_in_transit'
                     LIMIT 1
              ) ts ON true
             WHERE c.costing_method = 'GROUP_AVERAGE' AND c.location_id IS NULL
               AND c.location_costing_group_id IS NOT NULL
               AND ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
        ),
        ledger AS (
            SELECT g.tenant_id, g.item_cost_id,
                   COALESCE(SUM(b.qty_on_hand) FILTER (
                       WHERE g.include_transit OR b.qty_class = 'ON_HAND'
                   ), 0) AS balance_qty
              FROM groups g
              JOIN costing.location_costing_group_member m
                ON m.tenant_id = g.tenant_id AND m.location_costing_group_id = g.group_id
              LEFT JOIN inventory_ledger.inventory_balance b
                ON b.tenant_id = g.tenant_id AND b.item_id = g.item_id AND b.location_id = m.location_id
             GROUP BY g.tenant_id, g.item_cost_id
        )
        SELECT g.tenant_id, g.item_id, g.group_id, g.cost_qty, g.include_transit,
               COALESCE(l.balance_qty, 0) AS ledger_group_qty
          FROM groups g
          LEFT JOIN ledger l
            ON l.tenant_id = g.tenant_id AND l.item_cost_id = g.item_cost_id
         WHERE g.cost_qty IS DISTINCT FROM COALESCE(l.balance_qty, 0)
         ORDER BY g.tenant_id, g.item_id, g.group_id
         LIMIT $2
    """
    layer_sql = """
        WITH layer_sums AS (
            SELECT tenant_id, item_cost_id,
                   COALESCE(SUM(qty_remaining), 0) AS layer_qty,
                   COALESCE(SUM(value_remaining), 0) AS layer_value,
                   COUNT(*) FILTER (WHERE status = 'OPEN') AS open_layers
              FROM costing.cost_layer
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_cost_id
        )
        SELECT count(*) FILTER (
                   WHERE (c.costing_method IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                          AND ((c.qty_on_hand >= 0
                                AND (c.qty_on_hand IS DISTINCT FROM COALESCE(ls.layer_qty, 0)
                                     OR c.value_base IS DISTINCT FROM COALESCE(ls.layer_value, 0)))
                               OR (c.qty_on_hand < 0
                                   AND (COALESCE(ls.layer_qty, 0) IS DISTINCT FROM 0
                                        OR COALESCE(ls.layer_value, 0) IS DISTINCT FROM 0))))
                      OR (c.costing_method NOT IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                          AND COALESCE(ls.open_layers, 0) > 0)
               ) AS violations,
               count(*) FILTER (
                   WHERE c.costing_method IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                     AND ((c.qty_on_hand >= 0
                           AND (c.qty_on_hand IS DISTINCT FROM COALESCE(ls.layer_qty, 0)
                                OR c.value_base IS DISTINCT FROM COALESCE(ls.layer_value, 0)))
                          OR (c.qty_on_hand < 0
                              AND (COALESCE(ls.layer_qty, 0) IS DISTINCT FROM 0
                                   OR COALESCE(ls.layer_value, 0) IS DISTINCT FROM 0)))
               ) AS layer_sum_mismatches,
               count(*) FILTER (
                   WHERE c.costing_method IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                     AND c.qty_on_hand < 0
               ) AS underwater_layer_method_item_costs,
               count(*) FILTER (
                   WHERE c.costing_method IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                     AND c.qty_on_hand < 0
                     AND (COALESCE(ls.layer_qty, 0) IS DISTINCT FROM 0
                          OR COALESCE(ls.layer_value, 0) IS DISTINCT FROM 0)
               ) AS underwater_layer_mismatches,
               count(*) FILTER (
                   WHERE c.costing_method NOT IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                     AND COALESCE(ls.open_layers, 0) > 0
               ) AS nonlayer_open_layers,
               count(*) AS item_costs_checked
          FROM costing.item_cost c
          LEFT JOIN layer_sums ls
            ON ls.tenant_id = c.tenant_id AND ls.item_cost_id = c.id
         WHERE ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
    """
    layer_sample_sql = """
        WITH layer_sums AS (
            SELECT tenant_id, item_cost_id,
                   COALESCE(SUM(qty_remaining), 0) AS layer_qty,
                   COALESCE(SUM(value_remaining), 0) AS layer_value,
                   COUNT(*) FILTER (WHERE status = 'OPEN') AS open_layers
              FROM costing.cost_layer
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, item_cost_id
        )
        SELECT c.tenant_id, c.id AS item_cost_id, c.item_id, c.costing_method, c.qty_on_hand,
               c.value_base, COALESCE(ls.layer_qty, 0) AS layer_qty,
               COALESCE(ls.layer_value, 0) AS layer_value, COALESCE(ls.open_layers, 0) AS open_layers
          FROM costing.item_cost c
          LEFT JOIN layer_sums ls
            ON ls.tenant_id = c.tenant_id AND ls.item_cost_id = c.id
         WHERE ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
           AND (
                (c.costing_method IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                 AND ((c.qty_on_hand >= 0
                       AND (c.qty_on_hand IS DISTINCT FROM COALESCE(ls.layer_qty, 0)
                            OR c.value_base IS DISTINCT FROM COALESCE(ls.layer_value, 0)))
                      OR (c.qty_on_hand < 0
                          AND (COALESCE(ls.layer_qty, 0) IS DISTINCT FROM 0
                               OR COALESCE(ls.layer_value, 0) IS DISTINCT FROM 0))))
             OR (c.costing_method NOT IN ('FIFO', 'LIFO', 'SPECIFIC', 'LOT')
                 AND COALESCE(ls.open_layers, 0) > 0)
           )
         ORDER BY c.tenant_id, c.item_id, c.id
         LIMIT $2
    """
    method_sql = """
        WITH item_costs AS (
            SELECT c.id, c.tenant_id, c.item_id, c.location_id, c.location_costing_group_id,
                   c.costing_method, inv.costing_method AS item_method
              FROM costing.item_cost c
              LEFT JOIN item_master.item_inventory inv
                ON inv.tenant_id = c.tenant_id AND inv.item_id = c.item_id
             WHERE ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
        ),
        active_groups AS (
            SELECT m.tenant_id, m.location_id, m.location_costing_group_id
              FROM costing.location_costing_group_member m
              JOIN costing.location_costing_group g
                ON g.tenant_id = m.tenant_id AND g.id = m.location_costing_group_id
             WHERE g.is_active = TRUE
        )
        SELECT count(*) FILTER (
                   WHERE ic.item_method IS NOT NULL AND (
                        (ic.item_method = 'GROUP_AVERAGE' AND ic.costing_method = 'GROUP_AVERAGE'
                         AND (ic.location_id IS NOT NULL OR ic.location_costing_group_id IS NULL
                              OR grp.id IS NULL OR NOT grp.is_active))
                     OR (ic.item_method = 'GROUP_AVERAGE' AND ic.costing_method <> 'GROUP_AVERAGE'
                         AND (ic.costing_method <> 'AVERAGE' OR ic.location_costing_group_id IS NOT NULL
                              OR ic.location_id IS NULL OR ag.location_costing_group_id IS NOT NULL))
                     OR (ic.item_method <> 'GROUP_AVERAGE'
                         AND (ic.costing_method <> ic.item_method OR ic.location_costing_group_id IS NOT NULL
                              OR ic.location_id IS NULL OR ic.costing_method = 'GROUP_AVERAGE'))
                   )
               ) AS violations,
               count(*) FILTER (WHERE ic.item_method IS NULL) AS item_costs_without_item_method,
               count(*) AS item_costs_checked
          FROM item_costs ic
          LEFT JOIN active_groups ag
            ON ag.tenant_id = ic.tenant_id AND ag.location_id = ic.location_id
          LEFT JOIN costing.location_costing_group grp
            ON grp.tenant_id = ic.tenant_id AND grp.id = ic.location_costing_group_id
    """
    method_sample_sql = """
        WITH item_costs AS (
            SELECT c.id, c.tenant_id, c.item_id, c.location_id, c.location_costing_group_id,
                   c.costing_method, inv.costing_method AS item_method
              FROM costing.item_cost c
              LEFT JOIN item_master.item_inventory inv
                ON inv.tenant_id = c.tenant_id AND inv.item_id = c.item_id
             WHERE ($1::uuid IS NULL OR c.tenant_id = $1::uuid)
        ),
        active_groups AS (
            SELECT m.tenant_id, m.location_id, m.location_costing_group_id
              FROM costing.location_costing_group_member m
              JOIN costing.location_costing_group g
                ON g.tenant_id = m.tenant_id AND g.id = m.location_costing_group_id
             WHERE g.is_active = TRUE
        )
        SELECT ic.tenant_id, ic.id AS item_cost_id, ic.item_id, ic.location_id,
               ic.location_costing_group_id, ic.costing_method, ic.item_method,
               ag.location_costing_group_id AS active_group_for_location
          FROM item_costs ic
          LEFT JOIN active_groups ag
            ON ag.tenant_id = ic.tenant_id AND ag.location_id = ic.location_id
          LEFT JOIN costing.location_costing_group grp
            ON grp.tenant_id = ic.tenant_id AND grp.id = ic.location_costing_group_id
         WHERE ic.item_method IS NOT NULL
           AND (
                (ic.item_method = 'GROUP_AVERAGE' AND ic.costing_method = 'GROUP_AVERAGE'
                 AND (ic.location_id IS NOT NULL OR ic.location_costing_group_id IS NULL
                      OR grp.id IS NULL OR NOT grp.is_active))
             OR (ic.item_method = 'GROUP_AVERAGE' AND ic.costing_method <> 'GROUP_AVERAGE'
                 AND (ic.costing_method <> 'AVERAGE' OR ic.location_costing_group_id IS NOT NULL
                      OR ic.location_id IS NULL OR ag.location_costing_group_id IS NOT NULL))
             OR (ic.item_method <> 'GROUP_AVERAGE'
                 AND (ic.costing_method <> ic.item_method OR ic.location_costing_group_id IS NOT NULL
                      OR ic.location_id IS NULL OR ic.costing_method = 'GROUP_AVERAGE'))
           )
         ORDER BY ic.tenant_id, ic.item_id, ic.location_id NULLS FIRST, ic.id
         LIMIT $2
    """
    entries_row = await _row(conn, entries_count_sql, tenant)
    assert entries_row is not None
    canonical = await _rows(conn, group_canonical_sql, tenant)
    # P4-1 / D-07: the repo-only group_average_balance mirror was removed (0041). The canonical
    # (item, location_costing_group) item_cost row is the single group-average cost object; its
    # stored avg_cost must equal value_base / qty_on_hand at 12 dp (ROUND_HALF_UP, the writer's q12).
    # At zero qty the last average is retained and the DB check forces value_base = 0, so avg_cost
    # is compared only for qty > 0 and a zero-qty row must carry zero value.
    canonical_issues: list[dict[str, Any]] = []
    avg_mismatches = 0
    zero_qty_value_rows = 0
    for row in canonical:
        qty = Decimal(str(row["qty_on_hand"]))
        value = Decimal(str(row["value_base"]))
        stored_avg = Decimal(str(row["avg_cost"]))
        if qty > 0:
            derived_avg = (value / qty).quantize(_TWELVE, rounding=ROUND_HALF_UP)
            if stored_avg != derived_avg:
                avg_mismatches += 1
                canonical_issues.append(
                    {
                        "tenant_id": str(row["tenant_id"]),
                        "item_id": str(row["item_id"]),
                        "location_costing_group_id": str(row["location_costing_group_id"]),
                        "item_cost_id": str(row["id"]),
                        "problem": "group_average_avg_cost_differs_from_value_over_qty",
                        "qty_on_hand": _jsonable(qty),
                        "value_base": _jsonable(value),
                        "expected_avg_cost": _jsonable(derived_avg),
                        "stored_avg_cost": _jsonable(stored_avg),
                    }
                )
        elif value != 0:
            zero_qty_value_rows += 1
            canonical_issues.append(
                {
                    "tenant_id": str(row["tenant_id"]),
                    "item_id": str(row["item_id"]),
                    "location_costing_group_id": str(row["location_costing_group_id"]),
                    "item_cost_id": str(row["id"]),
                    "problem": "group_average_zero_qty_nonzero_value",
                    "qty_on_hand": _jsonable(qty),
                    "value_base": _jsonable(value),
                }
            )
    group_ledger_row = await _row(conn, group_ledger_sql, tenant)
    assert group_ledger_row is not None
    layer_row = await _row(conn, layer_sql, tenant)
    assert layer_row is not None
    balance_value_sql = """
        WITH truth AS (
            SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                   l.qty_class, d.lot_id, d.serial_id, SUM(d.value_base) AS detail_value
              FROM inventory_ledger.inventory_transaction_detail d
              JOIN inventory_ledger.inventory_transaction_line l
                ON l.tenant_id = d.tenant_id AND l.id = d.inventory_transaction_line_id
             WHERE l.qty_base <> 0
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                      l.qty_class, d.lot_id, d.serial_id
        )
        SELECT count(*) FILTER (WHERE b.id IS NULL AND COALESCE(t.detail_value, 0) <> 0) AS missing_value_rows,
               count(*) FILTER (WHERE b.id IS NOT NULL AND b.value_base IS DISTINCT FROM COALESCE(t.detail_value, 0)) AS mismatched_value_rows,
               count(*) AS violations
          FROM inventory_ledger.inventory_balance b
          FULL JOIN truth t
            ON t.tenant_id = b.tenant_id AND t.item_id = b.item_id
           AND t.location_id = b.location_id AND t.inventory_status_id = b.inventory_status_id
           AND t.ownership = b.ownership AND t.qty_class = b.qty_class
           AND t.lot_id IS NOT DISTINCT FROM b.lot_id
           AND t.serial_id IS NOT DISTINCT FROM b.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, t.tenant_id) = $1::uuid)
           AND ((b.id IS NULL AND COALESCE(t.detail_value, 0) <> 0)
                OR (b.id IS NOT NULL AND b.value_base IS DISTINCT FROM COALESCE(t.detail_value, 0)))
    """
    balance_value_sample_sql = """
        WITH truth AS (
            SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                   l.qty_class, d.lot_id, d.serial_id, SUM(d.value_base) AS detail_value
              FROM inventory_ledger.inventory_transaction_detail d
              JOIN inventory_ledger.inventory_transaction_line l
                ON l.tenant_id = d.tenant_id AND l.id = d.inventory_transaction_line_id
             WHERE l.qty_base <> 0
               AND ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
                      l.qty_class, d.lot_id, d.serial_id
        )
        SELECT COALESCE(b.tenant_id, t.tenant_id) AS tenant_id,
               COALESCE(b.item_id, t.item_id) AS item_id,
               COALESCE(b.location_id, t.location_id) AS location_id,
               COALESCE(b.inventory_status_id, t.inventory_status_id) AS inventory_status_id,
               COALESCE(b.ownership, t.ownership) AS ownership,
               COALESCE(b.qty_class, t.qty_class) AS qty_class,
               COALESCE(b.lot_id, t.lot_id) AS lot_id,
               COALESCE(b.serial_id, t.serial_id) AS serial_id,
               b.id AS balance_id, b.value_base, COALESCE(t.detail_value, 0) AS detail_value
          FROM inventory_ledger.inventory_balance b
          FULL JOIN truth t
            ON t.tenant_id = b.tenant_id AND t.item_id = b.item_id
           AND t.location_id = b.location_id AND t.inventory_status_id = b.inventory_status_id
           AND t.ownership = b.ownership AND t.qty_class = b.qty_class
           AND t.lot_id IS NOT DISTINCT FROM b.lot_id
           AND t.serial_id IS NOT DISTINCT FROM b.serial_id
         WHERE ($1::uuid IS NULL OR COALESCE(b.tenant_id, t.tenant_id) = $1::uuid)
           AND ((b.id IS NULL AND COALESCE(t.detail_value, 0) <> 0)
                OR (b.id IS NOT NULL AND b.value_base IS DISTINCT FROM COALESCE(t.detail_value, 0)))
         ORDER BY 1, 2, 3, 9 NULLS LAST
         LIMIT $2
    """
    balance_value_row = await _row(conn, balance_value_sql, tenant)
    assert balance_value_row is not None
    method_row = await _row(conn, method_sql, tenant)
    assert method_row is not None
    return {
        "components": [
            {
                "name": "balance_value_projection",
                "gating": True,
                "violations": int(balance_value_row["violations"]),
                "metrics": {
                    "missing_value_rows": int(balance_value_row["missing_value_rows"]),
                    "mismatched_value_rows": int(balance_value_row["mismatched_value_rows"]),
                },
                "samples": await _samples(conn, balance_value_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "W1 (0040): inventory_balance.value_base is owned by the posting writer as the detail-truth value of physical units at the balance key (SUM(detail.value_base) for qty_base<>0 lines), analogous to qty_on_hand = SUM(detail.qty_base). Value-only postings (T-24/T-26/etc.) are valuation facts in item_cost/cost_ledger_entry, not quantity-position balances.",
            },
            {
                "name": "item_cost_vs_cost_ledger_entries",
                "gating": True,
                "violations": int(entries_row["violations"]),
                "metrics": {
                    "item_costs_checked": int(entries_row["item_costs_checked"]),
                    "qty_mismatches": int(entries_row["qty_mismatches"]),
                    "value_mismatches": int(entries_row["value_mismatches"]),
                },
                "samples": await _samples(conn, entries_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "D-07 canonical store: item_cost.qty_on_hand = SUM(cost_ledger_entry.qty_delta); item_cost.value_base = SUM(value_delta) excluding COGS_ADJUST and VARIANCE (COGS/GL-only by design). This covers group cost objects too.",
            },
            {
                "name": "group_average_canonical_cost",
                "gating": True,
                "violations": len(canonical_issues),
                "metrics": {
                    "canonical_group_cost_objects": len(canonical),
                    "avg_cost_mismatches": avg_mismatches,
                    "zero_qty_value_rows": zero_qty_value_rows,
                },
                "samples": canonical_issues[:sample_limit] if sample_limit > 0 else [],
                "note": "D-07/P4-1: there is no group-average mirror store (group_average_balance removed by 0041; NetSuite keeps one average cost per item across group locations, no group-balance record). The canonical (item, location_costing_group) item_cost row is the single group-average cost object: for qty > 0 its stored avg_cost equals value_base / qty_on_hand (12 dp, ROUND_HALF_UP); a zero-qty row carries zero value.",
            },
            {
                "name": "group_cost_qty_vs_ledger_balances",
                "gating": True,
                "violations": int(group_ledger_row["violations"]),
                "metrics": {
                    "groups_checked": int(group_ledger_row["groups_checked"]),
                    "violations": int(group_ledger_row["violations"]),
                },
                "samples": await _samples(conn, group_ledger_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "D-07 arithmetic/sync: group cost object qty_on_hand equals SUM(inventory_balance.qty_on_hand) across the group's locations; ON_HAND only unless the group's include_in_transit_value or tenant setting costing.group_average.include_in_transit enables in-transit inclusion.",
            },
            {
                "name": "layer_projection_vs_item_cost",
                "gating": True,
                "violations": int(layer_row["violations"]),
                "metrics": {
                    "item_costs_checked": int(layer_row["item_costs_checked"]),
                    "layer_sum_mismatches": int(layer_row["layer_sum_mismatches"]),
                    "nonlayer_open_layers": int(layer_row["nonlayer_open_layers"]),
                    "underwater_layer_method_item_costs": int(
                        layer_row["underwater_layer_method_item_costs"]
                    ),
                    "underwater_layer_mismatches": int(layer_row["underwater_layer_mismatches"]),
                },
                "samples": await _samples(conn, layer_sample_sql, tenant=tenant, limit=sample_limit),
                "note": C10_LAYER_PROJECTION_NOTE,
            },
            {
                "name": "cost_method_and_group_fallback_grain",
                "gating": True,
                "violations": int(method_row["violations"]),
                "metrics": {
                    "item_costs_checked": int(method_row["item_costs_checked"]),
                    "item_costs_without_item_method": int(method_row["item_costs_without_item_method"]),
                },
                "samples": await _samples(conn, method_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "D-07 grain/fallback: GROUP_AVERAGE item cost objects are (item, active location group) rows with location_id NULL; a GROUP_AVERAGE item at a location outside any active group falls back to AVERAGE at (item, location); other methods keep (item, location) rows with the item-master method and no group id.",
            },
        ],
        "notes": "C-10 checks the canonical cost store (item_cost) and its cost facts (cost_ledger_entry), the canonical group-average cost object's value/qty arithmetic (no mirror store since P4-1/0041), ledger balance qty across group locations, layers and method/fallback grain, plus the W1 derived balance value projection (inventory_balance.value_base = SUM(detail.value_base)). For layer methods, qty_on_hand >= 0 requires remaining layers to sum to item_cost qty/value, while qty_on_hand < 0 (underwater negative position) requires remaining layers to sum to 0 qty/0 value; negative layer values remain invalid and stranded layer qty/value fails. In-transit inclusion follows the group flag/tenant setting; cost_variance/period fields are C-20/C-21 concerns.",
    }


# --------------------------------------------------------------------------- C-15
#: Canonical ownership columns (two-value canonical enum OWNED|CONSIGNED). The transaction-line
#: column is audited separately because its declared CHECK still permits legacy IN_TRANSIT.
OWNERSHIP_CANONICAL_COLUMNS: tuple[str, ...] = (
    "inventory_ledger.inventory_transaction_detail",
    "inventory_ledger.inventory_balance",
    "inventory_ledger.inventory_balance_bin",
    "inventory_ledger.inventory_balance_lot",
    "inventory_ledger.inventory_commitment",
    "inventory_ledger.inventory_transfer_line",
    "inventory_ledger.inventory_adjustment_line",
    "inventory_ledger.inventory_worksheet_line",
    "counts.inventory_count_line",
    "counts.inventory_count_snapshot",
)

C15_DOC_SCHEMAS = ("inventory_ledger", "counts", "costing", "consigned", "manufacturing")


async def check_c15(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    doc_columns_sql = """
        SELECT n.nspname || '.' || c.relname AS table_name, a.attname AS column_name
          FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind = 'r'
           AND n.nspname = ANY($1::text[])
           AND a.attname IN ('document_number', 'count_number')
         ORDER BY 1, 2
    """
    doc_columns = await _rows(conn, doc_columns_sql, list(C15_DOC_SCHEMAS))
    duplicate_rows = 0
    duplicate_groups = 0
    null_rows = 0
    blank_rows = 0
    doc_table_metrics: dict[str, Any] = {}
    duplicate_samples: list[dict[str, Any]] = []
    null_samples: list[dict[str, Any]] = []
    for row in doc_columns:
        relation = _quote_qualified(str(row["table_name"]))
        column = quote_ident(str(row["column_name"]))
        dup_sql = f"""
            WITH d AS (
                SELECT tenant_id, {column} AS value, COUNT(*) AS n
                  FROM {relation}
                 WHERE {column} IS NOT NULL
                   AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
                 GROUP BY tenant_id, {column}
                HAVING COUNT(*) > 1
            )
            SELECT COUNT(*) AS duplicate_groups, COALESCE(SUM(n - 1), 0) AS duplicate_rows
              FROM d
        """
        dup_row = await _row(conn, dup_sql, tenant)
        assert dup_row is not None
        groups = int(dup_row["duplicate_groups"] or 0)
        rows = int(dup_row["duplicate_rows"] or 0)
        duplicate_groups += groups
        duplicate_rows += rows
        null_sql = f"""
            SELECT COUNT(*) FILTER (WHERE {column} IS NULL) AS null_rows,
                   COUNT(*) FILTER (WHERE {column} IS NOT NULL AND btrim({column}) = '') AS blank_rows
              FROM {relation}
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
        """
        null_row = await _row(conn, null_sql, tenant)
        assert null_row is not None
        null_count = int(null_row["null_rows"] or 0)
        blank_count = int(null_row["blank_rows"] or 0)
        null_rows += null_count
        blank_rows += blank_count
        doc_table_metrics[str(row["table_name"])] = {
            "column": str(row["column_name"]),
            "duplicate_groups": groups,
            "duplicate_rows": rows,
            "null_rows": null_count,
            "blank_rows": blank_count,
        }
        if groups:
            sample_sql = f"""
                SELECT tenant_id, {column} AS value, COUNT(*) AS n
                  FROM {relation}
                 WHERE {column} IS NOT NULL
                   AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
                 GROUP BY tenant_id, {column}
                HAVING COUNT(*) > 1
                 ORDER BY tenant_id, {column}
                 LIMIT $2
            """
            for sample in await _samples(conn, sample_sql, tenant=tenant, limit=sample_limit):
                duplicate_samples.append({"table": str(row["table_name"]), "column": str(row["column_name"]), **sample})
        if null_count or blank_count:
            null_samples.append(
                {
                    "table": str(row["table_name"]),
                    "column": str(row["column_name"]),
                    "null_rows": null_count,
                    "blank_rows": blank_count,
                }
            )

    ownership_violations = 0
    ownership_metrics: dict[str, int] = {}
    ownership_samples: list[dict[str, Any]] = []
    for relation_name in OWNERSHIP_CANONICAL_COLUMNS:
        relation = _quote_qualified(relation_name)
        sql = f"""
            SELECT COUNT(*) AS violations
              FROM {relation}
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
               AND (ownership IS NULL OR ownership NOT IN ('OWNED', 'CONSIGNED'))
        """
        row = await _row(conn, sql, tenant)
        count = int(row["violations"]) if row is not None else 0
        ownership_violations += count
        if count:
            ownership_metrics[relation_name] = count
            if len(ownership_samples) < max(1, sample_limit):
                sample_sql = f"""
                    SELECT id::text AS row_id, tenant_id, ownership
                      FROM {relation}
                     WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
                       AND (ownership IS NULL OR ownership NOT IN ('OWNED', 'CONSIGNED'))
                     ORDER BY tenant_id, id
                     LIMIT $2
                """
                for sample in await _samples(conn, sample_sql, tenant=tenant, limit=max(1, sample_limit)):
                    ownership_samples.append({"table": relation_name, **sample})
    line_sql = """
        SELECT count(*) AS line_rows,
               count(*) FILTER (WHERE ownership IS NULL OR ownership NOT IN ('OWNED', 'CONSIGNED', 'IN_TRANSIT')) AS invalid_ownership,
               count(*) FILTER (WHERE qty_class IS NULL OR qty_class NOT IN ('ON_HAND', 'IN_TRANSIT')) AS invalid_qty_class,
               count(*) FILTER (WHERE ownership = 'IN_TRANSIT' AND qty_class = 'IN_TRANSIT') AS intransit_ownership_with_intransit_class,
               count(*) FILTER (WHERE ownership = 'IN_TRANSIT') AS legacy_intransit_ownership_rows
          FROM inventory_ledger.inventory_transaction_line
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    line_sample_sql = """
        SELECT id::text AS line_id, tenant_id, inventory_transaction_id, line_number,
               ownership, qty_class
          FROM inventory_ledger.inventory_transaction_line
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND (ownership IS NULL OR ownership NOT IN ('OWNED', 'CONSIGNED', 'IN_TRANSIT')
                OR qty_class IS NULL OR qty_class NOT IN ('ON_HAND', 'IN_TRANSIT')
                OR (ownership = 'IN_TRANSIT' AND qty_class = 'IN_TRANSIT'))
         ORDER BY tenant_id, inventory_transaction_id, line_number, id
         LIMIT $2
    """
    line_row = await _row(conn, line_sql, tenant)
    assert line_row is not None
    line_violations = (
        int(line_row["invalid_ownership"])
        + int(line_row["invalid_qty_class"])
        + int(line_row["intransit_ownership_with_intransit_class"])
    )
    balance_class_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.inventory_balance
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND (qty_class IS NULL OR qty_class NOT IN ('ON_HAND', 'IN_TRANSIT'))
    """
    balance_class_row = await _row(conn, balance_class_sql, tenant)
    assert balance_class_row is not None
    snapshot_class_sql = """
        SELECT count(*) AS violations
          FROM counts.inventory_count_snapshot
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND qty_class IS DISTINCT FROM 'ON_HAND'
    """
    snapshot_class_row = await _row(conn, snapshot_class_sql, tenant)
    assert snapshot_class_row is not None
    transit_ownership_sql = """
        SELECT
            (SELECT count(*) FROM inventory_ledger.transfer_order
              WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
                AND (in_transit_ownership IS NULL OR in_transit_ownership NOT IN ('EXW', 'DAP'))) AS transfer_order_bad,
            (SELECT count(*) FROM inventory_ledger.inventory_in_transit
              WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
                AND (in_transit_ownership IS NULL OR in_transit_ownership NOT IN ('EXW', 'DAP'))) AS in_transit_bad
    """
    transit_row = await _row(conn, transit_ownership_sql, tenant)
    assert transit_row is not None
    transit_violations = int(transit_row["transfer_order_bad"]) + int(transit_row["in_transit_bad"])
    return {
        "components": [
            {
                "name": "document_number_duplicates",
                "gating": True,
                "violations": duplicate_rows,
                "metrics": {
                    "tables_checked": len(doc_columns),
                    "duplicate_groups": duplicate_groups,
                    "duplicate_rows": duplicate_rows,
                },
                "samples": duplicate_samples[:sample_limit] if sample_limit > 0 else [],
                "note": "duplicate non-null document_number/count_number per tenant per table. Unique constraints make this zero on installed schemas; the check guards the identity invariant. Cross-table number reuse is not gated (per-document-type sequences/prefixes).",
            },
            {
                "name": "document_number_nulls_and_blanks",
                "gating": False,
                "violations": null_rows + blank_rows,
                "metrics": {
                    "tables_checked": len(doc_columns),
                    "null_rows": null_rows,
                    "blank_rows": blank_rows,
                    "by_table": doc_table_metrics,
                },
                "samples": null_samples[:sample_limit] if sample_limit > 0 else [],
                "note": "REPORT ONLY: M-05 document-number backfill is not performed; nullable document numbers stay legal until the policy is decided. Blank strings are reported, not gated. Counts here are not a PASS/FAIL of identity backfill.",
            },
            {
                "name": "canonical_ownership_values",
                "gating": True,
                "violations": ownership_violations,
                "metrics": {
                    "columns_checked": len(OWNERSHIP_CANONICAL_COLUMNS),
                    "violations_by_relation": ownership_metrics,
                },
                "samples": ownership_samples[:sample_limit] if sample_limit > 0 else [],
                "note": "canonical ownership enum = OWNED|CONSIGNED on detail/balance/bin/lot/commitment/document-line/count rows (line CHECKs and Phase 2/3 ownership normalisation). transaction-line legacy ownership is audited separately.",
            },
            {
                "name": "transaction_line_ownership_qty_class",
                "gating": True,
                "violations": line_violations,
                "metrics": {
                    "line_rows": int(line_row["line_rows"]),
                    "invalid_ownership": int(line_row["invalid_ownership"]),
                    "invalid_qty_class": int(line_row["invalid_qty_class"]),
                    "intransit_ownership_with_intransit_class": int(line_row["intransit_ownership_with_intransit_class"]),
                    "legacy_intransit_ownership_rows": int(line_row["legacy_intransit_ownership_rows"]),
                },
                "samples": await _samples(conn, line_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "declared line sets: qty_class ON_HAND|IN_TRANSIT; ownership OWNED|CONSIGNED plus legacy IN_TRANSIT allowed by the CHECK. The model rule 'never ownership=IN_TRANSIT alongside qty_class=IN_TRANSIT' is gated; other legacy IN_TRANSIT ownership rows are reported (not gated).",
            },
            {
                "name": "balance_qty_class_values",
                "gating": True,
                "violations": int(balance_class_row["violations"]),
                "metrics": {"violations": int(balance_class_row["violations"])},
                "samples": [],
                "note": "inventory_balance has no qty_class CHECK; values must be ON_HAND|IN_TRANSIT from the canonical qty_class enum.",
            },
            {
                "name": "snapshot_qty_class_values",
                "gating": True,
                "violations": int(snapshot_class_row["violations"]),
                "metrics": {"violations": int(snapshot_class_row["violations"])},
                "samples": [],
                "note": "count snapshots are ON_HAND only (IN_TRANSIT is never counted); NULL legacy qty_class is flagged.",
            },
            {
                "name": "in_transit_ownership_values",
                "gating": True,
                "violations": transit_violations,
                "metrics": {
                    "transfer_order_bad": int(transit_row["transfer_order_bad"]),
                    "in_transit_bad": int(transit_row["in_transit_bad"]),
                },
                "samples": [],
                "note": "transfer_order/inventory_in_transit in_transit_ownership = EXW|DAP (D-02 canonical incoterms; CHECKs installed).",
            },
        ],
        "notes": "C-15 audits identity/enum values without claiming M-05 backfill: null/blank document numbers are report-only, duplicates gated; ownership/canonical qty_class sets and the IN_TRANSIT-ownership overlap are gated. Snapshot qty_class also appears in C-13.",
    }


# --------------------------------------------------------------------------- C-18
async def check_c18(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    link_sql = """
        SELECT count(*) AS links_checked,
               count(*) FILTER (WHERE t.id IS NULL) AS missing_txn,
               count(*) FILTER (WHERE l.id IS NULL) AS missing_line,
               count(*) FILTER (
                   WHERE t.id IS NOT NULL AND t.transaction_type IS DISTINCT FROM
                         (CASE sl.role WHEN 'FULFILL' THEN 'T-10' ELSE 'T-11' END)
               ) AS wrong_txn_type,
               count(*) FILTER (
                   WHERE t.id IS NOT NULL AND (t.source_doc_type IS DISTINCT FROM 'TRANSFER_ORDER'
                                                OR t.source_doc_id IS DISTINCT FROM sl.transfer_order_id)
               ) AS wrong_txn_source,
               count(*) FILTER (
                   WHERE sl.source_doc_type IS DISTINCT FROM 'TRANSFER_ORDER'
                      OR sl.source_doc_id IS DISTINCT FROM sl.transfer_order_id
               ) AS bad_link_source,
               count(*) FILTER (
                   WHERE l.id IS NOT NULL AND (sl.line_number IS DISTINCT FROM l.line_number
                                                OR sl.source_line_ref IS DISTINCT FROM l.line_number::text)
               ) AS line_number_mismatch,
               count(*) FILTER (
                   WHERE l.id IS NOT NULL AND sl.transfer_order_id IS DISTINCT FROM l.transfer_order_id
               ) AS order_mismatch,
               count(*) FILTER (
                   WHERE l.id IS NOT NULL AND sl.qty <> CASE sl.role
                        WHEN 'FULFILL' THEN l.qty_fulfilled ELSE l.qty_received END
               ) AS qty_vs_stage_mismatch
          FROM inventory_ledger.transfer_order_stage_link sl
          LEFT JOIN inventory_ledger.transfer_order_line l
            ON l.tenant_id = sl.tenant_id AND l.id = sl.transfer_order_line_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = sl.tenant_id AND t.id = sl.inventory_transaction_id
         WHERE ($1::uuid IS NULL OR sl.tenant_id = $1::uuid)
    """
    link_sample_sql = """
        SELECT sl.tenant_id, sl.id AS link_id, sl.transfer_order_id, sl.transfer_order_line_id,
               sl.line_number, sl.role, sl.inventory_transaction_id, sl.qty,
               l.line_number AS line_line_number, l.qty_fulfilled, l.qty_received,
               t.transaction_type AS txn_type, t.source_doc_type AS txn_source_type,
               t.source_doc_id AS txn_source_doc_id
          FROM inventory_ledger.transfer_order_stage_link sl
          LEFT JOIN inventory_ledger.transfer_order_line l
            ON l.tenant_id = sl.tenant_id AND l.id = sl.transfer_order_line_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = sl.tenant_id AND t.id = sl.inventory_transaction_id
         WHERE ($1::uuid IS NULL OR sl.tenant_id = $1::uuid)
           AND (t.id IS NULL OR l.id IS NULL
                OR t.transaction_type IS DISTINCT FROM (CASE sl.role WHEN 'FULFILL' THEN 'T-10' ELSE 'T-11' END)
                OR t.source_doc_type IS DISTINCT FROM 'TRANSFER_ORDER'
                OR t.source_doc_id IS DISTINCT FROM sl.transfer_order_id
                OR sl.source_doc_type IS DISTINCT FROM 'TRANSFER_ORDER'
                OR sl.source_doc_id IS DISTINCT FROM sl.transfer_order_id
                OR sl.line_number IS DISTINCT FROM l.line_number
                OR sl.source_line_ref IS DISTINCT FROM l.line_number::text
                OR sl.transfer_order_id IS DISTINCT FROM l.transfer_order_id
                OR sl.qty <> CASE sl.role WHEN 'FULFILL' THEN l.qty_fulfilled ELSE l.qty_received END)
         ORDER BY sl.tenant_id, sl.transfer_order_id, sl.line_number, sl.role, sl.id
         LIMIT $2
    """
    line_sql = """
        WITH lc AS (
            SELECT l.tenant_id, l.id AS line_id, l.transfer_order_id, l.line_number,
                   l.qty_requested, l.qty_fulfilled, l.qty_received,
                   COUNT(sl.id) FILTER (WHERE sl.role = 'FULFILL') AS fulfil_links,
                   COUNT(sl.id) FILTER (WHERE sl.role = 'RECEIPT') AS receipt_links
              FROM inventory_ledger.transfer_order_line l
              LEFT JOIN inventory_ledger.transfer_order_stage_link sl
                ON sl.tenant_id = l.tenant_id AND sl.transfer_order_line_id = l.id
             WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.id, l.transfer_order_id, l.line_number,
                      l.qty_requested, l.qty_fulfilled, l.qty_received
        )
        SELECT count(*) AS lines_checked,
               count(*) FILTER (WHERE qty_fulfilled > 0 AND fulfil_links <> 1) AS missing_or_duplicate_fulfil_link,
               count(*) FILTER (WHERE qty_fulfilled = 0 AND fulfil_links <> 0) AS unexpected_fulfil_link,
               count(*) FILTER (WHERE qty_received > 0 AND receipt_links <> 1) AS missing_or_duplicate_receipt_link,
               count(*) FILTER (WHERE qty_received = 0 AND receipt_links <> 0) AS unexpected_receipt_link
          FROM lc
    """
    line_sample_sql = """
        WITH lc AS (
            SELECT l.tenant_id, l.id AS line_id, l.transfer_order_id, l.line_number,
                   l.qty_requested, l.qty_fulfilled, l.qty_received,
                   COUNT(sl.id) FILTER (WHERE sl.role = 'FULFILL') AS fulfil_links,
                   COUNT(sl.id) FILTER (WHERE sl.role = 'RECEIPT') AS receipt_links
              FROM inventory_ledger.transfer_order_line l
              LEFT JOIN inventory_ledger.transfer_order_stage_link sl
                ON sl.tenant_id = l.tenant_id AND sl.transfer_order_line_id = l.id
             WHERE ($1::uuid IS NULL OR l.tenant_id = $1::uuid)
             GROUP BY l.tenant_id, l.id, l.transfer_order_id, l.line_number,
                      l.qty_requested, l.qty_fulfilled, l.qty_received
        )
        SELECT *
          FROM lc
         WHERE (qty_fulfilled > 0 AND fulfil_links <> 1)
            OR (qty_fulfilled = 0 AND fulfil_links <> 0)
            OR (qty_received > 0 AND receipt_links <> 1)
            OR (qty_received = 0 AND receipt_links <> 0)
         ORDER BY tenant_id, transfer_order_id, line_number, line_id
         LIMIT $2
    """
    header_sql = """
        WITH per_order AS (
            SELECT o.tenant_id, o.id AS transfer_order_id, o.status, o.fulfilment_status,
                   o.receipt_status,
                   COUNT(l.id) AS lines,
                   COUNT(*) FILTER (WHERE l.qty_fulfilled > 0) AS fulfilled_lines,
                   COUNT(*) FILTER (WHERE l.qty_received > 0) AS received_lines
              FROM inventory_ledger.transfer_order o
              LEFT JOIN inventory_ledger.transfer_order_line l
                ON l.tenant_id = o.tenant_id AND l.transfer_order_id = o.id
             WHERE ($1::uuid IS NULL OR o.tenant_id = $1::uuid)
             GROUP BY o.tenant_id, o.id, o.status, o.fulfilment_status, o.receipt_status
        )
        SELECT count(*) AS orders_checked,
               count(*) FILTER (WHERE fulfilment_status = 'FULFILLED'
                                AND (lines = 0 OR fulfilled_lines <> lines)) AS fulfilled_header_mismatch,
               count(*) FILTER (WHERE fulfilment_status = 'PARTIALLY_FULFILLED'
                                AND NOT (fulfilled_lines > 0 AND fulfilled_lines < lines)) AS partial_fulfilment_header_mismatch,
               count(*) FILTER (WHERE fulfilment_status = 'PENDING' AND fulfilled_lines > 0) AS pending_fulfilment_with_fulfilled_lines,
               count(*) FILTER (WHERE receipt_status = 'RECEIVED'
                                AND (lines = 0 OR received_lines <> lines)) AS received_header_mismatch,
               count(*) FILTER (WHERE receipt_status = 'PARTIALLY_RECEIVED'
                                AND NOT (received_lines > 0 AND received_lines < lines)) AS partial_receipt_header_mismatch,
               count(*) FILTER (WHERE receipt_status = 'PENDING' AND received_lines > 0) AS pending_receipt_with_received_lines
          FROM per_order
    """
    header_sample_sql = """
        WITH per_order AS (
            SELECT o.tenant_id, o.id AS transfer_order_id, o.status, o.fulfilment_status,
                   o.receipt_status,
                   COUNT(l.id) AS lines,
                   COUNT(*) FILTER (WHERE l.qty_fulfilled > 0) AS fulfilled_lines,
                   COUNT(*) FILTER (WHERE l.qty_received > 0) AS received_lines
              FROM inventory_ledger.transfer_order o
              LEFT JOIN inventory_ledger.transfer_order_line l
                ON l.tenant_id = o.tenant_id AND l.transfer_order_id = o.id
             WHERE ($1::uuid IS NULL OR o.tenant_id = $1::uuid)
             GROUP BY o.tenant_id, o.id, o.status, o.fulfilment_status, o.receipt_status
        )
        SELECT *
          FROM per_order
         WHERE (fulfilment_status = 'FULFILLED' AND (lines = 0 OR fulfilled_lines <> lines))
            OR (fulfilment_status = 'PARTIALLY_FULFILLED'
                AND NOT (fulfilled_lines > 0 AND fulfilled_lines < lines))
            OR (fulfilment_status = 'PENDING' AND fulfilled_lines > 0)
            OR (receipt_status = 'RECEIVED' AND (lines = 0 OR received_lines <> lines))
            OR (receipt_status = 'PARTIALLY_RECEIVED'
                AND NOT (received_lines > 0 AND received_lines < lines))
            OR (receipt_status = 'PENDING' AND received_lines > 0)
         ORDER BY tenant_id, transfer_order_id
         LIMIT $2
    """
    legs_sql = """
        WITH legs AS (
            SELECT tenant_id, inventory_transaction_id, source_line_ref, item_id, location_id,
                   SUM(qty_base) FILTER (WHERE qty_class = 'IN_TRANSIT') AS transit_qty,
                   SUM(qty_base) FILTER (WHERE qty_class = 'ON_HAND') AS onhand_qty
              FROM inventory_ledger.inventory_transaction_line
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, inventory_transaction_id, source_line_ref, item_id, location_id
        )
        SELECT count(*) AS links_checked,
               count(*) FILTER (
                   WHERE sl.role = 'FULFILL' AND (
                       COALESCE(lt.transit_qty, 0) IS DISTINCT FROM sl.qty
                       OR COALESCE(lf.onhand_qty, 0) IS DISTINCT FROM -sl.qty)
               ) AS fulfil_leg_mismatch,
               count(*) FILTER (
                   WHERE sl.role = 'RECEIPT' AND (
                       COALESCE(lt.transit_qty, 0) IS DISTINCT FROM -sl.qty
                       OR COALESCE(lo.onhand_qty, 0) IS DISTINCT FROM sl.qty)
               ) AS receipt_leg_mismatch
          FROM inventory_ledger.transfer_order_stage_link sl
          JOIN inventory_ledger.transfer_order_line l
            ON l.tenant_id = sl.tenant_id AND l.id = sl.transfer_order_line_id
          JOIN inventory_ledger.transfer_order o
            ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
          LEFT JOIN legs lt
            ON lt.tenant_id = sl.tenant_id AND lt.inventory_transaction_id = sl.inventory_transaction_id
           AND lt.source_line_ref = sl.line_number::text AND lt.item_id = l.item_id
           AND lt.location_id = (CASE WHEN o.in_transit_ownership = 'EXW' THEN o.to_location_id ELSE o.from_location_id END)
          LEFT JOIN legs lf
            ON lf.tenant_id = sl.tenant_id AND lf.inventory_transaction_id = sl.inventory_transaction_id
           AND lf.source_line_ref = sl.line_number::text AND lf.item_id = l.item_id
           AND lf.location_id = o.from_location_id
          LEFT JOIN legs lo
            ON lo.tenant_id = sl.tenant_id AND lo.inventory_transaction_id = sl.inventory_transaction_id
           AND lo.source_line_ref = sl.line_number::text AND lo.item_id = l.item_id
           AND lo.location_id = o.to_location_id
         WHERE ($1::uuid IS NULL OR sl.tenant_id = $1::uuid)
    """
    legs_sample_sql = """
        WITH legs AS (
            SELECT tenant_id, inventory_transaction_id, source_line_ref, item_id, location_id,
                   SUM(qty_base) FILTER (WHERE qty_class = 'IN_TRANSIT') AS transit_qty,
                   SUM(qty_base) FILTER (WHERE qty_class = 'ON_HAND') AS onhand_qty
              FROM inventory_ledger.inventory_transaction_line
             WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
             GROUP BY tenant_id, inventory_transaction_id, source_line_ref, item_id, location_id
        )
        SELECT sl.tenant_id, sl.id AS link_id, sl.transfer_order_id, sl.line_number, sl.role,
               sl.inventory_transaction_id, sl.qty,
               COALESCE(lt.transit_qty, 0) AS txn_in_transit_leg_qty,
               CASE WHEN sl.role = 'FULFILL' THEN COALESCE(lf.onhand_qty, 0)
                    ELSE COALESCE(lo.onhand_qty, 0) END AS txn_onhand_leg_qty
          FROM inventory_ledger.transfer_order_stage_link sl
          JOIN inventory_ledger.transfer_order_line l
            ON l.tenant_id = sl.tenant_id AND l.id = sl.transfer_order_line_id
          JOIN inventory_ledger.transfer_order o
            ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id
          LEFT JOIN legs lt
            ON lt.tenant_id = sl.tenant_id AND lt.inventory_transaction_id = sl.inventory_transaction_id
           AND lt.source_line_ref = sl.line_number::text AND lt.item_id = l.item_id
           AND lt.location_id = (CASE WHEN o.in_transit_ownership = 'EXW' THEN o.to_location_id ELSE o.from_location_id END)
          LEFT JOIN legs lf
            ON lf.tenant_id = sl.tenant_id AND lf.inventory_transaction_id = sl.inventory_transaction_id
           AND lf.source_line_ref = sl.line_number::text AND lf.item_id = l.item_id
           AND lf.location_id = o.from_location_id
          LEFT JOIN legs lo
            ON lo.tenant_id = sl.tenant_id AND lo.inventory_transaction_id = sl.inventory_transaction_id
           AND lo.source_line_ref = sl.line_number::text AND lo.item_id = l.item_id
           AND lo.location_id = o.to_location_id
         WHERE ($1::uuid IS NULL OR sl.tenant_id = $1::uuid)
           AND (
                (sl.role = 'FULFILL' AND (
                    COALESCE(lt.transit_qty, 0) IS DISTINCT FROM sl.qty
                    OR COALESCE(lf.onhand_qty, 0) IS DISTINCT FROM -sl.qty))
             OR (sl.role = 'RECEIPT' AND (
                    COALESCE(lt.transit_qty, 0) IS DISTINCT FROM -sl.qty
                    OR COALESCE(lo.onhand_qty, 0) IS DISTINCT FROM sl.qty))
           )
         ORDER BY sl.tenant_id, sl.transfer_order_id, sl.line_number, sl.role, sl.id
         LIMIT $2
    """
    link_row = await _row(conn, link_sql, tenant)
    assert link_row is not None
    link_flags = [
        "missing_txn", "missing_line", "wrong_txn_type", "wrong_txn_source", "bad_link_source",
        "line_number_mismatch", "order_mismatch", "qty_vs_stage_mismatch",
    ]
    link_metrics = {key: int(link_row[key]) for key in ["links_checked", *link_flags]}
    link_violations = sum(int(link_row[key]) for key in link_flags)
    line_row = await _row(conn, line_sql, tenant)
    assert line_row is not None
    line_flags = [
        "missing_or_duplicate_fulfil_link", "unexpected_fulfil_link",
        "missing_or_duplicate_receipt_link", "unexpected_receipt_link",
    ]
    line_metrics = {key: int(line_row[key]) for key in ["lines_checked", *line_flags]}
    line_violations = sum(int(line_row[key]) for key in line_flags)
    header_row = await _row(conn, header_sql, tenant)
    assert header_row is not None
    header_flags = [
        "fulfilled_header_mismatch", "partial_fulfilment_header_mismatch",
        "pending_fulfilment_with_fulfilled_lines", "received_header_mismatch",
        "partial_receipt_header_mismatch", "pending_receipt_with_received_lines",
    ]
    header_metrics = {key: int(header_row[key]) for key in ["orders_checked", *header_flags]}
    header_violations = sum(int(header_row[key]) for key in header_flags)
    legs_row = await _row(conn, legs_sql, tenant)
    assert legs_row is not None
    legs_metrics = {key: int(legs_row[key]) for key in ("links_checked", "fulfil_leg_mismatch", "receipt_leg_mismatch")}
    legs_violations = int(legs_row["fulfil_leg_mismatch"]) + int(legs_row["receipt_leg_mismatch"])
    return {
        "components": [
            {
                "name": "stage_link_resolution",
                "gating": True,
                "violations": link_violations,
                "metrics": link_metrics,
                "samples": await _samples(conn, link_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "every stage link resolves: txn = T-10 for FULFILL / T-11 for RECEIPT, source_doc_type TRANSFER_ORDER + source_doc_id = order; link source refs/line_number/order match the TO line; link qty = line.qty_fulfilled (FULFILL) or line.qty_received (RECEIPT).",
            },
            {
                "name": "line_stage_link_requirements",
                "gating": True,
                "violations": line_violations,
                "metrics": line_metrics,
                "samples": await _samples(conn, line_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "exactly one FULFILL link iff qty_fulfilled > 0; exactly one RECEIPT link iff qty_received > 0 (whole-line D-04; multiple T-11s across lines are represented by different line links).",
            },
            {
                "name": "header_status_vs_lines",
                "gating": True,
                "violations": header_violations,
                "metrics": header_metrics,
                "samples": await _samples(conn, header_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "fulfilment_status FULFILLED/PARTIALLY_FULFILLED/PENDING and receipt_status RECEIVED/PARTIALLY_RECEIVED/PENDING agree with per-line stage quantities. CLOSED/CANCELLED headers are not required to have a T-10 link.",
            },
            {
                "name": "link_ledger_legs",
                "gating": True,
                "violations": legs_violations,
                "metrics": legs_metrics,
                "samples": await _samples(conn, legs_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "the linked transaction's ledger legs match the link: FULFILL => IN_TRANSIT at the D-02 holder = +qty and ON_HAND at source = -qty; RECEIPT => IN_TRANSIT at holder = -qty and ON_HAND at destination = +qty.",
            },
        ],
        "notes": "C-18 follows M-14/D-09: stage_link is the provenance authority and 0040 retired transfer_order.posted_transaction_id. Multiple T-11 receipts per order across lines are supported.",
    }


# --------------------------------------------------------------------------- C-19
VALUE_ONLY_MOVEMENT_TYPES: tuple[str, ...] = (
    "COST_ONLY", "VARIANCE", "REVALUATION", "STANDARD_REVALUATION", "COGS_ADJUST",
    "LANDED_COST", "LANDED_COST_EST", "DROP_SHIP",
)

C19_EVENT_TYPES: tuple[str, ...] = (
    "wip.issued", "wip.completed", "wip.closed",
    "work_order.released", "work_order.built", "work_order.closed",
    "assembly.built", "assembly.unbuilt",
    "inventory.value.posted",
)


async def check_c19(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    close_sql = """
        WITH close_txns AS (
            SELECT wt.tenant_id, wt.id AS wip_txn_id, wt.work_order_id, wt.posted_transaction_id,
                   t.id AS txn_id, t.transaction_type, t.total_qty_base, t.total_value_base,
                   t.source_doc_type, t.source_doc_id
              FROM manufacturing.wip_transaction wt
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = wt.tenant_id AND t.id = wt.posted_transaction_id
             WHERE wt.wip_transaction_type = 'CLOSE' AND wt.status = 'POSTED'
               AND ($1::uuid IS NULL OR wt.tenant_id = $1::uuid)
        )
        SELECT count(*) AS close_txns_checked,
               count(*) FILTER (WHERE posted_transaction_id IS NULL) AS missing_posted_link,
               count(*) FILTER (WHERE txn_id IS NULL) AS missing_txn,
               count(*) FILTER (WHERE txn_id IS NOT NULL AND transaction_type IS DISTINCT FROM 'T-19') AS wrong_txn_type,
               count(*) FILTER (
                   WHERE txn_id IS NOT NULL AND (source_doc_type IS DISTINCT FROM 'WIP_TRANSACTION'
                                                 OR source_doc_id IS DISTINCT FROM wip_txn_id)
               ) AS wrong_source,
               count(*) FILTER (WHERE txn_id IS NOT NULL AND total_qty_base <> 0) AS nonzero_qty_header,
               count(*) FILTER (WHERE txn_id IS NOT NULL AND total_value_base = 0) AS zero_value_header
          FROM close_txns
    """
    close_sample_sql = """
        WITH close_txns AS (
            SELECT wt.tenant_id, wt.id AS wip_txn_id, wt.work_order_id, wt.posted_transaction_id,
                   t.id AS txn_id, t.transaction_type, t.total_qty_base, t.total_value_base,
                   t.source_doc_type, t.source_doc_id
              FROM manufacturing.wip_transaction wt
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = wt.tenant_id AND t.id = wt.posted_transaction_id
             WHERE wt.wip_transaction_type = 'CLOSE' AND wt.status = 'POSTED'
               AND ($1::uuid IS NULL OR wt.tenant_id = $1::uuid)
        )
        SELECT *
          FROM close_txns
         WHERE posted_transaction_id IS NULL OR txn_id IS NULL
            OR transaction_type IS DISTINCT FROM 'T-19'
            OR source_doc_type IS DISTINCT FROM 'WIP_TRANSACTION'
            OR source_doc_id IS DISTINCT FROM wip_txn_id
            OR total_qty_base <> 0 OR total_value_base = 0
         ORDER BY tenant_id, wip_txn_id
         LIMIT $2
    """
    t19_orphan_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.inventory_transaction t
         WHERE t.transaction_type = 'T-19' AND t.source_doc_type = 'WIP_TRANSACTION'
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND NOT EXISTS (
                SELECT 1 FROM manufacturing.wip_transaction wt
                 WHERE wt.tenant_id = t.tenant_id AND wt.id = t.source_doc_id
                   AND wt.wip_transaction_type = 'CLOSE' AND wt.status = 'POSTED')
    """
    t19_orphan_sample_sql = """
        SELECT t.tenant_id, t.id AS transaction_id, t.source_doc_id AS wip_transaction_id,
               t.total_qty_base, t.total_value_base
          FROM inventory_ledger.inventory_transaction t
         WHERE t.transaction_type = 'T-19' AND t.source_doc_type = 'WIP_TRANSACTION'
           AND ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND NOT EXISTS (
                SELECT 1 FROM manufacturing.wip_transaction wt
                 WHERE wt.tenant_id = t.tenant_id AND wt.id = t.source_doc_id
                   AND wt.wip_transaction_type = 'CLOSE' AND wt.status = 'POSTED')
         ORDER BY t.tenant_id, t.id
         LIMIT $2
    """
    line_shape_sql = """
        WITH close_txns AS (
            SELECT wt.tenant_id, wt.id AS wip_txn_id, wt.posted_transaction_id, t.id AS txn_id
              FROM manufacturing.wip_transaction wt
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = wt.tenant_id AND t.id = wt.posted_transaction_id
             WHERE wt.wip_transaction_type = 'CLOSE' AND wt.status = 'POSTED'
               AND ($1::uuid IS NULL OR wt.tenant_id = $1::uuid)
               AND t.id IS NOT NULL
        )
        SELECT count(DISTINCT ct.wip_txn_id) AS close_txns_with_txn,
               count(*) FILTER (WHERE l.id IS NULL) AS close_txn_without_t19_line,
               count(*) FILTER (WHERE l.id IS NOT NULL AND l.qty_base <> 0) AS nonzero_qty_lines,
               count(*) FILTER (WHERE l.id IS NOT NULL AND l.movement_type NOT IN
                   ('COST_ONLY', 'VARIANCE', 'REVALUATION', 'STANDARD_REVALUATION', 'COGS_ADJUST',
                    'LANDED_COST', 'LANDED_COST_EST', 'DROP_SHIP')) AS non_value_only_movement_lines,
               count(*) FILTER (WHERE l.id IS NOT NULL AND l.value_base = 0) AS zero_value_lines
          FROM close_txns ct
          LEFT JOIN inventory_ledger.inventory_transaction_line l
            ON l.tenant_id = ct.tenant_id AND l.inventory_transaction_id = ct.txn_id
    """
    line_shape_sample_sql = """
        WITH close_txns AS (
            SELECT wt.tenant_id, wt.id AS wip_txn_id, wt.posted_transaction_id, t.id AS txn_id
              FROM manufacturing.wip_transaction wt
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = wt.tenant_id AND t.id = wt.posted_transaction_id
             WHERE wt.wip_transaction_type = 'CLOSE' AND wt.status = 'POSTED'
               AND ($1::uuid IS NULL OR wt.tenant_id = $1::uuid)
               AND t.id IS NOT NULL
        )
        SELECT ct.tenant_id, ct.wip_txn_id, ct.txn_id, l.id AS line_id, l.qty_base, l.value_base,
               l.movement_type
          FROM close_txns ct
          LEFT JOIN inventory_ledger.inventory_transaction_line l
            ON l.tenant_id = ct.tenant_id AND l.inventory_transaction_id = ct.txn_id
         WHERE l.id IS NULL OR l.qty_base <> 0 OR l.value_base = 0
            OR l.movement_type NOT IN
               ('COST_ONLY', 'VARIANCE', 'REVALUATION', 'STANDARD_REVALUATION', 'COGS_ADJUST',
                'LANDED_COST', 'LANDED_COST_EST', 'DROP_SHIP')
         ORDER BY ct.tenant_id, ct.wip_txn_id, l.line_number NULLS FIRST
         LIMIT $2
    """
    wip_line_sql = """
        SELECT count(*) AS posted_wip_txns_checked,
               count(*) FILTER (WHERE wt.wip_transaction_type = 'CLOSE' AND wl.id IS NOT NULL) AS close_with_lines,
               count(*) FILTER (
                   WHERE wt.wip_transaction_type IN ('ISSUE', 'COMPLETION') AND wl.id IS NULL
               ) AS issue_or_completion_without_lines
          FROM manufacturing.wip_transaction wt
          LEFT JOIN manufacturing.wip_transaction_line wl
            ON wl.tenant_id = wt.tenant_id AND wl.wip_transaction_id = wt.id
         WHERE wt.status = 'POSTED'
           AND ($1::uuid IS NULL OR wt.tenant_id = $1::uuid)
    """
    wip_line_sample_sql = """
        SELECT wt.tenant_id, wt.id AS wip_txn_id, wt.wip_transaction_type, wt.work_order_id,
               COUNT(wl.id) AS line_rows
          FROM manufacturing.wip_transaction wt
          LEFT JOIN manufacturing.wip_transaction_line wl
            ON wl.tenant_id = wt.tenant_id AND wl.wip_transaction_id = wt.id
         WHERE wt.status = 'POSTED'
           AND ($1::uuid IS NULL OR wt.tenant_id = $1::uuid)
         GROUP BY wt.tenant_id, wt.id, wt.wip_transaction_type, wt.work_order_id
        HAVING (wt.wip_transaction_type = 'CLOSE' AND COUNT(wl.id) > 0)
            OR (wt.wip_transaction_type IN ('ISSUE', 'COMPLETION') AND COUNT(wl.id) = 0)
         ORDER BY wt.tenant_id, wt.id
         LIMIT $2
    """
    residual_sql = """
        SELECT count(*) AS work_orders_checked,
               count(*) FILTER (WHERE wo.status = 'CLOSED' AND wb.id IS NOT NULL
                                AND wb.wip_value <> 0) AS closed_wo_nonzero_wip,
               count(*) FILTER (WHERE wo.status = 'CLOSED' AND wb.id IS NOT NULL
                                AND wb.status IS DISTINCT FROM 'CLOSED') AS closed_wo_balance_not_closed,
               count(*) FILTER (WHERE wb.status = 'CLOSED' AND wb.wip_value <> 0) AS closed_balance_nonzero_wip,
               count(*) FILTER (WHERE wb.status = 'CLOSED'
                                AND wo.status IS DISTINCT FROM 'CLOSED') AS closed_balance_wo_not_closed
          FROM manufacturing.work_order wo
          LEFT JOIN manufacturing.work_order_wip_balance wb
            ON wb.tenant_id = wo.tenant_id AND wb.work_order_id = wo.id
         WHERE ($1::uuid IS NULL OR wo.tenant_id = $1::uuid)
    """
    residual_sample_sql = """
        SELECT wo.tenant_id, wo.id AS work_order_id, wo.status AS work_order_status,
               wb.id AS wip_balance_id, wb.status AS wip_balance_status, wb.wip_value
          FROM manufacturing.work_order wo
          LEFT JOIN manufacturing.work_order_wip_balance wb
            ON wb.tenant_id = wo.tenant_id AND wb.work_order_id = wo.id
         WHERE ($1::uuid IS NULL OR wo.tenant_id = $1::uuid)
           AND ((wo.status = 'CLOSED' AND wb.id IS NOT NULL AND wb.wip_value <> 0)
                OR (wo.status = 'CLOSED' AND wb.id IS NOT NULL AND wb.status IS DISTINCT FROM 'CLOSED')
                OR (wb.status = 'CLOSED' AND wb.wip_value <> 0)
                OR (wb.status = 'CLOSED' AND wo.status IS DISTINCT FROM 'CLOSED'))
         ORDER BY wo.tenant_id, wo.id
         LIMIT $2
    """
    comp_sql = """
        WITH comp AS (
            SELECT woc.id AS component_id, woc.tenant_id, wol.work_order_id,
                   wo.status AS wo_status, woc.qty_committed AS component_qty_committed,
                   COALESCE(SUM(GREATEST(ic.qty_committed - ic.qty_fulfilled - ic.released_qty, 0)), 0) AS outstanding,
                   COUNT(ic.id) AS commitment_rows
              FROM manufacturing.work_order_component woc
              JOIN manufacturing.work_order_line wol
                ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id
              JOIN manufacturing.work_order wo
                ON wo.tenant_id = wol.tenant_id AND wo.id = wol.work_order_id
              LEFT JOIN inventory_ledger.inventory_commitment ic
                ON ic.tenant_id = woc.tenant_id AND ic.source_type = 'WORK_ORDER'
               AND ic.source_line_ref = woc.id::text
             WHERE ($1::uuid IS NULL OR woc.tenant_id = $1::uuid)
             GROUP BY woc.id, woc.tenant_id, wol.work_order_id, wo.status, woc.qty_committed
        )
        SELECT count(*) AS components_checked,
               count(*) FILTER (WHERE component_qty_committed IS DISTINCT FROM outstanding) AS component_projection_mismatches,
               count(*) FILTER (WHERE wo_status IN ('CLOSED', 'CANCELLED', 'VOID')
                                AND outstanding <> 0) AS terminal_outstanding,
               count(*) FILTER (WHERE wo_status IN ('CLOSED', 'CANCELLED', 'VOID')
                                AND component_qty_committed <> 0) AS terminal_component_committed
          FROM comp
    """
    comp_sample_sql = """
        WITH comp AS (
            SELECT woc.id AS component_id, woc.tenant_id, wol.work_order_id,
                   wo.status AS wo_status, woc.qty_committed AS component_qty_committed,
                   COALESCE(SUM(GREATEST(ic.qty_committed - ic.qty_fulfilled - ic.released_qty, 0)), 0) AS outstanding,
                   COUNT(ic.id) AS commitment_rows
              FROM manufacturing.work_order_component woc
              JOIN manufacturing.work_order_line wol
                ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id
              JOIN manufacturing.work_order wo
                ON wo.tenant_id = wol.tenant_id AND wo.id = wol.work_order_id
              LEFT JOIN inventory_ledger.inventory_commitment ic
                ON ic.tenant_id = woc.tenant_id AND ic.source_type = 'WORK_ORDER'
               AND ic.source_line_ref = woc.id::text
             WHERE ($1::uuid IS NULL OR woc.tenant_id = $1::uuid)
             GROUP BY woc.id, woc.tenant_id, wol.work_order_id, wo.status, woc.qty_committed
        )
        SELECT *
          FROM comp
         WHERE component_qty_committed IS DISTINCT FROM outstanding
            OR (wo_status IN ('CLOSED', 'CANCELLED', 'VOID') AND outstanding <> 0)
            OR (wo_status IN ('CLOSED', 'CANCELLED', 'VOID') AND component_qty_committed <> 0)
         ORDER BY tenant_id, work_order_id, component_id
         LIMIT $2
    """
    wo_commitment_orphan_sql = """
        SELECT count(*) AS violations
          FROM inventory_ledger.inventory_commitment ic
         WHERE ic.source_type = 'WORK_ORDER'
           AND ($1::uuid IS NULL OR ic.tenant_id = $1::uuid)
           AND NOT EXISTS (
                SELECT 1 FROM manufacturing.work_order_component woc
                 WHERE woc.tenant_id = ic.tenant_id AND woc.id::text = ic.source_line_ref)
    """
    terminal_commit_sql = """
        WITH terminal AS (
            SELECT ic.id, ic.tenant_id, ic.status, ic.qty_committed, ic.qty_fulfilled,
                   ic.released_qty,
                   ic.qty_committed - ic.qty_fulfilled - ic.released_qty AS outstanding
              FROM inventory_ledger.inventory_commitment ic
              JOIN manufacturing.work_order_component woc
                ON woc.tenant_id = ic.tenant_id AND woc.id::text = ic.source_line_ref
              JOIN manufacturing.work_order_line wol
                ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id
              JOIN manufacturing.work_order wo
                ON wo.tenant_id = wol.tenant_id AND wo.id = wol.work_order_id
             WHERE ic.source_type = 'WORK_ORDER'
               AND wo.status IN ('CLOSED', 'CANCELLED', 'VOID')
               AND ($1::uuid IS NULL OR ic.tenant_id = $1::uuid)
        )
        SELECT count(*) AS terminal_commitments_checked,
               count(*) FILTER (WHERE outstanding <> 0) AS outstanding,
               count(*) FILTER (WHERE status NOT IN ('FULFILLED', 'RELEASED')) AS nonterminal_status
          FROM terminal
    """
    terminal_commit_sample_sql = """
        WITH terminal AS (
            SELECT ic.id, ic.tenant_id, ic.status, ic.qty_committed, ic.qty_fulfilled,
                   ic.released_qty,
                   ic.qty_committed - ic.qty_fulfilled - ic.released_qty AS outstanding
              FROM inventory_ledger.inventory_commitment ic
              JOIN manufacturing.work_order_component woc
                ON woc.tenant_id = ic.tenant_id AND woc.id::text = ic.source_line_ref
              JOIN manufacturing.work_order_line wol
                ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id
              JOIN manufacturing.work_order wo
                ON wo.tenant_id = wol.tenant_id AND wo.id = wol.work_order_id
             WHERE ic.source_type = 'WORK_ORDER'
               AND wo.status IN ('CLOSED', 'CANCELLED', 'VOID')
               AND ($1::uuid IS NULL OR ic.tenant_id = $1::uuid)
        )
        SELECT *
          FROM terminal
         WHERE outstanding <> 0 OR status NOT IN ('FULFILLED', 'RELEASED')
         ORDER BY tenant_id, id
         LIMIT $2
    """
    events_sql = """
        SELECT event_type, aggregate_type, aggregate_id::text AS aggregate_id
          FROM platform.outbox_event
         WHERE event_type = ANY($2::text[])
           AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    wo_event_rows_sql = """
        SELECT id, tenant_id, status, qty_ordered, qty_built, released_at
          FROM manufacturing.work_order
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    wip_event_rows_sql = """
        SELECT id, tenant_id, wip_transaction_type, status, posted_transaction_id
          FROM manufacturing.wip_transaction
         WHERE status = 'POSTED' AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    build_event_rows_sql = """
        SELECT id, tenant_id, status FROM manufacturing.assembly_build
         WHERE status = 'POSTED' AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
        UNION ALL
        SELECT id, tenant_id, status FROM manufacturing.assembly_unbuild
         WHERE status = 'POSTED' AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """

    close_row = await _row(conn, close_sql, tenant)
    assert close_row is not None
    close_flags = ("missing_posted_link", "missing_txn", "wrong_txn_type", "wrong_source", "nonzero_qty_header", "zero_value_header")
    close_metrics = {key: int(close_row[key]) for key in ("close_txns_checked", *close_flags)}
    close_violations = sum(int(close_row[key]) for key in close_flags)
    orphan_row = await _row(conn, t19_orphan_sql, tenant)
    assert orphan_row is not None
    t19_orphan_violations = int(orphan_row["violations"])
    line_shape_row = await _row(conn, line_shape_sql, tenant)
    assert line_shape_row is not None
    line_shape_flags = (
        "close_txn_without_t19_line", "nonzero_qty_lines", "non_value_only_movement_lines", "zero_value_lines",
    )
    line_shape_metrics = {key: int(line_shape_row[key]) for key in ("close_txns_with_txn", *line_shape_flags)}
    line_shape_violations = sum(int(line_shape_row[key]) for key in line_shape_flags)
    wip_line_row = await _row(conn, wip_line_sql, tenant)
    assert wip_line_row is not None
    wip_line_flags = ("close_with_lines", "issue_or_completion_without_lines")
    wip_line_metrics = {key: int(wip_line_row[key]) for key in ("posted_wip_txns_checked", *wip_line_flags)}
    wip_line_violations = sum(int(wip_line_row[key]) for key in wip_line_flags)
    residual_row = await _row(conn, residual_sql, tenant)
    assert residual_row is not None
    residual_flags = (
        "closed_wo_nonzero_wip", "closed_wo_balance_not_closed", "closed_balance_nonzero_wip",
        "closed_balance_wo_not_closed",
    )
    residual_metrics = {key: int(residual_row[key]) for key in ("work_orders_checked", *residual_flags)}
    residual_violations = sum(int(residual_row[key]) for key in residual_flags)
    comp_row = await _row(conn, comp_sql, tenant)
    assert comp_row is not None
    comp_flags = ("component_projection_mismatches", "terminal_outstanding", "terminal_component_committed")
    comp_metrics = {key: int(comp_row[key]) for key in ("components_checked", *comp_flags)}
    comp_violations = sum(int(comp_row[key]) for key in comp_flags)
    wo_orphan_row = await _row(conn, wo_commitment_orphan_sql, tenant)
    assert wo_orphan_row is not None
    wo_orphan_violations = int(wo_orphan_row["violations"])
    terminal_row = await _row(conn, terminal_commit_sql, tenant)
    assert terminal_row is not None
    terminal_metrics = {key: int(terminal_row[key]) for key in ("terminal_commitments_checked", "outstanding", "nonterminal_status")}
    terminal_violations = terminal_metrics["outstanding"] + terminal_metrics["nonterminal_status"]

    # Events: required = T-15..T-19 + close/lifecycle events the delivered writers emit.
    event_rows = await _rows(conn, events_sql, tenant, list(C19_EVENT_TYPES))
    seen_events = {
        (str(row["event_type"]), str(row["aggregate_id"])): str(row["aggregate_type"])
        for row in event_rows
    }
    expected_events: list[dict[str, str]] = []
    for row in await _rows(conn, wo_event_rows_sql, tenant):
        wo_id = str(row["id"])
        status = str(row["status"])
        if row["released_at"] is not None:
            expected_events.append({"event_type": "work_order.released", "aggregate_id": wo_id, "aggregate_type": "WORK_ORDER", "source": "work_order.released_at"})
        if status == "BUILT" or (
            status == "CLOSED" and row["qty_built"] is not None and row["qty_ordered"] is not None
            and row["qty_built"] >= row["qty_ordered"] and row["qty_built"] > 0
        ):
            expected_events.append({"event_type": "work_order.built", "aggregate_id": wo_id, "aggregate_type": "WORK_ORDER", "source": "work_order built quantity"})
        if status == "CLOSED":
            expected_events.append({"event_type": "work_order.closed", "aggregate_id": wo_id, "aggregate_type": "WORK_ORDER", "source": "work_order.status=CLOSED"})
    for row in await _rows(conn, wip_event_rows_sql, tenant):
        wip_id = str(row["id"])
        txn_type = str(row["wip_transaction_type"])
        event_type = {"ISSUE": "wip.issued", "COMPLETION": "wip.completed", "CLOSE": "wip.closed"}.get(txn_type)
        if event_type:
            expected_events.append({"event_type": event_type, "aggregate_id": wip_id, "aggregate_type": "WIP_TRANSACTION", "source": f"wip_transaction {txn_type} POSTED"})
        if txn_type == "CLOSE" and row["posted_transaction_id"] is not None:
            expected_events.append(
                {
                    "event_type": "inventory.value.posted",
                    "aggregate_id": str(row["posted_transaction_id"]),
                    "aggregate_type": "inventory_transaction",
                    "source": "T-19 posted for WIP close",
                }
            )
    for row in await _rows(conn, build_event_rows_sql, tenant):
        build_id = str(row["id"])
        # assembly_unbuild rows are not distinguishable by status alone; query both event types and accept
        # the one that matches the actual writer path (built vs unbuilt) by checking either is present.
        expected_events.append(
            {
                "event_type": "assembly.built_or_unbuilt",
                "aggregate_id": build_id,
                "aggregate_type": "ASSEMBLY_BUILD_OR_UNBUILD",
                "source": "assembly_build/unbuild POSTED",
            }
        )
    # Resolve assembly build/unbuild expectations precisely (the UNION above loses the relation name).
    assembly_rows = await _rows(
        conn,
        "SELECT id, tenant_id, 'assembly.built' AS event_type, 'ASSEMBLY_BUILD' AS aggregate_type"
        " FROM manufacturing.assembly_build WHERE status = 'POSTED' AND ($1::uuid IS NULL OR tenant_id = $1::uuid)"
        " UNION ALL "
        "SELECT id, tenant_id, 'assembly.unbuilt' AS event_type, 'ASSEMBLY_UNBUILD' AS aggregate_type"
        " FROM manufacturing.assembly_unbuild WHERE status = 'POSTED' AND ($1::uuid IS NULL OR tenant_id = $1::uuid)",
        tenant,
    )
    expected_events = [event for event in expected_events if event["event_type"] != "assembly.built_or_unbuilt"]
    for row in assembly_rows:
        expected_events.append(
            {
                "event_type": str(row["event_type"]),
                "aggregate_id": str(row["id"]),
                "aggregate_type": str(row["aggregate_type"]),
                "source": "assembly build/unbuild POSTED",
            }
        )
    deduped_expected: dict[tuple[str, str], dict[str, str]] = {}
    for event in expected_events:
        deduped_expected.setdefault((event["event_type"], event["aggregate_id"]), event)
    missing_events: list[dict[str, str]] = []
    for key, expected in deduped_expected.items():
        seen_type = seen_events.get(key)
        if seen_type is None or seen_type != expected["aggregate_type"]:
            missing_events.append(expected)
    missing_events.sort(key=lambda item: (item["event_type"], item["aggregate_id"]))
    return {
        "components": [
            {
                "name": "wip_close_t19_transaction",
                "gating": True,
                "violations": close_violations + t19_orphan_violations,
                "metrics": {**close_metrics, "t19_without_posted_close_source": t19_orphan_violations},
                "samples": (
                    await _samples(conn, close_sample_sql, tenant=tenant, limit=sample_limit)
                    + await _samples(conn, t19_orphan_sample_sql, tenant=tenant, limit=sample_limit)
                ),
                "note": "POSTED CLOSE wip_transaction -> posted_transaction_id resolves to a real T-19 (total_qty_base=0, non-zero residual value) sourced WIP_TRANSACTION/this close id; every T-19 sourced to WIP_TRANSACTION resolves to a POSTED CLOSE wip transaction (no orphan T-19).",
            },
            {
                "name": "wip_close_t19_line_shape",
                "gating": True,
                "violations": line_shape_violations,
                "metrics": line_shape_metrics,
                "samples": await _samples(conn, line_shape_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "T-19 from a WIP close has at least one value-only line: qty_base=0, value_base>0, movement_type in the value-only classes (COST_ONLY for close); header has no quantity movement.",
            },
            {
                "name": "wip_transaction_line_shape",
                "gating": True,
                "violations": wip_line_violations,
                "metrics": wip_line_metrics,
                "samples": await _samples(conn, wip_line_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "POSTED ISSUE/COMPLETION wip transactions have at least one wip_transaction_line; POSTED CLOSE is header-only (no wip_transaction_line).",
            },
            {
                "name": "closed_work_order_residual",
                "gating": True,
                "violations": residual_violations,
                "metrics": residual_metrics,
                "samples": await _samples(conn, residual_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "a CLOSED work order with a wip_balance row has wip_value=0 and status CLOSED; a CLOSED wip balance implies the work order is CLOSED. Non-WIP closed work orders without a wip balance row are not flagged.",
            },
            {
                "name": "work_order_component_commitments",
                "gating": True,
                "violations": comp_violations + wo_orphan_violations,
                "metrics": {**comp_metrics, "wo_commitments_without_component": wo_orphan_violations},
                "samples": await _samples(conn, comp_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "per work_order_component: qty_committed = SUM(outstanding WORK_ORDER commitments for the component); terminal WOs (CLOSED/CANCELLED/VOID) have zero outstanding and component qty_committed=0; every WORK_ORDER commitment references an existing component.",
            },
            {
                "name": "terminal_work_order_commitments",
                "gating": True,
                "violations": terminal_violations,
                "metrics": terminal_metrics,
                "samples": await _samples(conn, terminal_commit_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "for terminal WOs every WORK_ORDER commitment has outstanding=0 (qty_committed - qty_fulfilled - released_qty) and status FULFILLED|RELEASED (no leak after close/void/cancel).",
            },
            {
                "name": "manufacturing_events",
                "gating": True,
                "violations": len(missing_events),
                "metrics": {
                    "expected_events": len(deduped_expected),
                    "seen_events": len(seen_events),
                    "missing_events": len(missing_events),
                },
                "samples": missing_events[:sample_limit] if sample_limit > 0 else [],
                "note": "required outbox events for the delivered writers: wip.issued (POSTED ISSUE), wip.completed (POSTED COMPLETION), wip.closed (POSTED CLOSE), work_order.released (released_at), work_order.built (BUILT or CLOSED with qty_built>=qty_ordered>0), work_order.closed (CLOSED), assembly.built/unbuilt (POSTED build/unbuild), inventory.value.posted (T-19 aggregate id). Target-only events (reschedule/operation.completed/eco.implemented/scheduling.run.completed/compat) are not required.",
            },
        ],
        "notes": "C-19 covers the M-22 close/T-19/commitment/event contract on final rows. Zero-residual closes are status-only (no CLOSE wip transaction, no T-19, no wip.closed) and are legal; a zero-value T-19 is flagged. Reversal/reopen gaps from review 11 residuals are not re-gated here.",
    }


# --------------------------------------------------------------------------- C-20
async def check_c20(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    ledger_sql = """
        SELECT count(*) AS transactions_total,
               count(*) FILTER (WHERE t.fiscal_period_id IS NULL) AS null_period,
               count(*) FILTER (WHERE t.fiscal_period_id IS NOT NULL AND fp.id IS NULL) AS missing_period_row,
               count(*) FILTER (WHERE fp.id IS NOT NULL
                                AND t.transaction_date NOT BETWEEN fp.start_date AND fp.end_date) AS date_outside_period,
               count(*) FILTER (WHERE fp.id IS NOT NULL AND fp.status IS DISTINCT FROM 'OPEN') AS non_open_period_refs,
               count(*) FILTER (WHERE fp.id IS NOT NULL AND fp.period_key LIKE 'AUTO-%') AS auto_period_refs
          FROM inventory_ledger.inventory_transaction t
          LEFT JOIN platform.fiscal_period fp
            ON fp.tenant_id = t.tenant_id AND fp.id = t.fiscal_period_id
         WHERE ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
    """
    ledger_sample_sql = """
        SELECT t.tenant_id, t.id AS transaction_id, t.ledger_sequence, t.transaction_type,
               t.transaction_date, t.fiscal_period_id, fp.id AS period_found,
               fp.period_key, fp.start_date, fp.end_date, fp.status AS period_status
          FROM inventory_ledger.inventory_transaction t
          LEFT JOIN platform.fiscal_period fp
            ON fp.tenant_id = t.tenant_id AND fp.id = t.fiscal_period_id
         WHERE ($1::uuid IS NULL OR t.tenant_id = $1::uuid)
           AND (t.fiscal_period_id IS NULL OR fp.id IS NULL
                OR t.transaction_date NOT BETWEEN fp.start_date AND fp.end_date)
         ORDER BY t.tenant_id, t.ledger_sequence, t.id
         LIMIT $2
    """
    flags_sql = """
        SELECT count(*) AS transactions_total,
               count(*) FILTER (WHERE is_backdated AND backdated_original_date IS NULL) AS backdated_without_original,
               count(*) FILTER (WHERE NOT is_backdated AND backdated_original_date IS NOT NULL) AS original_without_backdated,
               count(*) FILTER (WHERE period_shifted AND fiscal_period_id IS NULL) AS shifted_without_period,
               count(*) FILTER (WHERE period_shifted AND NOT is_backdated) AS shifted_without_backdated,
               count(*) FILTER (WHERE period_shifted AND backdated_original_date IS NOT NULL
                                AND backdated_original_date >= transaction_date) AS shifted_original_not_earlier,
               count(*) FILTER (WHERE NOT period_shifted AND is_backdated
                                AND backdated_original_date IS DISTINCT FROM transaction_date) AS backdated_original_not_equal_date
          FROM inventory_ledger.inventory_transaction
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    flags_sample_sql = """
        SELECT tenant_id, id AS transaction_id, ledger_sequence, transaction_date,
               fiscal_period_id, is_backdated, backdated_original_date, period_shifted
          FROM inventory_ledger.inventory_transaction
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND ((is_backdated AND backdated_original_date IS NULL)
                OR (NOT is_backdated AND backdated_original_date IS NOT NULL)
                OR (period_shifted AND fiscal_period_id IS NULL)
                OR (period_shifted AND NOT is_backdated)
                OR (period_shifted AND backdated_original_date IS NOT NULL
                    AND backdated_original_date >= transaction_date)
                OR (NOT period_shifted AND is_backdated
                    AND backdated_original_date IS DISTINCT FROM transaction_date))
         ORDER BY tenant_id, ledger_sequence, id
         LIMIT $2
    """
    cost_sql = """
        SELECT count(*) AS cost_entries_total,
               count(*) FILTER (WHERE e.fiscal_period_id IS NULL) AS null_period,
               count(*) FILTER (WHERE e.fiscal_period_id IS NOT NULL AND fp.id IS NULL) AS missing_period_row,
               count(*) FILTER (WHERE fp.id IS NOT NULL
                                AND e.effective_date NOT BETWEEN fp.start_date AND fp.end_date) AS effective_date_outside_period,
               count(*) FILTER (WHERE t.id IS NOT NULL AND t.fiscal_period_id IS NOT NULL
                                AND e.fiscal_period_id IS DISTINCT FROM t.fiscal_period_id) AS mismatch_with_transaction_period,
               count(*) FILTER (WHERE e.period_shifted AND e.fiscal_period_id IS NULL) AS shifted_without_period,
               count(*) FILTER (WHERE t.id IS NOT NULL
                                AND e.period_shifted IS DISTINCT FROM t.period_shifted) AS period_shifted_mismatch_with_transaction
          FROM costing.cost_ledger_entry e
          LEFT JOIN platform.fiscal_period fp
            ON fp.tenant_id = e.tenant_id AND fp.id = e.fiscal_period_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = e.tenant_id AND t.id = e.inventory_transaction_id
         WHERE ($1::uuid IS NULL OR e.tenant_id = $1::uuid)
    """
    cost_sample_sql = """
        SELECT e.tenant_id, e.id AS cost_entry_id, e.item_cost_id, e.inventory_transaction_id,
               e.movement_type, e.effective_date, e.fiscal_period_id, e.period_shifted,
               fp.period_key, t.fiscal_period_id AS transaction_period_id,
               t.period_shifted AS transaction_period_shifted
          FROM costing.cost_ledger_entry e
          LEFT JOIN platform.fiscal_period fp
            ON fp.tenant_id = e.tenant_id AND fp.id = e.fiscal_period_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = e.tenant_id AND t.id = e.inventory_transaction_id
         WHERE ($1::uuid IS NULL OR e.tenant_id = $1::uuid)
           AND (e.fiscal_period_id IS NULL OR fp.id IS NULL
                OR e.effective_date NOT BETWEEN fp.start_date AND fp.end_date
                OR (t.id IS NOT NULL AND t.fiscal_period_id IS NOT NULL
                    AND e.fiscal_period_id IS DISTINCT FROM t.fiscal_period_id)
                OR (e.period_shifted AND e.fiscal_period_id IS NULL)
                OR (t.id IS NOT NULL AND e.period_shifted IS DISTINCT FROM t.period_shifted))
         ORDER BY e.tenant_id, e.entry_seq, e.id
         LIMIT $2
    """
    landed_sql = """
        SELECT count(*) AS landed_total,
               count(*) FILTER (WHERE lc.status = 'POSTED') AS posted_total,
               count(*) FILTER (WHERE lc.status = 'POSTED'
                                AND (lc.fiscal_period_id IS NULL OR fp.id IS NULL)) AS posted_missing_period,
               count(*) FILTER (WHERE lc.status = 'POSTED' AND ev.id IS NULL) AS posted_missing_txn,
               count(*) FILTER (WHERE lc.status = 'POSTED' AND ev.id IS NOT NULL
                                AND ev.fiscal_period_id IS DISTINCT FROM lc.fiscal_period_id) AS posted_period_mismatch,
               count(*) FILTER (WHERE lc.status <> 'POSTED' AND lc.fiscal_period_id IS NOT NULL) AS unposted_with_period
          FROM costing.landed_cost lc
          LEFT JOIN platform.fiscal_period fp
            ON fp.tenant_id = lc.tenant_id AND fp.id = lc.fiscal_period_id
          LEFT JOIN inventory_ledger.inventory_transaction ev
            ON ev.tenant_id = lc.tenant_id AND ev.id = lc.posted_transaction_id
         WHERE ($1::uuid IS NULL OR lc.tenant_id = $1::uuid)
    """
    landed_sample_sql = """
        SELECT lc.tenant_id, lc.id AS landed_cost_id, lc.status, lc.fiscal_period_id,
               lc.posted_transaction_id, ev.id AS txn_found, ev.fiscal_period_id AS txn_period_id,
               lc.vendor_bill_id
          FROM costing.landed_cost lc
          LEFT JOIN inventory_ledger.inventory_transaction ev
            ON ev.tenant_id = lc.tenant_id AND ev.id = lc.posted_transaction_id
         WHERE ($1::uuid IS NULL OR lc.tenant_id = $1::uuid)
           AND lc.status = 'POSTED'
           AND (lc.fiscal_period_id IS NULL OR ev.id IS NULL
                OR ev.fiscal_period_id IS DISTINCT FROM lc.fiscal_period_id)
         ORDER BY lc.tenant_id, lc.id
         LIMIT $2
    """
    auto_sql = """
        SELECT count(*) AS auto_periods,
               count(*) FILTER (WHERE status <> 'OPEN') AS non_open_auto,
               count(*) FILTER (WHERE start_date <> date_trunc('month', start_date)::date
                                OR end_date <> (date_trunc('month', start_date) + interval '1 month - 1 day')::date) AS bad_bounds,
               count(*) FILTER (WHERE period_key <> 'AUTO-' || to_char(start_date, 'YYYY-MM')) AS bad_key
          FROM platform.fiscal_period
         WHERE period_key LIKE 'AUTO-%'
           AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    auto_sample_sql = """
        SELECT tenant_id, id AS fiscal_period_id, period_key, status, start_date, end_date
          FROM platform.fiscal_period
         WHERE period_key LIKE 'AUTO-%'
           AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
           AND (status <> 'OPEN' OR start_date <> date_trunc('month', start_date)::date
                OR end_date <> (date_trunc('month', start_date) + interval '1 month - 1 day')::date
                OR period_key <> 'AUTO-' || to_char(start_date, 'YYYY-MM'))
         ORDER BY tenant_id, period_key
         LIMIT $2
    """
    overlap_sql = """
        SELECT count(*) AS violating_pairs
          FROM platform.fiscal_period a
          JOIN platform.fiscal_period b
            ON b.tenant_id = a.tenant_id AND a.id < b.id
           AND a.period_key NOT LIKE 'AUTO-%' AND b.period_key NOT LIKE 'AUTO-%'
           AND a.start_date <= b.end_date AND b.start_date <= a.end_date
         WHERE ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
    """
    overlap_sample_sql = """
        SELECT a.tenant_id, a.id AS period_a_id, a.period_key AS period_a_key,
               b.id AS period_b_id, b.period_key AS period_b_key,
               a.start_date AS a_start, a.end_date AS a_end, b.start_date AS b_start, b.end_date AS b_end
          FROM platform.fiscal_period a
          JOIN platform.fiscal_period b
            ON b.tenant_id = a.tenant_id AND a.id < b.id
           AND a.period_key NOT LIKE 'AUTO-%' AND b.period_key NOT LIKE 'AUTO-%'
           AND a.start_date <= b.end_date AND b.start_date <= a.end_date
         WHERE ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
         ORDER BY a.tenant_id, a.start_date, b.start_date
         LIMIT $2
    """
    residual_sql = """
        SELECT
            (SELECT count(*) FROM costing.landed_cost
              WHERE status <> 'POSTED' AND fiscal_period_id IS NULL
                AND ($1::uuid IS NULL OR tenant_id = $1::uuid)) AS unposted_landed_null_period,
            (SELECT count(*) FROM platform.fiscal_period
              WHERE period_key LIKE 'AUTO-%' AND ($1::uuid IS NULL OR tenant_id = $1::uuid)) AS auto_periods
    """
    variance_sql = """
        SELECT count(*) AS variance_total,
               count(*) FILTER (WHERE v.fiscal_period_id IS NULL) AS null_period,
               count(*) FILTER (WHERE v.fiscal_period_id IS NOT NULL AND fp.id IS NULL) AS missing_period_row,
               count(*) FILTER (WHERE t.id IS NOT NULL AND t.fiscal_period_id IS NOT NULL
                                AND v.fiscal_period_id IS DISTINCT FROM t.fiscal_period_id) AS mismatch_with_transaction_period
          FROM costing.cost_variance v
          LEFT JOIN platform.fiscal_period fp
            ON fp.tenant_id = v.tenant_id AND fp.id = v.fiscal_period_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = v.tenant_id AND t.id = v.inventory_transaction_id
         WHERE ($1::uuid IS NULL OR v.tenant_id = $1::uuid)
    """
    variance_sample_sql = """
        SELECT v.tenant_id, v.id AS cost_variance_id, v.variance_type, v.fiscal_period_id,
               fp.period_key, v.inventory_transaction_id,
               t.fiscal_period_id AS transaction_period_id
          FROM costing.cost_variance v
          LEFT JOIN platform.fiscal_period fp
            ON fp.tenant_id = v.tenant_id AND fp.id = v.fiscal_period_id
          LEFT JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = v.tenant_id AND t.id = v.inventory_transaction_id
         WHERE ($1::uuid IS NULL OR v.tenant_id = $1::uuid)
           AND (v.fiscal_period_id IS NULL OR fp.id IS NULL
                OR (t.id IS NOT NULL AND t.fiscal_period_id IS NOT NULL
                    AND v.fiscal_period_id IS DISTINCT FROM t.fiscal_period_id))
         ORDER BY v.tenant_id, v.created_at, v.id
         LIMIT $2
    """
    ledger_row = await _row(conn, ledger_sql, tenant)
    assert ledger_row is not None
    ledger_flags = ("null_period", "missing_period_row", "date_outside_period")
    ledger_metrics = {key: int(ledger_row[key]) for key in ("transactions_total", "non_open_period_refs", "auto_period_refs", *ledger_flags)}
    ledger_violations = sum(int(ledger_row[key]) for key in ledger_flags)
    flags_row = await _row(conn, flags_sql, tenant)
    assert flags_row is not None
    flag_keys = (
        "backdated_without_original", "original_without_backdated", "shifted_without_period",
        "shifted_without_backdated", "shifted_original_not_earlier", "backdated_original_not_equal_date",
    )
    flags_metrics = {key: int(flags_row[key]) for key in ("transactions_total", *flag_keys)}
    flags_violations = sum(int(flags_row[key]) for key in flag_keys)
    cost_row = await _row(conn, cost_sql, tenant)
    assert cost_row is not None
    cost_flags = (
        "null_period", "missing_period_row", "effective_date_outside_period", "mismatch_with_transaction_period",
        "shifted_without_period", "period_shifted_mismatch_with_transaction",
    )
    cost_metrics = {key: int(cost_row[key]) for key in ("cost_entries_total", *cost_flags)}
    cost_violations = sum(int(cost_row[key]) for key in cost_flags)
    landed_row = await _row(conn, landed_sql, tenant)
    assert landed_row is not None
    landed_flags = ("posted_missing_period", "posted_missing_txn", "posted_period_mismatch")
    landed_metrics = {key: int(landed_row[key]) for key in ("landed_total", "posted_total", "unposted_with_period", *landed_flags)}
    landed_violations = sum(int(landed_row[key]) for key in landed_flags)
    auto_row = await _row(conn, auto_sql, tenant)
    assert auto_row is not None
    auto_flags = ("non_open_auto", "bad_bounds", "bad_key")
    auto_metrics = {key: int(auto_row[key]) for key in ("auto_periods", *auto_flags)}
    auto_violations = sum(int(auto_row[key]) for key in auto_flags)
    overlap_row = await _row(conn, overlap_sql, tenant)
    assert overlap_row is not None
    overlap_violations = int(overlap_row["violating_pairs"])
    variance_row = await _row(conn, variance_sql, tenant)
    assert variance_row is not None
    variance_flags = ("null_period", "missing_period_row", "mismatch_with_transaction_period")
    variance_metrics = {key: int(variance_row[key]) for key in ("variance_total", *variance_flags)}
    variance_violations = sum(int(variance_row[key]) for key in variance_flags)
    residual_row = await _row(conn, residual_sql, tenant)
    assert residual_row is not None
    return {
        "components": [
            {
                "name": "ledger_fiscal_period_consistency",
                "gating": True,
                "violations": ledger_violations,
                "metrics": ledger_metrics,
                "samples": await _samples(conn, ledger_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "every inventory_transaction has a non-null fiscal_period_id resolving to a platform.fiscal_period row whose [start_date,end_date] contains the effective transaction_date (shifted postings carry the shifted date). non_open_period_refs and auto_period_refs are reported, not gated: a posted row may reference a period that finance closed later, and AUTO-YYYY-MM is the repo default-calendar extension.",
            },
            {
                "name": "backdate_and_shift_flag_invariants",
                "gating": True,
                "violations": flags_violations,
                "metrics": flags_metrics,
                "samples": await _samples(conn, flags_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "is_backdated => backdated_original_date NOT NULL; NOT is_backdated => original NULL; period_shifted => is_backdated and fiscal_period_id and original date earlier than effective transaction_date; a non-shifted backdated posting keeps original date = transaction_date (R-06 reversal-in-open is not backdated).",
            },
            {
                "name": "cost_ledger_entry_fiscal_period",
                "gating": True,
                "violations": cost_violations,
                "metrics": cost_metrics,
                "samples": await _samples(conn, cost_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "every cost_ledger_entry has a non-null fiscal_period_id whose period contains effective_date; when the entry is linked to an inventory_transaction its period equals the transaction's fiscal_period_id and its period_shifted flag equals the transaction's (F2, 0040).",
            },
            {
                "name": "landed_cost_fiscal_period",
                "gating": True,
                "violations": landed_violations,
                "metrics": landed_metrics,
                "samples": await _samples(conn, landed_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "POSTED landed_cost has a fiscal_period_id and a posted_transaction_id whose transaction carries the same period; DRAFT/unposted landed costs may have NULL period (FISC-05 baseline residual before post).",
            },
            {
                "name": "auto_period_default_calendar_shape",
                "gating": True,
                "violations": auto_violations,
                "metrics": auto_metrics,
                "samples": await _samples(conn, auto_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "repo-default AUTO-YYYY-MM periods (D-23 extension) are OPEN and cover exactly their month; the key matches start_date's YYYY-MM. AUTO rows are distinguishable by prefix and are ignored once a tenant has explicit periods (explicit-period precedence is a writer rule; historical AUTO rows may coexist).",
            },
            {
                "name": "explicit_calendar_overlaps",
                "gating": True,
                "violations": overlap_violations,
                "metrics": {"violating_pairs": overlap_violations},
                "samples": await _samples(conn, overlap_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "non-AUTO (explicit finance) fiscal periods per tenant do not overlap; the writer rejects ambiguous overlaps at posting, this audits calendar integrity. AUTO periods are excluded (they may coexist with later explicit calendars).",
            },
            {
                "name": "cost_variance_fiscal_period",
                "gating": True,
                "violations": variance_violations,
                "metrics": variance_metrics,
                "samples": await _samples(conn, variance_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "W1 (0040): cost_variance.fiscal_period_id is written by the T-06 landed-cost absorption variance posting from the variance transaction's fiscal period; every cost_variance row must have a resolvable period that matches its linked transaction (when one exists).",
            },
            {
                "name": "fiscal_residual_columns_report",
                "gating": False,
                "violations": 0,
                "metrics": {key: int(residual_row[key]) for key in ("unposted_landed_null_period", "auto_periods")},
                "samples": [],
                "note": "REPORT ONLY: DRAFT landed costs legitimately have no period until POST; AUTO periods count is the extension footprint.",
            },
        ],
        "notes": "C-20 audit is row-state based: it cannot prove that a period was OPEN at posting time. Non-OPEN period references are reported (not gated); rejected postings write nothing and are covered by the fiscal fixture tests. Legacy pre-M-23 rows with NULL fiscal_period_id are flagged for rebuild/repair (append-only transactions cannot be backfilled). Since 0040: cost_ledger_entry.period_shifted must equal its transaction's flag and cost_variance.fiscal_period_id is gated (both written by the posting paths; W1/F2).",
    }


# --------------------------------------------------------------------------- C-21
async def check_c21(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    versions_sql = """
        SELECT id, tenant_id, code, name, status, effective_from, effective_to,
               activated_at, activated_by
          FROM costing.cost_version
         WHERE ($1::uuid IS NULL OR tenant_id = $1::uuid)
         ORDER BY tenant_id, effective_from, id
    """
    window_sql = """
        SELECT count(*) AS violating_pairs
          FROM costing.standard_cost a
          JOIN costing.standard_cost b
            ON a.tenant_id = b.tenant_id AND a.item_id = b.item_id
           AND a.cost_category_id = b.cost_category_id AND a.id < b.id
           AND a.effective_from <= COALESCE(b.effective_to, DATE '9999-12-31')
           AND b.effective_from <= COALESCE(a.effective_to, DATE '9999-12-31')
         WHERE ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
    """
    window_sample_sql = """
        SELECT a.tenant_id, a.item_id, a.cost_category_id,
               a.id AS standard_cost_a, a.cost_version_id AS version_a,
               a.effective_from AS a_from, a.effective_to AS a_to,
               b.id AS standard_cost_b, b.cost_version_id AS version_b,
               b.effective_from AS b_from, b.effective_to AS b_to
          FROM costing.standard_cost a
          JOIN costing.standard_cost b
            ON a.tenant_id = b.tenant_id AND a.item_id = b.item_id
           AND a.cost_category_id = b.cost_category_id AND a.id < b.id
           AND a.effective_from <= COALESCE(b.effective_to, DATE '9999-12-31')
           AND b.effective_from <= COALESCE(a.effective_to, DATE '9999-12-31')
         WHERE ($1::uuid IS NULL OR a.tenant_id = $1::uuid)
         ORDER BY a.tenant_id, a.item_id, a.cost_category_id, a.effective_from
         LIMIT $2
    """
    reval_sql = """
        WITH reval AS (
            SELECT r.id, r.tenant_id, r.status, r.cost_version_id, r.posted_transaction_id,
                   t.id AS txn_id, t.transaction_type, t.source_doc_type, t.source_doc_id,
                   t.total_value_base, cv.id AS version_id
              FROM costing.cost_revaluation r
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = r.tenant_id AND t.id = r.posted_transaction_id
              LEFT JOIN costing.cost_version cv
                ON cv.tenant_id = r.tenant_id AND cv.id = r.cost_version_id
             WHERE r.revaluation_type = 'STANDARD_CHANGE'
               AND ($1::uuid IS NULL OR r.tenant_id = $1::uuid)
        )
        SELECT count(*) AS revaluations_checked,
               count(*) FILTER (WHERE status <> 'POSTED') AS not_posted,
               count(*) FILTER (WHERE cost_version_id IS NULL OR version_id IS NULL) AS missing_version,
               count(*) FILTER (WHERE posted_transaction_id IS NULL OR txn_id IS NULL) AS missing_txn,
               count(*) FILTER (
                   WHERE txn_id IS NOT NULL AND (transaction_type IS DISTINCT FROM 'T-24'
                        OR source_doc_type IS DISTINCT FROM 'COST_REVALUATION'
                        OR source_doc_id IS DISTINCT FROM id)
               ) AS wrong_txn_link,
               count(*) FILTER (
                   WHERE txn_id IS NOT NULL AND NOT EXISTS (
                       SELECT 1 FROM costing.cost_revaluation_line rl
                        WHERE rl.tenant_id = r.tenant_id AND rl.cost_revaluation_id = r.id
                          AND rl.inventory_transaction_id = r.txn_id)
               ) AS missing_linked_line,
               count(*) FILTER (
                   WHERE txn_id IS NOT NULL AND EXISTS (
                       SELECT 1 FROM costing.cost_revaluation_line rl
                        WHERE rl.tenant_id = r.tenant_id AND rl.cost_revaluation_id = r.id
                          AND rl.inventory_transaction_id IS DISTINCT FROM r.txn_id)
               ) AS line_txn_mismatch,
               count(*) FILTER (
                   WHERE txn_id IS NOT NULL AND NOT EXISTS (
                       SELECT 1 FROM costing.cost_ledger_entry e
                        WHERE e.tenant_id = r.tenant_id AND e.inventory_transaction_id = r.txn_id
                          AND e.movement_type = 'REVALUE')
               ) AS missing_revalue_entry,
               count(*) FILTER (
                   WHERE txn_id IS NOT NULL AND total_value_base <> COALESCE((
                       SELECT SUM(e.value_delta) FROM costing.cost_ledger_entry e
                        WHERE e.tenant_id = r.tenant_id AND e.inventory_transaction_id = r.txn_id
                          AND e.movement_type = 'REVALUE'), 0)
               ) AS revalue_value_mismatch
          FROM reval r
    """
    reval_sample_sql = """
        WITH reval AS (
            SELECT r.id, r.tenant_id, r.status, r.cost_version_id, r.posted_transaction_id,
                   t.id AS txn_id, t.transaction_type, t.source_doc_type, t.source_doc_id,
                   t.total_value_base, cv.id AS version_id
              FROM costing.cost_revaluation r
              LEFT JOIN inventory_ledger.inventory_transaction t
                ON t.tenant_id = r.tenant_id AND t.id = r.posted_transaction_id
              LEFT JOIN costing.cost_version cv
                ON cv.tenant_id = r.tenant_id AND cv.id = r.cost_version_id
             WHERE r.revaluation_type = 'STANDARD_CHANGE'
               AND ($1::uuid IS NULL OR r.tenant_id = $1::uuid)
        )
        SELECT r.tenant_id, r.id AS cost_revaluation_id, r.status, r.cost_version_id,
               r.posted_transaction_id, r.txn_id, r.transaction_type, r.source_doc_type,
               r.source_doc_id, r.total_value_base,
               (SELECT COALESCE(SUM(e.value_delta), 0) FROM costing.cost_ledger_entry e
                 WHERE e.tenant_id = r.tenant_id AND e.inventory_transaction_id = r.txn_id
                   AND e.movement_type = 'REVALUE') AS revalue_entry_value
          FROM reval r
         WHERE r.status <> 'POSTED'
            OR r.cost_version_id IS NULL OR r.version_id IS NULL
            OR r.posted_transaction_id IS NULL OR r.txn_id IS NULL
            OR r.transaction_type IS DISTINCT FROM 'T-24'
            OR r.source_doc_type IS DISTINCT FROM 'COST_REVALUATION'
            OR r.source_doc_id IS DISTINCT FROM r.id
            OR NOT EXISTS (SELECT 1 FROM costing.cost_revaluation_line rl
                            WHERE rl.tenant_id = r.tenant_id AND rl.cost_revaluation_id = r.id
                              AND rl.inventory_transaction_id = r.txn_id)
            OR EXISTS (SELECT 1 FROM costing.cost_revaluation_line rl
                        WHERE rl.tenant_id = r.tenant_id AND rl.cost_revaluation_id = r.id
                          AND rl.inventory_transaction_id IS DISTINCT FROM r.txn_id)
            OR NOT EXISTS (SELECT 1 FROM costing.cost_ledger_entry e
                            WHERE e.tenant_id = r.tenant_id AND e.inventory_transaction_id = r.txn_id
                              AND e.movement_type = 'REVALUE')
            OR r.total_value_base <> COALESCE((
                SELECT SUM(e.value_delta) FROM costing.cost_ledger_entry e
                 WHERE e.tenant_id = r.tenant_id AND e.inventory_transaction_id = r.txn_id
                   AND e.movement_type = 'REVALUE'), 0)
         ORDER BY r.tenant_id, r.id
         LIMIT $2
    """
    events_sql = """
        SELECT aggregate_type, aggregate_id::text AS aggregate_id, event_type,
               payload #>> '{data,cost_version_id}' AS payload_version_id,
               published_at
          FROM platform.outbox_event
         WHERE event_type = 'standard_cost.revalued'
           AND ($1::uuid IS NULL OR tenant_id = $1::uuid)
    """
    version_rows = await _rows(conn, versions_sql, tenant)
    versions_checked = len(version_rows)
    by_tenant: dict[str, list[Mapping[str, Any]]] = {}
    for row in version_rows:
        by_tenant.setdefault(str(row["tenant_id"]), []).append(row)
    version_issues: list[dict[str, Any]] = []
    active_total = 0
    superseded_total = 0
    planned_total = 0
    for tenant_key, rows in sorted(by_tenant.items()):
        active = [row for row in rows if str(row["status"]) == "ACTIVE"]
        superseded = [row for row in rows if str(row["status"]) == "SUPERSEDED"]
        planned = [row for row in rows if str(row["status"]) == "PLANNED"]
        active_total += len(active)
        superseded_total += len(superseded)
        planned_total += len(planned)
        if len(active) > 1:
            version_issues.append(
                {"tenant_id": tenant_key, "problem": "multiple_active_versions", "active_version_ids": [str(row["id"]) for row in active]}
            )
        if superseded and len(active) != 1:
            version_issues.append(
                {"tenant_id": tenant_key, "problem": "superseded_without_single_active", "active_count": len(active), "superseded_count": len(superseded)}
            )
        for row in [*active, *superseded]:
            if row["activated_at"] is None:
                version_issues.append(
                    {"tenant_id": tenant_key, "problem": "activated_version_without_activated_at", "cost_version_id": str(row["id"]), "status": str(row["status"])}
                )
    event_rows = await _rows(conn, events_sql, tenant)
    event_by_aggregate: dict[str, Mapping[str, Any]] = {str(row["aggregate_id"]): row for row in event_rows}
    event_issues: list[dict[str, Any]] = []
    expected_event_versions = [
        row for row in version_rows if str(row["status"]) in ("ACTIVE", "SUPERSEDED")
    ]
    for row in expected_event_versions:
        version_id = str(row["id"])
        event = event_by_aggregate.get(version_id)
        if event is None:
            event_issues.append(
                {"tenant_id": str(row["tenant_id"]), "cost_version_id": version_id, "status": str(row["status"]), "problem": "missing_standard_cost_revalued_event"}
            )
            continue
        if str(event["aggregate_type"]) != "cost_version":
            event_issues.append(
                {"tenant_id": str(row["tenant_id"]), "cost_version_id": version_id, "problem": "wrong_event_aggregate_type", "aggregate_type": str(event["aggregate_type"])}
            )
        if event["payload_version_id"] is not None and str(event["payload_version_id"]) != version_id:
            event_issues.append(
                {"tenant_id": str(row["tenant_id"]), "cost_version_id": version_id, "problem": "event_payload_version_mismatch", "payload_version_id": str(event["payload_version_id"])}
            )
    window_row = await _row(conn, window_sql, tenant)
    assert window_row is not None
    reval_row = await _row(conn, reval_sql, tenant)
    assert reval_row is not None
    reval_flags = (
        "not_posted", "missing_version", "missing_txn", "wrong_txn_link", "missing_linked_line",
        "line_txn_mismatch", "missing_revalue_entry", "revalue_value_mismatch",
    )
    reval_metrics = {key: int(reval_row[key]) for key in ("revaluations_checked", *reval_flags)}
    reval_violations = sum(int(reval_row[key]) for key in reval_flags)
    unpublished_events = sum(1 for row in event_rows if row["published_at"] is None)
    return {
        "components": [
            {
                "name": "active_cost_version_uniqueness",
                "gating": True,
                "violations": len(version_issues),
                "metrics": {
                    "versions_checked": versions_checked,
                    "tenants_with_versions": len(by_tenant),
                    "active_versions": active_total,
                    "superseded_versions": superseded_total,
                    "planned_versions": planned_total,
                },
                "samples": version_issues[:sample_limit] if sample_limit > 0 else [],
                "note": "M-24: at most one ACTIVE cost_version per tenant (no scope column; tenant is the scope); if any SUPERSEDED version exists exactly one ACTIVE remains; ACTIVE/SUPERSEDED versions have activated_at. No DB partial unique on ACTIVE: the service + advisory lock enforce it, so this gate is the post-condition audit.",
            },
            {
                "name": "standard_cost_effective_window_overlap",
                "gating": True,
                "violations": int(window_row["violating_pairs"]),
                "metrics": {"violating_pairs": int(window_row["violating_pairs"])},
                "samples": await _samples(conn, window_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "standard_cost effective windows do not overlap per (tenant,item,category); activation closes prior windows and the installed trigger enforces non-overlap (same-day prior rows become one-day historical windows).",
            },
            {
                "name": "standard_change_revaluation_chain",
                "gating": True,
                "violations": reval_violations,
                "metrics": reval_metrics,
                "samples": await _samples(conn, reval_sample_sql, tenant=tenant, limit=sample_limit),
                "note": "every STANDARD_CHANGE cost_revaluation is POSTED with a cost_version, a real T-24 sourced COST_REVALUATION/doc id, linked cost_revaluation_line rows pointing at that transaction, a REVALUE cost_ledger_entry for the transaction and entry value sum = T-24 total_value_base. No gate that every activation must produce T-24 (no-change activation and later on-hand/cost changes are legal); the chain is gated where a STANDARD_CHANGE document exists.",
            },
            {
                "name": "standard_cost_revalued_events",
                "gating": True,
                "violations": len(event_issues),
                "metrics": {
                    "activated_versions_checked": len(expected_event_versions),
                    "standard_cost_revalued_events": len(event_rows),
                    "unpublished_events": unpublished_events,
                    "event_issues": len(event_issues),
                },
                "samples": event_issues[:sample_limit] if sample_limit > 0 else [],
                "note": "one standard_cost.revalued outbox event per ACTIVE/SUPERSEDED version (aggregate_type cost_version, aggregate_id = version id, payload data.cost_version_id = version id when present); unpublished_events is report-only (relay timing), event presence is gated.",
            },
        ],
        "notes": "C-21 audits the M-24 post-conditions that are visible from final rows: one ACTIVE per tenant, standard windows, STANDARD_CHANGE T-24 chain, and activation events. It does not assert that every on-hand STANDARD cost object was revalued on every activation (no-change activation is legal; later postings change on-hand/cost).",
    }


# --------------------------------------------------------------------------- C-08
_SERIAL_C08_MODULE: Any = None


def _serial_c08_module() -> Any:
    """Load p3-ledger's C-08 helper (SQL + classification) without importing the app package.

    The helper (``app/modules/traceability_numbered/serial_c08.py``) is owned by p3-ledger; this
    runner reuses its ``C08_SQL`` and ``_classify`` so the runner and the ledger test suite cannot
    drift on the serial state-derivation rules. If the helper is absent (pre-0039 tree) C-08 cannot
    be evaluated: the registry entry should then be kept in ``NOT_EVALUATED`` (see gates.md).
    """
    global _SERIAL_C08_MODULE
    if _SERIAL_C08_MODULE is not None:
        return _SERIAL_C08_MODULE
    path = ROOT / "app" / "modules" / "traceability_numbered" / "serial_c08.py"
    if not path.is_file():
        raise ToolError(
            "C-08 helper app/modules/traceability_numbered/serial_c08.py is not present "
            "(p3-ledger 0039_serial_projection_writers is required for C-08)"
        )
    spec = importlib.util.spec_from_file_location("phase3_checks_serial_c08", path)
    if spec is None or spec.loader is None:
        raise ToolError(f"cannot load C-08 helper {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _SERIAL_C08_MODULE = module
    return module


async def check_c08(conn: Any, tenant: Any, sample_limit: int) -> dict[str, Any]:
    """C-08 serial projection audit using p3-ledger's ``C08_SQL`` + classification.

    Scope: serials with history or state <> UNKNOWN. Per serial: SUM(balance.qty_on_hand) across all
    balance rows <= 1 / >= 0 and consistent with the expected state; latest positioning event
    (event NOT IN COMMITTED/RELEASED) defines expected location/bin/status/ownership; expected state
    = FULFILLED / SCRAPPED (event SCRAPPED or removed, to_location NULL) / COMMITTED (active serial
    allocation) / IN_TRANSIT (positive IN_TRANSIT balance) / AVAILABLE; active allocation on a
    terminal/in-transit state or COMMITTED without allocation is inconsistent; missing positioning
    history is reported.
    """
    module = _serial_c08_module()
    sql = str(module.C08_SQL).replace(":tenant", "$1")
    rows = await _rows(conn, sql, tenant)
    component_names = (
        "missing_positioning_history",
        "serial_qty_over_one",
        "serial_qty_negative",
        "serial_qty_vs_state",
        "state_mismatch",
        "location_mismatch",
        "bin_mismatch",
        "status_mismatch",
        "ownership_mismatch",
        "allocation_active_on_terminal_state",
        "committed_without_active_allocation",
    )
    counts: dict[str, int] = {name: 0 for name in component_names}
    findings: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        issues = list(module._classify(record))
        for issue in issues:
            if issue not in counts:
                raise ToolError(f"C-08 helper returned unknown issue kind {issue!r}")
            counts[issue] += 1
        if issues and len(findings) < max(0, sample_limit):
            findings.append(
                {
                    "tenant_id": str(record["tenant_id"]),
                    "serial_id": str(record["serial_id"]),
                    "serial_number": record["serial_number"],
                    "issues": issues,
                    "state": record["state"],
                    "expected_state": module.expected_serial_state(
                        record["positioning_event"],
                        record["to_location_id"],
                        active_allocations=record["active_allocations"],
                        has_intransit=bool(record["has_intransit"]),
                    ),
                    "positioning_event": record["positioning_event"],
                    "serial_qty": _jsonable(record["serial_qty"]),
                    "active_allocations": int(record["active_allocations"]),
                    "current_location_id": str(record["current_location_id"]) if record["current_location_id"] else None,
                    "current_bin_id": str(record["current_bin_id"]) if record["current_bin_id"] else None,
                    "current_status_id": str(record["current_status_id"]) if record["current_status_id"] else None,
                    "ownership": record["ownership"],
                    "to_location_id": str(record["to_location_id"]) if record["to_location_id"] else None,
                    "to_bin_id": str(record["to_bin_id"]) if record["to_bin_id"] else None,
                    "to_status_id": str(record["to_status_id"]) if record["to_status_id"] else None,
                    "to_ownership": record["positioning_ownership"],
                }
            )
    violations = sum(counts.values())
    return {
        "components": [
            {
                "name": "serial_projection",
                "gating": True,
                "violations": violations,
                "metrics": {
                    "scope_count": len(rows),
                    "components": counts,
                    "issue_kinds": sum(1 for value in counts.values() if value),
                },
                "samples": findings,
                "note": "C-08 via p3-ledger's C08_SQL/_classify (M-18): scope = serials with history or state<>UNKNOWN; SUM(balance.qty_on_hand)<=1 and >=0; latest positioning event (COMMITTED/RELEASED excluded) sets state/location/bin/status/ownership; expected state FULFILLED/SCRAPPED/COMMITTED/IN_TRANSIT/AVAILABLE; allocation consistency and missing positioning history are gated. Not a NetSuite parity claim; bin and IN_TRANSIT state follow the delivered M-18 writers.",
            }
        ],
        "notes": "C-08 reuses the p3-ledger helper's exact SQL and state derivation (no duplicated rules). Requires migration 0039_serial_projection_writers; the runner refuses C-08 (exit 2) if the helper is absent rather than reporting a false PASS.",
    }


# --------------------------------------------------------------------------- registry + runner
CHECK_FUNCS: dict[str, Any] = {
    "C-01": check_c01,
    "C-02a": check_c02a,
    "C-02b": check_c02b,
    "C-03": check_c03,
    "C-04": check_c04,
    "C-05": check_c05,
    "C-06": check_c06,
    "C-07": check_c07,
    "C-08": check_c08,
    "C-09": check_c09,
    "C-10": check_c10,
    "C-11": check_c11,
    "C-12": check_c12,
    "C-13": check_c13,
    "C-14": check_c14,
    "C-15": check_c15,
    "C-16": check_c16,
    "C-17": check_c17,
    "C-18": check_c18,
    "C-19": check_c19,
    "C-20": check_c20,
    "C-21": check_c21,
}
assert set(CHECK_FUNCS) == set(CHECK_BY_ID), "CHECK_FUNCS and CHECK_SPECS drifted"


async def run_checks(
    conn: Any, check_ids: Sequence[str], *, tenant: Any = None, sample_limit: int = 10
) -> list[dict[str, Any]]:
    """Run the selected checks on an existing connection (caller owns the read-only transaction)."""
    results: list[dict[str, Any]] = []
    for cid in check_ids:
        spec = CHECK_BY_ID[cid]
        raw = await CHECK_FUNCS[cid](conn, tenant, sample_limit)
        components = list(raw.get("components", []))
        for component in components:
            component.setdefault("gating", True)
            component.setdefault("violations", 0)
            component.setdefault("metrics", {})
            component.setdefault("samples", [])
        gated_violations = sum(
            int(component["violations"]) for component in components if component.get("gating", True)
        )
        findings = sum(int(component["violations"]) for component in components)
        if spec.kind == "report-only":
            status = "REPORT"
            violations = 0
        else:
            status = "PASS" if gated_violations == 0 else "FAIL"
            violations = gated_violations
        result: dict[str, Any] = {
            "id": spec.id,
            "title": spec.title,
            "kind": spec.kind,
            "status": status,
            "rule": spec.rule,
            "authority": spec.authority,
            "violations": violations,
            "findings": findings,
            "components": components,
            "notes": raw.get("notes", ""),
        }
        if "metrics" in raw:
            result["metrics"] = raw["metrics"]
        results.append(result)
    return results


def build_report(
    results: Sequence[Mapping[str, Any]],
    *,
    label: str,
    dsn_redacted: str,
    database: Mapping[str, Any],
    read_only: Mapping[str, Any],
    filters: Mapping[str, Any],
) -> dict[str, Any]:
    gates = [item for item in results if item["kind"] == "gate"]
    report_only = [item for item in results if item["kind"] == "report-only"]
    gate_failures = [item["id"] for item in gates if item["status"] == "FAIL"]
    summary = {
        "selected": len(results),
        "gates": len(gates),
        "gates_passed": sum(1 for item in gates if item["status"] == "PASS"),
        "gates_failed": len(gate_failures),
        "gate_failures": gate_failures,
        "gate_violations": sum(int(item["violations"]) for item in gates),
        "report_only": len(report_only),
        "report_only_findings": sum(int(item["findings"]) for item in report_only),
        "all_selected_gates_pass": not gate_failures,
    }
    return {
        "report_schema": REPORT_SCHEMA,
        "tool_version": TOOL_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "label": label,
        "database": dict(database),
        "dsn_redacted": dsn_redacted,
        "read_only": dict(read_only),
        "filters": dict(filters),
        "summary": summary,
        "checks": list(results),
        "not_evaluated": [dict(item) for item in NOT_EVALUATED],
    }


def report_exit_code(report: Mapping[str, Any]) -> int:
    """0 when every selected gate passed (report-only findings never fail); 1 otherwise."""
    return 1 if report.get("summary", {}).get("gate_failures") else 0


def _component_breakdown(check: Mapping[str, Any]) -> list[str]:
    parts: list[str] = []
    for component in check.get("components", []):
        if component.get("violations", 0) and (component.get("gating", True) or check["kind"] == "report-only"):
            parts.append(f"{component['name']}={component['violations']}")
    return parts


def format_human(report: Mapping[str, Any]) -> str:
    """Render a concise PASS/FAIL/REPORT human summary."""
    lines: list[str] = []
    summary = report["summary"]
    tenant = report.get("filters", {}).get("tenant") or "all"
    lines.append(
        f"Phase 3 checks (read-only): {summary['selected']} selected — "
        f"{summary['gates']} gate(s), {summary['report_only']} report-only; tenant={tenant}; "
        f"read_only={report.get('read_only', {}).get('observed_transaction_read_only', 'unknown')}"
    )
    for check in report["checks"]:
        label = check["status"]
        if label == "PASS":
            tail = " — 0 gate violations"
        elif label == "FAIL":
            tail = " — " + ", ".join(_component_breakdown(check))
            if check.get("violations"):
                tail += f" (gate violations={check['violations']})"
        else:  # REPORT
            tail = f" — {check['findings']} finding(s), NOT a gate"
        lines.append(f"[{label}] {check['id']} {check['title']}{tail}")
        if label == "FAIL":
            for component in check.get("components", []):
                if not component.get("gating", True) or not component.get("violations"):
                    continue
                for sample in component.get("samples", [])[:2]:
                    lines.append(
                        "    - "
                        + component["name"]
                        + ": "
                        + json.dumps(sample, sort_keys=True, default=str)
                    )
        if label == "REPORT" and check.get("findings"):
            for component in check.get("components", []):
                if not component.get("violations"):
                    continue
                for sample in component.get("samples", [])[:1]:
                    lines.append(
                        "    - "
                        + component["name"]
                        + ": "
                        + json.dumps(sample, sort_keys=True, default=str)
                    )
    if report.get("not_evaluated"):
        lines.append("Not evaluated by this runner: " + ", ".join(item["id"] for item in report["not_evaluated"]))
    overall = "PASS" if summary["all_selected_gates_pass"] else "FAIL"
    lines.append(
        f"Summary: gates {summary['gates_passed']}/{summary['gates']} passed, "
        f"{summary['gates_failed']} failed, {summary['gate_violations']} gate violation(s); "
        f"report-only findings={summary['report_only_findings']} — overall {overall}"
    )
    if summary["gate_failures"]:
        lines.append("Failed gates: " + ", ".join(summary["gate_failures"]))
    return "\n".join(lines)


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="phase3_checks.py",
        description=(
            "Read-only Phase 3 reconciliation and legal-state gates (C-01..C-21 relevant subset) "
            "for SCM Suite inventory. Prints PASS/FAIL/REPORT; never writes."
        ),
        epilog=(
            "Exit codes: 0 = all selected gate checks PASS (report-only findings do not fail); "
            "1 = at least one selected gate FAILED; 2 = usage/connection/query/output/read-only error. "
            "See inventory-data-model/phase3/gates.md."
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
        help="Comma-separated check ids to run (e.g. C-04,C-05 or c-4,17); repeatable. Default: all.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="IDS",
        help="Comma-separated check ids to exclude from the selection; repeatable.",
    )
    parser.add_argument("--kind", choices=("gate", "report-only"), default=None, help="Only run checks of this kind.")
    parser.add_argument("--tenant", default=None, help="Restrict row checks to one tenant UUID (partition/expected-FK catalog checks stay global).")
    parser.add_argument("--list", action="store_true", help="List registered checks and exit.")
    parser.add_argument("--label", default="unlabelled", help="Free-text label stored in the report.")
    parser.add_argument("--sample-limit", type=int, default=10, help="Maximum samples per component (0..100; default 10).")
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


async def run_report(args: argparse.Namespace, check_ids: Sequence[str]) -> dict[str, Any]:
    dsn = _resolve_dsn(args)
    tenant: Any = None
    if args.tenant:
        try:
            import uuid as _uuid

            tenant = _uuid.UUID(str(args.tenant))
        except (ValueError, TypeError) as exc:
            raise ToolError(f"--tenant is not a valid UUID: {args.tenant!r}") from exc
    try:
        conn = await asyncpg.connect(
            dsn,
            timeout=float(args.connect_timeout),
            server_settings={
                "default_transaction_read_only": "on",
                "statement_timeout": str(int(args.statement_timeout_ms)),
                "application_name": "phase3_checks",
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
            results = await run_checks(conn, check_ids, tenant=tenant, sample_limit=int(args.sample_limit))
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


def _flatten_filters(values: Sequence[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for raw in values:
        for part in str(raw).split(","):
            if part.strip():
                out.append(part.strip())
    return out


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
        check_ids = select_check_ids(args.checks, args.exclude, args.kind)
    except ValueError as exc:
        print(f"phase3_checks: error: {exc}", file=sys.stderr)
        return 2
    if not check_ids:
        print("phase3_checks: error: no checks selected by the given filters", file=sys.stderr)
        return 2
    try:
        report = asyncio.run(run_report(args, check_ids))
    except ToolError as exc:
        print(f"phase3_checks: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("phase3_checks: interrupted", file=sys.stderr)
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
            print(f"phase3_checks: error: cannot write {output_path}: {_short_error(exc)}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2, default=_jsonable))
    else:
        print(format_human(report))
    return report_exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
