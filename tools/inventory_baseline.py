#!/usr/bin/env python3
"""Phase 0 read-only installed-schema baseline and broken-state probes for SCM Suite inventory.

This tool is an **observational** baseline for the inventory remediation plan
(``inventory-data-model/GAP-REMEDIATION-PLAN.md`` Revision 2, Phase 0; review 06
additions M-22..M-24 / C-19..C-21).  It captures what is installed in a PostgreSQL
database and counts rows matching the known broken states so the remediation can be
measured before and after.  It does **not** prove correctness: a probe count of zero
means only that no rows matched that SQL against this snapshot.

Read-only guarantees
--------------------
* The connection requests ``default_transaction_read_only=on`` as a startup setting.
* Every query runs in one explicit ``REPEATABLE READ READ ONLY`` transaction.
* The tool issues only ``SELECT`` / catalog reads (plus session ``SHOW``-style
  ``current_setting`` reads); it never issues INSERT/UPDATE/DELETE/DDL.
* The run refuses to continue unless ``transaction_read_only`` is observed as ``on``.

Output
------
Deterministic-shaped JSON (sorted keys, sorted lists, stable key names) written to
``--output`` with: database identity/version, Alembic revision, table inventory and
row counts, installed core-schema constraints/indexes/triggers/partitions/RLS/grants,
an expected-vs-installed diff against ``inventory-data-model/inventory-data-model.json``
(87 core tables + 57 minimum core partitions [48 fixed costing months + 6 serial months + 3 default] + 43 migration-only FKs / 302 installed FKs; head 0043 adds P4-4a defaults/maintenance for the three non-core partitioned parents; head 0044 adds the reporting revenue source/views outside the core baseline; core baseline is unchanged),
and the probe results.

Usage
-----
    export DATABASE_URL='postgresql://user:pass@host:5432/db'
    python3 tools/inventory_baseline.py \\
        --output inventory-data-model/phase0/audit.before.json \\
        --label prod-before --pretty

Exit codes: 0 = baseline captured (default; probe findings do not fail the run);
1 = ``--strict`` and at least one strict condition failed; 2 = usage, connection,
catalog-query, or output-write failure (or a read-only guarantee could not be
confirmed), with a diagnostic on stderr and no partial report written.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODEL = ROOT / "inventory-data-model" / "inventory-data-model.json"
DEFAULT_VERSIONS_DIR = ROOT / "app" / "migrations" / "versions"
REPORT_SCHEMA = "inventory-phase0-baseline/1"
TOOL_VERSION = "1.0.0"

#: The six schemas covered by the 87-table core inventory data model (head 0041; 0042 adds only a platform table).
CORE_SCHEMAS: tuple[str, ...] = (
    "consigned",
    "costing",
    "counts",
    "inventory_ledger",
    "item_master",
    "traceability",
)

#: Expected-model targets for the Phase 0 baseline, updated after Phase 2 slices 1-3
#: (17 posted-link indexes, 33 C-14/systematic FKs added in metadata, 3 default partitions)
#: and Phase 3A head 0039: 0037 adds inventory_ledger.transfer_order_stage_link (87th table,
#: 4 stage-link FKs + the in_transit holder FK); 0038 adds 4 import_batch link FKs in metadata
#: (no new table). Core metadata FKs 260 = 303 installed - 43 migration-only.
#: 0039 replaces the serial-projection trigger functions only; 0040 retires the W1 unowned columns
#: (balance_lot.qty_committed/expiry_date, serial customer_ref/specific_cost + history customer_ref,
#: legacy TO posted_transaction_id/line qty_committed) and adds posted-immutability triggers (no
#: table/FK/partition count change; two metadata indexes and one check are dropped).
#: Phase 4 P4-1 / D-07 (head 0041_group_average_consolidation): costing.group_average_balance
#: is removed (one fewer core table), taking its 3 metadata FKs, 2 checks, 3 unique/PK
#: constraints and 2 explicit indexes with it: 86 core tables, 257 metadata FKs = 300 installed - 43.
#: Phase 4 P4-3 / D-09 (head 0042_source_document_registry): adds the global platform source-document
#: registry table (no tenant_id, no FK) outside the six core schemas; core tables/partitions/FK
#: targets above are unchanged (86 / 57 / 43 / 257 / 300).
#: Tranche 2 (head 0044_reporting_completeness): reporting.revenue_transaction + 23 reporting views (outside core baseline).
#: Phase 4 P4-4a (head 0043_partition_defaults): adds DEFAULT partitions + month maintenance for the
#: three non-core partitioned parents (platform.audit_event, platform.outbox_event,
#: replenishment.demand_history); no core table/FK/partition change (86 / 57 / 43 / 257 / 300).
#: Core partition diff accepts contiguous maintenance extensions (minimum 57 on a clean rebuild).
TARGETS: dict[str, int] = {
    "core_tables": 87,
    "core_partitions": 57,
    "migration_only_fks": 43,
    "metadata_fks": 259,
    "installed_fks": 302,
}

#: Core minimum partitions are the fixed months for costing parents, at least 6 contiguous months for
#: serial history, and one DEFAULT partition per parent.  Sources: 0011_costing.py (24 months x 2
#: parents = 48), 0013_numbered_inventory.py (6 months at migration time = 6),
#: 0036_default_partitions.py (3 DEFAULT partitions). Maintenance extensions (0043) are accepted as
#: contiguous supersets; the three non-core partitioned parents (platform/replenishment) are covered
#: by C-16 and the installed oracle, not by this core baseline.
COSTING_PARTITION_PARENTS: dict[str, str] = {
    "costing.cost_ledger_entry": "date",
    "costing.cost_layer_consumption": "timestamptz",
}
COSTING_PARTITION_MONTHS: tuple[tuple[int, int], ...] = tuple(
    (year, month) for year in (2026, 2027) for month in range(1, 13)
)
SERIAL_HISTORY_PARENT = "traceability.serial_number_history"
SERIAL_HISTORY_PARTITION_COUNT = 6
CORE_PARTITION_PARENTS: tuple[str, ...] = (*COSTING_PARTITION_PARENTS, SERIAL_HISTORY_PARENT)
#: 0036 adds one DEFAULT partition per core parent so out-of-window rows are accepted.
DEFAULT_PARTITIONS: dict[str, str] = {
    parent: f"{parent.split('.', 1)[1]}_default" for parent in CORE_PARTITION_PARENTS
}

DISCLAIMER = (
    "OBSERVATIONAL BASELINE ONLY. This snapshot records installed catalog state and "
    "rows matching the probe SQL at one point in time. A zero count means no rows "
    "matched that probe in this snapshot; it does not prove a flow, invariant, or "
    "reconciliation check is correct. Probe SQL reflects the as-built gaps described "
    "in GAP-REMEDIATION-PLAN.md Rev 2 (including review 06 additions); it is not the "
    "full corrected C-01..C-21 suite and it does not replace a seeded fixture run."
)

LIMITATIONS: tuple[str, ...] = (
    "Observational only: counts enumerate rows matching probe SQL; they do not prove "
    "correctness, absence of other defect shapes, or that a zero-count flow works.",
    "Snapshot is taken in one REPEATABLE READ READ ONLY transaction; it does not "
    "block concurrent writers and later commits are not observed.",
    "Row counts are exact COUNT(*) per relation; a partitioned parent count includes "
    "its partitions (parents and children are both listed), and counts can be "
    "expensive on large tables. Per-table timeouts/errors are recorded as "
    "row_count_status='error' with row_count=null and do not abort the run.",
    "Catalog detail (constraints, indexes, triggers, policies, grants) is captured for "
    "the six core inventory-model schemas; relations in other schemas are inventoried "
    "with row counts and summarized by schema only, not diffed against the core model.",
    "The expected model (87 core tables, 43 migration-only FKs, 259 metadata FKs, 302 "
    "installed FKs) comes from inventory-data-model/inventory-data-model.json plus "
    "migration constants for 57 core partitions (54 month + 3 default). Metadata FK names are not compared "
    "individually; the installed local-FK total checks their count.",
    "The demo audit.before.json was captured from a disposable, empty, freshly migrated "
    "PostgreSQL database, not from production. It validates tooling/shape only; "
    "production row prevalence is unknown until the tool is run on a copy/target.",
    "No backup, restore, kill-switch verification, owner assignment, or production "
    "mutation is performed by this tool; those remain Phase 0 work items.",
    "Grants are aggregated from pg_class ACLs (owner default ACLs included); role "
    "membership, column privileges, and RLS policy semantics are not evaluated. "
    "Grants/policies may be unavailable when the connecting role lacks catalog access; "
    "that is recorded as available=false rather than crashing.",
    "Alembic comparison uses the repository versions directory (or --repo-head), not a "
    "database-verified migration chain; installed rows are read from the first "
    "alembic_version table found.",
)


# --------------------------------------------------------------------------- helpers


def _json_default(value: Any) -> Any:
    """Deterministic JSON fallback for DB-native values (Decimal, date, UUID, set...)."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, set | frozenset):
        return sorted(str(item) for item in value)
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def stable_json(payload: Any, *, pretty: bool = False) -> str:
    """Serialize with sorted keys and a trailing newline so equal inputs give equal bytes."""
    text = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        indent=2 if pretty else None,
        separators=(",", ": ") if pretty else (",", ":"),
        default=_json_default,
    )
    return text + "\n"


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


def quote_ident(name: str) -> str:
    """Quote a PostgreSQL identifier (used only for catalog-sourced relation names)."""
    return '"' + name.replace('"', '""') + '"'


def quote_relation(schema: str, name: str) -> str:
    return f"{quote_ident(schema)}.{quote_ident(name)}"


class BaselineError(RuntimeError):
    """Fatal usage/connection/query error; main() maps it to exit code 2."""


# ------------------------------------------------------------------- expected model


@dataclass(frozen=True)
class ExpectedModel:
    source: str
    loaded: bool
    error: str | None
    core_tables: tuple[str, ...]
    migration_only_fks: tuple[dict[str, Any], ...]
    artifact_counts: dict[str, int]
    targets: dict[str, int]
    consistent_with_targets: bool

    def to_report(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "loaded": self.loaded,
            "error": self.error,
            "targets": dict(self.targets),
            "artifact_counts": dict(self.artifact_counts),
            "consistent_with_targets": self.consistent_with_targets,
            "expected_core_tables": len(self.core_tables) if self.loaded else None,
            "expected_migration_only_fks": len(self.migration_only_fks) if self.loaded else None,
            "note": (
                "Expected core tables and migration-only FKs are read from the model "
                "artifact; 57 core partitions (54 month + 3 default) and metadata-FK counts are constants from "
                "migration DDL / artifact meta. Non-core schemas are not part of the "
                "expected 87-table model."
            ),
        }


def load_expected_model(path: Path) -> ExpectedModel:
    """Load the expected 87-table model and 43 migration-only FK definitions."""
    source = str(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        coverage = raw["physical_table_coverage"]
        core_tables = tuple(sorted(str(item["table"]) for item in coverage))
        appendix = raw["foreign_key_appendix"]
        fk_rows = appendix["migration_only_fks"]
        fk_meta = appendix["meta"]
        artifact_counts = {
            "core_tables": len(core_tables),
            "migration_only_fks": len(fk_rows),
            "metadata_fks": int(fk_meta["metadata_fk_total_all_targets"]),
            "installed_fks": int(fk_meta["installed_fk_total_expected"]),
        }
        migration_fks = tuple(
            sorted((dict(row) for row in fk_rows), key=lambda row: (row["child_table"], row["name"]))
        )
    except Exception as exc:  # noqa: BLE001 - a missing/broken model must be reported, not fatal
        return ExpectedModel(
            source=source,
            loaded=False,
            error=_short_error(exc),
            core_tables=(),
            migration_only_fks=(),
            artifact_counts={},
            targets=dict(TARGETS),
            consistent_with_targets=False,
        )
    consistent = all(
        artifact_counts.get(key) == TARGETS[key]
        for key in ("core_tables", "migration_only_fks", "metadata_fks", "installed_fks")
    )
    return ExpectedModel(
        source=source,
        loaded=True,
        error=None,
        core_tables=core_tables,
        migration_only_fks=migration_fks,
        artifact_counts=artifact_counts,
        targets=dict(TARGETS),
        consistent_with_targets=consistent,
    )


def _month_index(year: int, month: int) -> int:
    return year * 12 + (month - 1)


def _month_from_index(index: int) -> tuple[int, int]:
    return index // 12, index % 12 + 1


def _next_months(start: tuple[int, int], count: int) -> list[tuple[int, int]]:
    start_index = _month_index(*start)
    return [_month_from_index(start_index + offset) for offset in range(count)]


def _month_from_partition_name(name: str) -> tuple[int, int] | None:
    match = re.search(r"_(\d{4})(\d{2})$", name)
    if match is None:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return year, month


def expected_partition_bound(parent: str, year: int, month: int) -> str:
    """Expected pg_get_expr(relpartbound) for a monthly partition of a core parent."""
    start = date(year, month, 1)
    end_year, end_month = _month_from_index(_month_index(year, month) + 1)
    end = date(end_year, end_month, 1)
    if COSTING_PARTITION_PARENTS.get(parent) == "date":
        return f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
    return (
        f"FOR VALUES FROM ('{start.isoformat()} 00:00:00+00') "
        f"TO ('{end.isoformat()} 00:00:00+00')"
    )


def expected_costing_partitions() -> list[dict[str, str]]:
    """The fixed 48 costing partitions (2 parents x 24 months, 2026-01..2027-12)."""
    out: list[dict[str, str]] = []
    for parent in COSTING_PARTITION_PARENTS:
        table = parent.split(".", 1)[1]
        for year, month in COSTING_PARTITION_MONTHS:
            name = f"{table}_{year:04d}{month:02d}"
            out.append({"name": name, "parent": parent, "bound": expected_partition_bound(parent, year, month)})
    return sorted(out, key=lambda row: row["name"])


def diff_core_partitions(installed: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare installed partitions to the 57 minimum core partitions and bounds.

    Expected minimum: 48 fixed costing month partitions + at least 6 contiguous serial-history month
    partitions (anchored at the earliest installed serial partition) + one DEFAULT partition per
    parent (0036) = 57. Maintenance extensions (contiguous months before/after the fixed costing
    window, or more contiguous serial months) are accepted and reported; gaps/overlaps, bad bounds,
    missing baseline coverage, missing/renamed DEFAULT partitions and unexpected partitions in core
    schemas still fail. A DEFAULT partition has ``pg_get_expr(relpartbound, oid) == 'DEFAULT'``.
    """
    expected = expected_costing_partitions()
    expected_parents = set(CORE_PARTITION_PARENTS)
    expected_default_names = set(DEFAULT_PARTITIONS.values())
    core = [row for row in installed if row.get("parent") in expected_parents]
    default_rows = [row for row in core if row["name"] in expected_default_names]
    month_core = [row for row in core if row["name"] not in expected_default_names]
    unrecognized_core = sorted(
        row["name"] for row in month_core if _month_from_partition_name(row["name"]) is None
    )
    unexpected_core_schema = sorted(
        row["name"]
        for row in installed
        if str(row.get("parent") or "").split(".", 1)[0] in CORE_SCHEMAS
        and row.get("parent") not in expected_parents
    )

    classified: dict[str, list[tuple[tuple[int, int], Mapping[str, Any]]]] = {
        parent: [] for parent in expected_parents
    }
    bounds_mismatch: list[dict[str, str]] = []
    for row in month_core:
        month = _month_from_partition_name(row["name"])
        if month is None:
            continue
        classified.setdefault(str(row["parent"]), []).append((month, row))
        expected_bound = expected_partition_bound(str(row["parent"]), *month)
        if row.get("bound") != expected_bound:
            bounds_mismatch.append(
                {"name": str(row["name"]), "installed": str(row.get("bound")), "expected": expected_bound}
            )

    missing_costing: list[str] = []
    extensions: list[str] = []
    gaps: list[dict[str, str]] = []
    for parent in COSTING_PARTITION_PARENTS:
        table = parent.split(".", 1)[1]
        expected_parent_names = {
            f"{table}_{year:04d}{month:02d}" for year, month in COSTING_PARTITION_MONTHS
        }
        rows = sorted(classified.get(parent, []), key=lambda item: item[0])
        installed_names = {str(row["name"]) for _month, row in rows}
        missing_costing.extend(sorted(expected_parent_names - installed_names))
        extensions.extend(
            str(row["name"]) for _month, row in rows if str(row["name"]) not in expected_parent_names
        )
        for index in range(1, len(rows)):
            if _next_ym(rows[index - 1][0]) != rows[index][0]:
                gaps.append(
                    {
                        "parent": parent,
                        "previous": str(rows[index - 1][1]["name"]),
                        "current": str(rows[index][1]["name"]),
                    }
                )

    serials = sorted(classified.get(SERIAL_HISTORY_PARENT, []), key=lambda item: item[0])
    serial_names = [str(row["name"]) for _month, row in serials]
    parsed = [month for month, _row in serials]
    serial_missing: list[str] = []
    serial_extra: list[str] = []
    serial_extensions: list[str] = []
    window_start: str | None = None
    window_end: str | None = None
    contiguous = False
    if serials:
        anchor = parsed[0]
        expected_months = _next_months(anchor, SERIAL_HISTORY_PARTITION_COUNT)
        expected_serial = [
            f"serial_number_history_{year:04d}{month:02d}" for year, month in expected_months
        ]
        serial_missing = sorted(set(expected_serial) - set(serial_names))
        extras = sorted(set(serial_names) - set(expected_serial))
        contiguous = all(_next_ym(parsed[index - 1]) == parsed[index] for index in range(1, len(parsed)))
        if contiguous:
            serial_extensions = extras
        else:
            serial_extra = extras
        window_start = f"{anchor[0]:04d}-{anchor[1]:02d}"
        window_end = f"{expected_months[-1][0]:04d}-{expected_months[-1][1]:02d}"
    serial_missing_count = max(len(serial_missing), SERIAL_HISTORY_PARTITION_COUNT - len(serial_names), 0)
    extensions.extend(serial_extensions)

    default_by_name = {row["name"]: row for row in default_rows}
    default_missing = sorted(name for name in expected_default_names if name not in default_by_name)
    default_extra = sorted(row["name"] for row in default_rows if row["name"] not in expected_default_names)
    default_bounds_mismatch = [
        {"name": row["name"], "installed": str(row.get("bound")), "expected": "DEFAULT"}
        for row in default_rows
        if row.get("bound") != "DEFAULT"
    ]

    per_parent: dict[str, dict[str, int]] = {}
    for parent in CORE_PARTITION_PARENTS:
        expected_count = (
            len(COSTING_PARTITION_MONTHS) if parent in COSTING_PARTITION_PARENTS else SERIAL_HISTORY_PARTITION_COUNT
        ) + 1  # DEFAULT partition
        per_parent[parent] = {
            "expected": expected_count,
            "installed": sum(1 for row in core if row["parent"] == parent),
        }

    missing = sorted([*missing_costing, *serial_missing, *default_missing])
    extra = sorted([*unrecognized_core, *unexpected_core_schema, *serial_extra, *default_extra])
    missing_count = len(missing_costing) + serial_missing_count + len(default_missing)
    serial_ok = (
        serial_missing_count == 0
        and not serial_extra
        and contiguous
        and len(serial_names) >= SERIAL_HISTORY_PARTITION_COUNT
    )
    default_ok = not default_missing and not default_extra and not default_bounds_mismatch
    counts_ok = all(entry["installed"] >= entry["expected"] for entry in per_parent.values())
    status = (
        "match"
        if not missing
        and not extra
        and not bounds_mismatch
        and not gaps
        and serial_ok
        and default_ok
        and counts_ok
        else "mismatch"
    )
    serial_block = {
        "parent": SERIAL_HISTORY_PARENT,
        "expected": SERIAL_HISTORY_PARTITION_COUNT,
        "minimum_months": SERIAL_HISTORY_PARTITION_COUNT,
        "installed": len(serial_names),
        "window_start": window_start,
        "window_end": window_end,
        "contiguous_six_months": contiguous and len(serial_names) >= SERIAL_HISTORY_PARTITION_COUNT,
        "installed_names": serial_names,
        "missing": serial_missing,
        "extra": serial_extra,
        "extensions": serial_extensions,
        "missing_count": serial_missing_count,
        "note": (
            "Serial history partitions cover at least 6 contiguous months from migration time; the "
            "required window is anchored at the earliest installed serial partition and contiguous "
            "maintenance extensions are accepted."
        ),
    }
    return {
        "status": status,
        "expected_total": len(expected) + SERIAL_HISTORY_PARTITION_COUNT + len(DEFAULT_PARTITIONS),
        "installed_total": len(core),
        "missing": missing,
        "missing_count": missing_count,
        "extra": extra,
        "extra_count": len(extra),
        "extensions": sorted(extensions),
        "extension_count": len(extensions),
        "gaps": gaps,
        "gaps_count": len(gaps),
        "per_parent": per_parent,
        "bounds_mismatch": bounds_mismatch,
        "default_partitions": {
            "expected": sorted(expected_default_names),
            "installed": sorted(default_by_name),
            "missing": default_missing,
            "extra": default_extra,
            "bounds_mismatch": default_bounds_mismatch,
            "note": "0036 DEFAULT partitions accept out-of-window rows until month maintenance runs.",
        },
        "serial_history": serial_block,
        "note": (
            "Core minimum partitions = children of costing.cost_ledger_entry, "
            "costing.cost_layer_consumption and traceability.serial_number_history: 48 fixed costing "
            "months + at least 6 serial-history months + 3 DEFAULT partitions = 57 minimum. Contiguous "
            "maintenance extensions are accepted; partitions of platform/replenishment parents are "
            "outside the core baseline and covered by C-16 and the oracle."
        ),
    }


def _next_ym(ym: tuple[int, int]) -> tuple[int, int]:
    year, month = ym
    return (year + 1, 1) if month == 12 else (year, month + 1)


# ------------------------------------------------------------- expected-vs-installed


def diff_core_tables(
    tables: Sequence[Mapping[str, Any]],
    expected_core_tables: Sequence[str],
    core_schemas: Sequence[str] = CORE_SCHEMAS,
) -> dict[str, Any]:
    """Diff installed non-partition relations in the six core schemas against the 87-table model."""
    core_schema_set = set(core_schemas)
    expected = set(expected_core_tables)
    core_relations = [row for row in tables if row["schema"] in core_schema_set]
    installed_core = {row["full_name"] for row in core_relations if not row["is_partition"]}
    core_partitions = [row for row in core_relations if row["is_partition"]]
    outside = [row for row in tables if row["schema"] not in core_schema_set]
    outside_tables = [row for row in outside if not row["is_partition"]]
    outside_partitions = [row for row in outside if row["is_partition"]]
    outside_by_schema = Counter(row["schema"] for row in outside_tables)
    if not expected:
        return {
            "status": "unavailable",
            "reason": "expected model artifact is not loaded",
            "expected": 0,
            "installed_core_tables": len(installed_core),
            "installed_core_partitions": len(core_partitions),
            "missing": [],
            "extra": [],
            "unknown": [],
            "outside_core_model": {
                "table_count": len(outside_tables),
                "partition_count": len(outside_partitions),
                "by_schema": dict(sorted(outside_by_schema.items())),
            },
        }
    missing = sorted(expected - installed_core)
    extra = sorted(installed_core - expected)
    return {
        "status": "match" if not missing and not extra and len(installed_core) == len(expected) else "mismatch",
        "expected": len(expected),
        "installed_core_tables": len(installed_core),
        "installed_core_partitions": len(core_partitions),
        "missing": missing,
        "extra": extra,
        "unknown": [],
        "unknown_note": (
            "Reserved for core-schema relations that cannot be classified as expected table, "
            "partition, or extra; empty here (extras are listed under 'extra')."
        ),
        "outside_core_model": {
            "table_count": len(outside_tables),
            "partition_count": len(outside_partitions),
            "by_schema": dict(sorted(outside_by_schema.items())),
            "note": (
                "Installed tables outside the six core inventory-model schemas are inventoried "
                "and counted, but are not part of the expected 87-table model and are not a diff failure."
            ),
        },
    }


def diff_migration_only_fks(
    expected: ExpectedModel,
    constraints: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Check every expected migration-only FK by name and definition."""
    if not expected.loaded:
        return {
            "status": "unavailable",
            "reason": "expected model artifact is not loaded",
            "expected": 0,
            "installed_matched": 0,
            "missing": [],
            "definition_mismatches": [],
            "other_installed_fks": 0,
        }
    installed = {
        (row["relation"], row["name"]): row
        for row in constraints
        if row["type"] == "f" and not row["inherited"]
    }
    missing: list[dict[str, str]] = []
    mismatches: list[dict[str, Any]] = []
    for fk in expected.migration_only_fks:
        key = (fk["child_table"], fk["name"])
        got = installed.get(key)
        if got is None:
            missing.append({"name": fk["name"], "child_table": fk["child_table"]})
            continue
        checks = (
            ("child_columns", got["columns"], list(fk["child_columns"])),
            ("target_table", got["referenced_table"], fk["target_table"]),
            ("target_columns", got["referenced_columns"], list(fk["target_columns"])),
            ("on_delete", got["on_delete"], fk["on_delete"]),
        )
        differences = [
            {"field": field, "expected": expected_value, "installed": actual}
            for field, actual, expected_value in checks
            if actual != expected_value
        ]
        if differences:
            mismatches.append({"name": fk["name"], "child_table": fk["child_table"], "differences": differences})
    expected_keys = {(fk["child_table"], fk["name"]) for fk in expected.migration_only_fks}
    other_installed = sorted(set(installed) - expected_keys)
    return {
        "status": "match" if not missing and not mismatches else "mismatch",
        "expected": len(expected.migration_only_fks),
        "installed_matched": len(expected.migration_only_fks) - len(missing),
        "installed_local_fks_total": len(installed),
        "missing": missing,
        "definition_mismatches": mismatches,
        "other_installed_fks": len(other_installed),
        "note": (
            "other_installed_fks are installed local FKs not listed as migration-only "
            "(expected 259 metadata FKs); fk_totals checks the 302 total."
        ),
    }


def diff_fk_totals(
    expected: ExpectedModel,
    constraints: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare installed local core FKs (conparentid=0) to the expected 302 total."""
    local_fks = [row for row in constraints if row["type"] == "f" and not row["inherited"]]
    installed = len(local_fks)
    expected_total = TARGETS["installed_fks"]
    if expected.loaded and expected.artifact_counts.get("installed_fks") is not None:
        expected_total = int(expected.artifact_counts["installed_fks"])
    status = "unavailable" if not expected.loaded else ("match" if installed == expected_total else "mismatch")
    return {
        "status": status,
        "expected": expected_total,
        "installed": installed,
        "delta": installed - expected_total,
        "expected_breakdown": {
            "metadata_fks": TARGETS["metadata_fks"],
            "migration_only_fks": TARGETS["migration_only_fks"],
        },
        "scope": (
            "Local FK constraints (pg_constraint.contype='f', conparentid=0) on relations "
            "in the six core schemas; inherited partition copies are excluded."
        ),
    }


def compare_alembic(installed_info: Mapping[str, Any], repo_head: str | None) -> dict[str, Any]:
    """Compare database alembic_version rows with the repository head revision."""
    installed = list(installed_info.get("installed") or [])
    base = {
        "version_table": installed_info.get("version_table"),
        "installed": installed,
        "repo_head": repo_head,
        "status": "unknown_repo_head",
        "reason": installed_info.get("reason"),
    }
    if installed_info.get("version_table") is None:
        base["status"] = "unavailable"
        return base
    if repo_head is None:
        base["reason"] = base.get("reason") or "repository head revision could not be determined"
        return base
    if installed == [repo_head]:
        base["status"] = "match"
        base["reason"] = None
    else:
        base["status"] = "mismatch"
        base["reason"] = f"installed alembic_version={installed!r} does not equal repo head={repo_head!r}"
    return base


# ------------------------------------------------------------------- catalog capture


_TABLES_SQL = """
SELECT n.nspname AS schema,
       c.relname AS name,
       c.relkind::text AS relkind,
       c.relispartition AS is_partition,
       CASE WHEN p.oid IS NOT NULL THEN pn.nspname || '.' || p.relname END AS parent,
       c.relrowsecurity AS rls_enabled,
       c.relforcerowsecurity AS rls_forced
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_inherits i ON i.inhrelid = c.oid
LEFT JOIN pg_class p ON p.oid = i.inhparent
LEFT JOIN pg_namespace pn ON pn.oid = p.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp_%'
  AND n.nspname NOT LIKE 'pg_toast_temp_%'
ORDER BY n.nspname, c.relname
"""

_COLUMNS_SQL = """
SELECT n.nspname AS schema, c.relname AS table, a.attname AS column
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE a.attnum > 0
  AND NOT a.attisdropped
  AND c.relkind IN ('r', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp_%'
  AND n.nspname NOT LIKE 'pg_toast_temp_%'
ORDER BY n.nspname, c.relname, a.attnum
"""

_CONSTRAINTS_SQL = """
SELECT n.nspname AS schema,
       cl.relname AS table,
       con.conname AS name,
       con.contype::text AS type,
       con.conparentid <> 0 AS inherited,
       con.convalidated AS validated,
       pg_get_constraintdef(con.oid) AS definition,
       COALESCE(
           ARRAY(
               SELECT a.attname
               FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
               JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
               ORDER BY k.ord
           ),
           '{}'::text[]
       ) AS columns,
       CASE WHEN con.contype = 'f' THEN rn.nspname || '.' || rcl.relname END AS referenced_table,
       CASE WHEN con.contype = 'f' THEN COALESCE(
           ARRAY(
               SELECT a.attname
               FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
               JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
               ORDER BY k.ord
           ),
           '{}'::text[]
       ) END AS referenced_columns,
       CASE WHEN con.contype = 'f' THEN con.confdeltype::text END AS on_delete_code
FROM pg_constraint con
JOIN pg_class cl ON cl.oid = con.conrelid
JOIN pg_namespace n ON n.oid = cl.relnamespace
LEFT JOIN pg_class rcl ON rcl.oid = con.confrelid
LEFT JOIN pg_namespace rn ON rn.oid = rcl.relnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp_%'
  AND n.nspname NOT LIKE 'pg_toast_temp_%'
  AND cl.relkind IN ('r', 'p')
ORDER BY n.nspname, cl.relname, con.conname
"""

_INDEXES_SQL = """
SELECT n.nspname AS schema,
       cl.relname AS table,
       ic.relname AS name,
       pg_get_indexdef(i.indexrelid) AS definition,
       i.indisunique AS is_unique,
       i.indisprimary AS is_primary,
       i.indisvalid AS is_valid,
       am.amname AS method,
       pg_get_expr(i.indpred, i.indrelid) AS predicate
FROM pg_index i
JOIN pg_class cl ON cl.oid = i.indrelid
JOIN pg_namespace n ON n.oid = cl.relnamespace
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_am am ON am.oid = ic.relam
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp_%'
  AND n.nspname NOT LIKE 'pg_toast_temp_%'
  AND cl.relkind IN ('r', 'p')
ORDER BY n.nspname, cl.relname, ic.relname
"""

_TRIGGERS_SQL = """
SELECT n.nspname AS schema,
       cl.relname AS table,
       t.tgname AS name,
       pg_get_triggerdef(t.oid) AS definition,
       t.tgenabled::text AS enabled_code,
       t.tgparentid <> 0 AS inherited
FROM pg_trigger t
JOIN pg_class cl ON cl.oid = t.tgrelid
JOIN pg_namespace n ON n.oid = cl.relnamespace
WHERE NOT t.tgisinternal
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp_%'
  AND n.nspname NOT LIKE 'pg_toast_temp_%'
  AND cl.relkind IN ('r', 'p')
ORDER BY n.nspname, cl.relname, t.tgname
"""

_PARTITIONS_SQL = """
SELECT cn.nspname AS schema,
       c.relname AS name,
       pn.nspname || '.' || p.relname AS parent,
       pg_get_expr(c.relpartbound, c.oid) AS bound
FROM pg_inherits i
JOIN pg_class c ON c.oid = i.inhrelid
JOIN pg_namespace cn ON cn.oid = c.relnamespace
JOIN pg_class p ON p.oid = i.inhparent
JOIN pg_namespace pn ON pn.oid = p.relnamespace
WHERE c.relkind = 'r'
  AND p.relkind = 'p'
  AND cn.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND cn.nspname NOT LIKE 'pg_temp_%'
  AND cn.nspname NOT LIKE 'pg_toast_temp_%'
ORDER BY cn.nspname, c.relname
"""

_POLICIES_SQL = """
SELECT schemaname AS schema,
       tablename AS table,
       policyname AS name,
       permissive,
       roles::text[] AS roles,
       cmd AS command,
       qual AS using,
       with_check AS with_check
FROM pg_policies
ORDER BY schemaname, tablename, policyname
"""

_GRANTS_SQL = """
SELECT n.nspname AS schema,
       cl.relname AS table,
       COALESCE(r.rolname, 'PUBLIC') AS grantee,
       a.privilege_type AS privilege,
       a.is_grantable AS is_grantable
FROM pg_class cl
JOIN pg_namespace n ON n.oid = cl.relnamespace
CROSS JOIN LATERAL aclexplode(COALESCE(cl.relacl, acldefault('r', cl.relowner))) a
LEFT JOIN pg_roles r ON r.oid = a.grantee
WHERE cl.relkind IN ('r', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp_%'
  AND n.nspname NOT LIKE 'pg_toast_temp_%'
ORDER BY n.nspname, cl.relname, grantee, a.privilege_type
"""

_DATABASE_SQL = """
SELECT current_database() AS database,
       (SELECT d.oid FROM pg_database d WHERE d.datname = current_database()) AS database_oid,
       current_user AS current_user_name,
       session_user AS session_user_name,
       current_setting('server_version') AS server_version,
       current_setting('server_version_num')::int AS server_version_num,
       version() AS version,
       current_setting('server_encoding') AS encoding,
       (SELECT d.datcollate FROM pg_database d WHERE d.datname = current_database()) AS lc_collate,
       (SELECT d.datctype FROM pg_database d WHERE d.datname = current_database()) AS lc_ctype,
       current_setting('TimeZone') AS timezone,
       inet_server_addr()::text AS server_address,
       inet_server_port() AS server_port,
       pg_is_in_recovery() AS in_recovery,
       current_setting('application_name') AS application_name
"""

CONSTRAINT_TYPE_NAMES: dict[str, str] = {
    "c": "check",
    "f": "foreign_key",
    "p": "primary_key",
    "u": "unique",
    "x": "exclusion",
    "t": "constraint_trigger",
    "n": "not_null",
}
ON_DELETE_ACTIONS: dict[str, str] = {
    "a": "NO ACTION",
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
}
TRIGGER_ENABLED: dict[str, str] = {
    "O": "origin",
    "D": "disabled",
    "R": "replica",
    "A": "always",
}


def normalise_tables(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for row in rows:
        is_partition = bool(row["is_partition"])
        if is_partition:
            kind = "partition"
        elif row["relkind"] == "p":
            kind = "partitioned"
        else:
            kind = "table"
        tables.append(
            {
                "schema": row["schema"],
                "name": row["name"],
                "full_name": f"{row['schema']}.{row['name']}",
                "kind": kind,
                "is_partition": is_partition,
                "parent": row["parent"],
                "rls_enabled": bool(row["rls_enabled"]),
                "rls_forced": bool(row["rls_forced"]),
                "row_count": None,
                "row_count_status": "pending",
                "row_count_error": None,
                "column_count": None,
            }
        )
    return tables


def build_columns_index(
    tables: Sequence[Mapping[str, Any]], column_rows: Sequence[Mapping[str, Any]]
) -> dict[str, set[str]]:
    index: dict[str, set[str]] = {row["full_name"]: set() for row in tables}
    for row in column_rows:
        full = f"{row['schema']}.{row['table']}"
        if full in index:
            index[full].add(row["column"])
    return index


def normalise_constraints(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        type_code = row["type"]
        out.append(
            {
                "schema": row["schema"],
                "table": row["table"],
                "relation": f"{row['schema']}.{row['table']}",
                "name": row["name"],
                "type": type_code,
                "type_name": CONSTRAINT_TYPE_NAMES.get(type_code, type_code),
                "columns": list(row["columns"] or []),
                "definition": row["definition"],
                "referenced_table": row["referenced_table"],
                "referenced_columns": list(row["referenced_columns"] or []),
                "on_delete": ON_DELETE_ACTIONS.get(row["on_delete_code"]) if row["on_delete_code"] else None,
                "validated": bool(row["validated"]),
                "inherited": bool(row["inherited"]),
            }
        )
    return out


def normalise_indexes(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "schema": row["schema"],
            "table": row["table"],
            "relation": f"{row['schema']}.{row['table']}",
            "name": row["name"],
            "definition": row["definition"],
            "is_unique": bool(row["is_unique"]),
            "is_primary": bool(row["is_primary"]),
            "is_valid": bool(row["is_valid"]),
            "method": row["method"],
            "predicate": row["predicate"],
        }
        for row in rows
    ]


def normalise_triggers(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "schema": row["schema"],
            "table": row["table"],
            "relation": f"{row['schema']}.{row['table']}",
            "name": row["name"],
            "definition": row["definition"],
            "enabled_code": row["enabled_code"],
            "enabled": TRIGGER_ENABLED.get(row["enabled_code"], row["enabled_code"]),
            "inherited": bool(row["inherited"]),
        }
        for row in rows
    ]


def normalise_partitions(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    core_parents = set(CORE_PARTITION_PARENTS)
    out: list[dict[str, Any]] = []
    for row in rows:
        is_core = row["parent"] in core_parents
        out.append(
            {
                "schema": row["schema"],
                "name": row["name"],
                "full_name": f"{row['schema']}.{row['name']}",
                "parent": row["parent"],
                "bound": row["bound"],
                "is_core": is_core,
                "scope": "core" if is_core else "outside_model",
            }
        )
    return out


def normalise_policies(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "schema": row["schema"],
            "table": row["table"],
            "relation": f"{row['schema']}.{row['table']}",
            "name": row["name"],
            "permissive": row["permissive"],
            "roles": sorted(row["roles"] or []),
            "command": row["command"],
            "using": row["using"],
            "with_check": row["with_check"],
        }
        for row in rows
    ]


def normalise_grants(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse grant rows to one item per (table, grantee) with sorted privileges."""
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        table = f"{row['schema']}.{row['table']}"
        key = (table, row["grantee"])
        item = grouped.setdefault(
            key,
            {"table": table, "grantee": row["grantee"], "privileges": set(), "grantable": set()},
        )
        item["privileges"].add(row["privilege"])
        if row["is_grantable"]:
            item["grantable"].add(row["privilege"])
    return [
        {
            "table": table,
            "grantee": grantee,
            "privileges": sorted(item["privileges"]),
            "grantable": sorted(item["grantable"]),
        }
        for (table, grantee), item in sorted(grouped.items())
    ]


def aggregate_grants_for_report(rows: Sequence[Mapping[str, Any]], core_schemas: Sequence[str]) -> dict[str, Any]:
    """Aggregate core-schema grants and compute whole-database grant counts by schema."""
    aggregated = normalise_grants(rows)
    core_set = set(core_schemas)
    core_items = [item for item in aggregated if item["table"].split(".", 1)[0] in core_set]
    by_schema: Counter[str] = Counter(row["schema"] for row in rows)
    grantees = sorted({item["grantee"] for item in core_items})
    public_items = [item for item in core_items if item["grantee"] == "PUBLIC"]
    return {
        "available": True,
        "reason": None,
        "scope": "core_schemas",
        "summary": {
            "core_table_grantee_pairs": len(core_items),
            "core_tables_with_grants": len({item["table"] for item in core_items}),
            "core_grantees": grantees,
            "core_public_grantee_pairs": len(public_items),
            "all_grant_rows_by_schema": dict(sorted(by_schema.items())),
        },
        "items": core_items,
        "note": (
            "Includes owner default ACLs from acldefault(); one item per (table, grantee), "
            "privileges sorted. Role membership and RLS semantics are not evaluated."
        ),
    }


def summarise_constraints(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    local = [row for row in items if not row["inherited"]]
    by_type = Counter(row["type"] for row in local)
    return {
        "total": len(items),
        "inherited": len(items) - len(local),
        "local": len(local),
        "local_by_type": dict(sorted(by_type.items())),
        "local_foreign_keys": int(by_type.get("f", 0)),
    }


def summarise_indexes(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    methods = Counter(row["method"] for row in items)
    return {
        "total": len(items),
        "unique": sum(1 for row in items if row["is_unique"]),
        "primary": sum(1 for row in items if row["is_primary"]),
        "invalid": sum(1 for row in items if not row["is_valid"]),
        "by_method": dict(sorted(methods.items())),
    }


def summarise_triggers(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "total": len(items),
        "enabled": sum(1 for row in items if row["enabled_code"] == "O"),
        "disabled": sum(1 for row in items if row["enabled_code"] == "D"),
        "inherited": sum(1 for row in items if row["inherited"]),
    }


def summarise_schemas(tables: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, Counter[str]] = {}
    for row in tables:
        counts = grouped.setdefault(row["schema"], Counter())
        counts[row["kind"]] += 1
    return [
        {
            "schema": schema,
            "relations": sum(counts.values()),
            "tables": counts.get("table", 0),
            "partitioned_parents": counts.get("partitioned", 0),
            "partitions": counts.get("partition", 0),
        }
        for schema, counts in sorted(grouped.items())
    ]


# -------------------------------------------------------------------------- probes


@dataclass(frozen=True)
class ProbeSpec:
    """Declarative definition of one read-only probe (count + sample ids)."""

    id: str
    category: str
    title: str
    plan_refs: tuple[str, ...]
    description: str
    from_sql: str
    where_sql: str
    id_expr: str
    requires: tuple[tuple[str, tuple[str, ...]], ...]
    interpretation: str


def _req(table: str, *columns: str) -> tuple[str, tuple[str, ...]]:
    return (table, tuple(columns))


_IMPORT_ROW = "inventory_ledger.import_batch_row"
_IMPORT_BATCH = "inventory_ledger.import_batch"
_TXN = "inventory_ledger.inventory_transaction"

_TO_ACTIVITY = """
(
  b.fulfilment_status IS DISTINCT FROM 'PENDING'
  OR b.receipt_status IS DISTINCT FROM 'PENDING'
  OR EXISTS (
    SELECT 1 FROM inventory_ledger.transfer_order_line l
    WHERE l.tenant_id = b.tenant_id AND l.transfer_order_id = b.id
      AND (l.qty_fulfilled <> 0 OR l.qty_received <> 0)
  )
)
""".strip()

_TO_LINE_REQS = (
    _req(
        "inventory_ledger.transfer_order_line",
        "tenant_id",
        "transfer_order_id",
        "qty_fulfilled",
        "qty_received",
    ),
)

PROBES: tuple[ProbeSpec, ...] = (
    # -- (a)/(g) imports ---------------------------------------------------------------
    ProbeSpec(
        id="IMP-01",
        category="imports",
        title="POSTED import rows without a real linked ledger transaction",
        plan_refs=("R-01", "R-08", "C-12", "M-21", "G-06"),
        description=(
            "Rows in import_batch_row with status POSTED whose inventory_transaction_id is NULL "
            "or does not resolve to an existing inventory_transaction row."
        ),
        from_sql=(
            "inventory_ledger.import_batch_row r "
            "LEFT JOIN inventory_ledger.inventory_transaction t "
            "ON t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id"
        ),
        where_sql="r.status = 'POSTED' AND (r.inventory_transaction_id IS NULL OR t.id IS NULL)",
        id_expr="r.id",
        requires=(
            _req(_IMPORT_ROW, "id", "tenant_id", "status", "inventory_transaction_id"),
            _req(_TXN, "id", "tenant_id"),
        ),
        interpretation=(
            "Every POSTED import row must resolve to a real transaction; as-built post_import "
            "marks rows POSTED after creating DRAFT adjustments and leaves the transaction link NULL."
        ),
    ),
    ProbeSpec(
        id="IMP-02",
        category="imports",
        title="POSTED import batches with no row linked to a real transaction",
        plan_refs=("R-01", "C-12", "M-21", "G-06"),
        description=(
            "import_batch rows in status POSTED for which no POSTED import_batch_row resolves to an "
            "existing inventory_transaction."
        ),
        from_sql="inventory_ledger.import_batch b",
        where_sql=(
            "b.status = 'POSTED' AND NOT EXISTS ("
            "SELECT 1 FROM inventory_ledger.import_batch_row r "
            "JOIN inventory_ledger.inventory_transaction t "
            "ON t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id "
            "WHERE r.tenant_id = b.tenant_id AND r.import_batch_id = b.id AND r.status = 'POSTED')"
        ),
        id_expr="b.id",
        requires=(
            _req(_IMPORT_BATCH, "id", "tenant_id", "status"),
            _req(_IMPORT_ROW, "tenant_id", "import_batch_id", "status", "inventory_transaction_id"),
            _req(_TXN, "id", "tenant_id"),
        ),
        interpretation=(
            "A POSTED batch should be backed by real transactions through its rows. The as-built "
            "import path sets batch status without creating or linking transactions."
        ),
    ),
    ProbeSpec(
        id="IMP-03",
        category="imports",
        title="POSTED import batches whose counts or row states do not match POSTED",
        plan_refs=("R-08", "C-12", "G-06"),
        description=(
            "Batches in status POSTED where success_count <> row_count, or where any row is not "
            "in status POSTED."
        ),
        from_sql="inventory_ledger.import_batch b",
        where_sql=(
            "b.status = 'POSTED' AND (b.success_count <> b.row_count OR EXISTS ("
            "SELECT 1 FROM inventory_ledger.import_batch_row r "
            "WHERE r.tenant_id = b.tenant_id AND r.import_batch_id = b.id AND r.status <> 'POSTED'))"
        ),
        id_expr="b.id",
        requires=(
            _req(_IMPORT_BATCH, "id", "tenant_id", "status", "success_count", "row_count"),
            _req(_IMPORT_ROW, "tenant_id", "import_batch_id", "status"),
        ),
        interpretation=(
            "C-12 batch invariant: POSTED implies all rows POSTED and success_count = count; retry "
            "currently skips FAILED rows and overwrites success_count."
        ),
    ),
    ProbeSpec(
        id="IMP-04",
        category="imports",
        title="POSTED import batches containing INVALID or FAILED rows",
        plan_refs=("R-01", "R-08", "C-12"),
        description="Batches in status POSTED that still contain rows in status INVALID or FAILED.",
        from_sql="inventory_ledger.import_batch b",
        where_sql=(
            "b.status = 'POSTED' AND EXISTS ("
            "SELECT 1 FROM inventory_ledger.import_batch_row r "
            "WHERE r.tenant_id = b.tenant_id AND r.import_batch_id = b.id "
            "AND r.status IN ('INVALID', 'FAILED'))"
        ),
        id_expr="b.id",
        requires=(
            _req(_IMPORT_BATCH, "id", "tenant_id", "status"),
            _req(_IMPORT_ROW, "tenant_id", "import_batch_id", "status"),
        ),
        interpretation=(
            "A batch labelled POSTED must not contain failed/invalid rows; retry/partial handling "
            "must preserve counts rather than promote the batch to POSTED."
        ),
    ),
    # -- (b) cost documents ------------------------------------------------------------
    ProbeSpec(
        id="COST-01",
        category="cost_documents",
        title="POSTED cost revaluations without a T-24 transaction or cost-ledger effect",
        plan_refs=("R-02", "C-11", "G-07"),
        description=(
            "cost_revaluation rows in status POSTED that do not resolve through posted_transaction_id "
            "to a T-24 transaction carrying at least one cost_ledger_entry."
        ),
        from_sql="costing.cost_revaluation cr",
        where_sql=(
            "cr.status = 'POSTED' AND NOT EXISTS ("
            "SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "JOIN costing.cost_ledger_entry e "
            "ON e.tenant_id = t.tenant_id AND e.inventory_transaction_id = t.id "
            "WHERE t.tenant_id = cr.tenant_id AND t.id = cr.posted_transaction_id "
            "AND t.transaction_type = 'T-24')"
        ),
        id_expr="cr.id",
        requires=(
            _req("costing.cost_revaluation", "id", "tenant_id", "status", "posted_transaction_id"),
            _req(_TXN, "id", "tenant_id", "transaction_type"),
            _req("costing.cost_ledger_entry", "tenant_id", "inventory_transaction_id"),
        ),
        interpretation=(
            "Target: a posted revaluation has a T-24 transaction and a cost journal effect. As built "
            "the post transition only flips status and emits cost.revaluation.posted."
        ),
    ),
    ProbeSpec(
        id="COST-02",
        category="cost_documents",
        title="POSTED COGS adjustments without a T-25 transaction or cost-ledger effect",
        plan_refs=("R-02", "C-11", "G-07"),
        description=(
            "cogs_adjustment rows in status POSTED that do not resolve through posted_transaction_id "
            "to a T-25 transaction carrying at least one cost_ledger_entry."
        ),
        from_sql="costing.cogs_adjustment ca",
        where_sql=(
            "ca.status = 'POSTED' AND NOT EXISTS ("
            "SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "JOIN costing.cost_ledger_entry e "
            "ON e.tenant_id = t.tenant_id AND e.inventory_transaction_id = t.id "
            "WHERE t.tenant_id = ca.tenant_id AND t.id = ca.posted_transaction_id "
            "AND t.transaction_type = 'T-25')"
        ),
        id_expr="ca.id",
        requires=(
            _req("costing.cogs_adjustment", "id", "tenant_id", "status", "posted_transaction_id"),
            _req(_TXN, "id", "tenant_id", "transaction_type"),
            _req("costing.cost_ledger_entry", "tenant_id", "inventory_transaction_id"),
        ),
        interpretation=(
            "Target: a posted COGS adjustment has a T-25 transaction and a cost journal effect. As "
            "built the post transition only flips status and emits cost.adjustment.posted."
        ),
    ),
    ProbeSpec(
        id="COST-03",
        category="cost_documents",
        title="POSTED landed costs without a T-26/T-27 transaction or allocation",
        plan_refs=("R-02", "C-11", "F-03"),
        description=(
            "landed_cost rows in status POSTED that either do not resolve through posted_transaction_id "
            "to a T-26/T-27 transaction, or have no landed_cost_allocation rows."
        ),
        from_sql="costing.landed_cost lc",
        where_sql=(
            "lc.status = 'POSTED' AND ("
            "NOT EXISTS (SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "WHERE t.tenant_id = lc.tenant_id AND t.id = lc.posted_transaction_id "
            "AND t.transaction_type IN ('T-26', 'T-27')) "
            "OR NOT EXISTS (SELECT 1 FROM costing.landed_cost_allocation a "
            "WHERE a.tenant_id = lc.tenant_id AND a.landed_cost_id = lc.id))"
        ),
        id_expr="lc.id",
        requires=(
            _req("costing.landed_cost", "id", "tenant_id", "status", "posted_transaction_id"),
            _req(_TXN, "id", "tenant_id", "transaction_type"),
            _req("costing.landed_cost_allocation", "tenant_id", "landed_cost_id"),
        ),
        interpretation=(
            "Direct landed-cost post writes allocations + event but no T-26/T-27 or cost journal; "
            "actuals are bridged from procurement. A POSTED row without a T-26/T-27 link is the "
            "POSTED-without-effect state from R-02."
        ),
    ),
    # -- (c) counts --------------------------------------------------------------------
    ProbeSpec(
        id="CNT-01",
        category="counts",
        title="Count snapshots without a captured UoM",
        plan_refs=("M-01", "M-07", "C-13", "I-11"),
        description=(
            "inventory_count_snapshot rows with NULL uom_id. Recorded unavailable when the column "
            "itself is absent at the installed revision (as at 0032)."
        ),
        from_sql="counts.inventory_count_snapshot s",
        where_sql="s.uom_id IS NULL",
        id_expr="s.id",
        requires=(_req("counts.inventory_count_snapshot", "id", "uom_id"),),
        interpretation=(
            "M-01/M-07: snapshot lacks uom_id at baseline head, so no snapshot can carry a captured "
            "UoM; status=unavailable records the schema gap instead of silently reporting zero."
        ),
    ),
    ProbeSpec(
        id="CNT-02",
        category="counts",
        title="Count snapshots without a qty_class",
        plan_refs=("M-17", "I-11", "C-13"),
        description=(
            "inventory_count_snapshot rows with NULL qty_class. Recorded unavailable when the column "
            "itself is absent at the installed revision (as at 0032)."
        ),
        from_sql="counts.inventory_count_snapshot s",
        where_sql="s.qty_class IS NULL",
        id_expr="s.id",
        requires=(_req("counts.inventory_count_snapshot", "id", "qty_class"),),
        interpretation=(
            "M-17/I-11: counts have no qty_class at baseline head; a zero would not prove the "
            "position is ON_HAND-only."
        ),
    ),
    ProbeSpec(
        id="CNT-03",
        category="counts",
        title="Count lines at an IN_TRANSIT-only position (no ON_HAND balance)",
        plan_refs=("M-17", "G-11", "C-13"),
        description=(
            "Non-cancelled non-zero-snapshot count lines whose item/location/status/ownership/lot/serial "
            "position has a non-zero qty_class=IN_TRANSIT balance and no qty_class=ON_HAND balance row at all. "
            "A line at a position that also holds ON_HAND stock is legitimate: the snapshot is taken from "
            "ON_HAND and IN_TRANSIT is never counted or adjusted (M-17/D-15)."
        ),
        from_sql=(
            "counts.inventory_count_line l "
            "JOIN counts.inventory_count c ON c.tenant_id = l.tenant_id AND c.id = l.inventory_count_id "
            "JOIN inventory_ledger.inventory_balance b "
            "ON b.tenant_id = l.tenant_id AND b.item_id = l.item_id AND b.location_id = l.location_id "
            "AND b.inventory_status_id = l.inventory_status_id AND b.ownership = l.ownership "
            "AND b.qty_class = 'IN_TRANSIT' "
            "AND b.lot_id IS NOT DISTINCT FROM l.lot_id "
            "AND b.serial_id IS NOT DISTINCT FROM l.serial_id"
        ),
        where_sql=(
            "c.status <> 'CANCELLED' AND b.qty_on_hand <> 0 AND l.snapshot_qty <> 0 AND NOT EXISTS ("
            "SELECT 1 FROM inventory_ledger.inventory_balance h "
            "WHERE h.tenant_id = l.tenant_id AND h.item_id = l.item_id AND h.location_id = l.location_id "
            "AND h.inventory_status_id = l.inventory_status_id AND h.ownership = l.ownership "
            "AND h.qty_class = 'ON_HAND' "
            "AND h.lot_id IS NOT DISTINCT FROM l.lot_id "
            "AND h.serial_id IS NOT DISTINCT FROM l.serial_id)"
        ),
        id_expr="l.id",
        requires=(
            _req(
                "counts.inventory_count_line",
                "id",
                "tenant_id",
                "inventory_count_id",
                "item_id",
                "location_id",
                "inventory_status_id",
                "ownership",
                "lot_id",
                "serial_id",
                "snapshot_qty",
            ),
            _req("counts.inventory_count", "id", "tenant_id", "status"),
            _req(
                "inventory_ledger.inventory_balance",
                "tenant_id",
                "item_id",
                "location_id",
                "inventory_status_id",
                "ownership",
                "qty_class",
                "lot_id",
                "serial_id",
                "qty_on_hand",
            ),
        ),
        interpretation=(
            "C-13/M-17: with ON_HAND-only count scope a count line can only originate from an ON_HAND "
            "balance. A non-zero snapshot whose position exists only as IN_TRANSIT means an IN_TRANSIT "
            "balance was snapshotted as ON_HAND. Lines at positions that also hold ON_HAND stock are not "
            "flagged (the old probe over-reported those)."
        ),
    ),
    ProbeSpec(
        id="CNT-04",
        category="counts",
        title="POSTED non-zero-variance counts without the required T-20 (owned) / T-23 (consigned) transaction",
        plan_refs=("C-13", "C-11", "D-05", "D-15"),
        description=(
            "counts in status POSTED with non-zero variance where the matching transaction is missing: "
            "OWNED non-zero variance requires posted_transaction_id to be a T-20; CONSIGNED non-zero variance "
            "requires a T-23 linked either as posted_transaction_id (consigned-only) or via "
            "inventory_transaction.source_doc_type='INVENTORY_COUNT' and source_doc_id=count.id (mixed count, "
            "where the T-20 is the primary link). Zero-variance POSTED counts (NULL txn) are valid, and a "
            "consigned-only POSTED count adjusted through T-23 is valid (D-15)."
        ),
        from_sql="counts.inventory_count c",
        where_sql=(
            "c.status = 'POSTED' AND ("
            "(EXISTS (SELECT 1 FROM counts.inventory_count_line l "
            "WHERE l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id "
            "AND COALESCE(l.ownership, 'OWNED') = 'OWNED' "
            "AND l.counted_qty IS NOT NULL AND l.snapshot_qty IS NOT NULL "
            "AND l.counted_qty <> l.snapshot_qty) "
            "AND NOT EXISTS (SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "WHERE t.tenant_id = c.tenant_id AND t.id = c.posted_transaction_id "
            "AND t.transaction_type = 'T-20'))) "
            "OR (EXISTS (SELECT 1 FROM counts.inventory_count_line l "
            "WHERE l.tenant_id = c.tenant_id AND l.inventory_count_id = c.id "
            "AND l.ownership = 'CONSIGNED' "
            "AND l.counted_qty IS NOT NULL AND l.snapshot_qty IS NOT NULL "
            "AND l.counted_qty <> l.snapshot_qty) "
            "AND NOT EXISTS (SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "WHERE t.tenant_id = c.tenant_id AND t.transaction_type = 'T-23' "
            "AND (t.id = c.posted_transaction_id OR (t.source_doc_type = 'INVENTORY_COUNT' "
            "AND t.source_doc_id = c.id))))"
        ),
        id_expr="c.id",
        requires=(
            _req("counts.inventory_count", "id", "tenant_id", "status", "posted_transaction_id"),
            _req(
                "counts.inventory_count_line", "tenant_id", "inventory_count_id",
                "counted_qty", "snapshot_qty", "ownership",
            ),
            _req(_TXN, "id", "tenant_id", "transaction_type", "source_doc_type", "source_doc_id"),
        ),
        interpretation=(
            "C-13/D-05/D-15: zero-variance POSTED counts may legitimately have NULL txn; owned non-zero "
            "variance must have posted_transaction_id -> T-20 and consigned non-zero variance must have a "
            "T-23 (posted link or count source doc). Consigned-only T-23 counts are valid and are no longer "
            "flagged for lacking a T-20."
        ),
    ),
    # -- (d) transfer orders / in-transit ----------------------------------------------
    ProbeSpec(
        id="TO-01",
        category="transfer_order",
        title="Transfer orders with activity but no discoverable T-10/T-11 stage transaction",
        plan_refs=("M-14", "G-14", "C-18"),
        description=(
            "Transfer orders whose fulfilment/receipt status differs from PENDING or whose lines "
            "have qty_fulfilled/qty_received, and for which no transaction with "
            "source_doc_type=TRANSFER_ORDER and source_doc_id=order.id is T-10 or T-11."
        ),
        from_sql="inventory_ledger.transfer_order b",
        where_sql=(
            f"{_TO_ACTIVITY} AND NOT EXISTS ("
            "SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "WHERE t.tenant_id = b.tenant_id AND t.source_doc_type = 'TRANSFER_ORDER' "
            "AND t.source_doc_id = b.id AND t.transaction_type IN ('T-10', 'T-11'))"
        ),
        id_expr="b.id",
        requires=(
            _req("inventory_ledger.transfer_order", "id", "tenant_id", "fulfilment_status", "receipt_status"),
            *_TO_LINE_REQS,
            _req(_TXN, "tenant_id", "source_doc_type", "source_doc_id", "transaction_type"),
        ),
        interpretation=(
            "M-14/C-18: stage links are absent as built; T-10/T-11 are only discoverable via "
            "source_doc_id. Non-zero means activity with no discoverable stage transaction."
        ),
    ),
    ProbeSpec(
        id="TO-03",
        category="transfer_order",
        title="Transfer orders fully received but receipt_status is still PARTIALLY_RECEIVED",
        plan_refs=("M-16", "C-09", "C-18"),
        description=(
            "Transfer orders with receipt_status=PARTIALLY_RECEIVED where no line has "
            "qty_received < qty_fulfilled and no line has qty_in_transit > 0."
        ),
        from_sql="inventory_ledger.transfer_order b",
        where_sql=(
            "b.receipt_status = 'PARTIALLY_RECEIVED' AND NOT EXISTS ("
            "SELECT 1 FROM inventory_ledger.transfer_order_line l "
            "WHERE l.tenant_id = b.tenant_id AND l.transfer_order_id = b.id "
            "AND (l.qty_received < l.qty_fulfilled OR l.qty_in_transit > 0))"
        ),
        id_expr="b.id",
        requires=(
            _req("inventory_ledger.transfer_order", "id", "tenant_id", "receipt_status"),
            _req(
                "inventory_ledger.transfer_order_line",
                "tenant_id",
                "transfer_order_id",
                "qty_received",
                "qty_fulfilled",
                "qty_in_transit",
            ),
        ),
        interpretation=(
            "M-16: receipt completion never writes RECEIVED; a fully received order stuck in "
            "PARTIALLY_RECEIVED is the as-built state."
        ),
    ),
    ProbeSpec(
        id="TO-04",
        category="transfer_order",
        title="In-transit rows with zero remaining quantity but status PARTIALLY_RECEIVED",
        plan_refs=("M-16", "C-09", "C-11"),
        description=(
            "inventory_in_transit rows where qty_in_transit = 0 and status = 'PARTIALLY_RECEIVED'."
        ),
        from_sql="inventory_ledger.inventory_in_transit it",
        where_sql="it.qty_in_transit = 0 AND it.status = 'PARTIALLY_RECEIVED'",
        id_expr="it.id",
        requires=(_req("inventory_ledger.inventory_in_transit", "id", "qty_in_transit", "status"),),
        interpretation=(
            "M-16: inventory_in_transit.status never reaches RECEIVED; zero remaining qty with "
            "PARTIALLY_RECEIVED indicates the receipt completion state was not updated."
        ),
    ),
    # -- (e) unowned projections (population observations) ------------------------------
    ProbeSpec(
        id="PRJ-01",
        category="unowned_projections",
        title="Balances with populated qty_backordered",
        plan_refs=("M-08", "G-20"),
        description="inventory_balance rows where qty_backordered <> 0.",
        from_sql="inventory_ledger.inventory_balance b",
        where_sql="b.qty_backordered <> 0",
        id_expr="b.id",
        requires=(_req("inventory_ledger.inventory_balance", "id", "qty_backordered"),),
        interpretation=(
            "M-08 (fixed in Phase 3): qty_backordered is derived from outstanding commitments by "
            "the commitment writer (D-03); non-zero is a valid COMPLETE-mode backorder state."
        ),
    ),
    ProbeSpec(
        id="PRJ-02",
        category="unowned_projections",
        title="Balances with populated qty_on_order",
        plan_refs=("M-08", "G-20"),
        description="inventory_balance rows where qty_on_order <> 0.",
        from_sql="inventory_ledger.inventory_balance b",
        where_sql="b.qty_on_order <> 0",
        id_expr="b.id",
        requires=(_req("inventory_ledger.inventory_balance", "id", "qty_on_order"),),
        interpretation=(
            "M-08 (fixed in Phase 3): qty_on_order is written by transfer-order approval/receipt "
            "and distribution paths; non-zero is expected on approved transfer orders."
        ),
    ),
    ProbeSpec(
        id="PRJ-03",
        category="unowned_projections",
        title="On-hand balances with zero value_base",
        plan_refs=("M-08", "G-20"),
        description="inventory_balance rows where qty_on_hand <> 0 and value_base = 0.",
        from_sql="inventory_ledger.inventory_balance b",
        where_sql="b.qty_on_hand <> 0 AND b.value_base = 0",
        id_expr="b.id",
        requires=(_req("inventory_ledger.inventory_balance", "id", "qty_on_hand", "value_base"),),
        interpretation=(
            "W1 (0040): balance.value_base is owned by the posting writer (Σ detail.value_base for "
            "physical lines) and gated by C-10. Zero-value on-hand may still be legitimate "
            "(zero-cost items); reported observationally, not as a correctness gate."
        ),
    ),
    ProbeSpec(
        id="PRJ-06",
        category="unowned_projections",
        title="In-transit rows with value_base or expected_receipt_date populated",
        plan_refs=("M-08", "C-09"),
        description=(
            "inventory_in_transit rows where value_base <> 0 OR expected_receipt_date IS NOT NULL."
        ),
        from_sql="inventory_ledger.inventory_in_transit it",
        where_sql="it.value_base <> 0 OR it.expected_receipt_date IS NOT NULL",
        id_expr="it.id",
        requires=(
            _req("inventory_ledger.inventory_in_transit", "id", "value_base", "expected_receipt_date"),
        ),
        interpretation=(
            "M-08: in_transit.value_base and expected_receipt_date are reported as never written. "
            "Non-zero would indicate a writer or manual data; zero is not correctness proof."
        ),
    ),
    ProbeSpec(
        id="PRJ-07",
        category="unowned_projections",
        title="Transfer-order lines with populated qty_closed",
        plan_refs=("M-08", "M-14", "G-14"),
        description="transfer_order_line rows where qty_closed <> 0.",
        from_sql="inventory_ledger.transfer_order_line l",
        where_sql="l.qty_closed <> 0",
        id_expr="l.id",
        requires=(_req("inventory_ledger.transfer_order_line", "id", "qty_closed"),),
        interpretation=(
            "M-08: qty_closed is reported never written. Non-zero would show a writer; zero is "
            "consistent with the as-built gap."
        ),
    ),
    ProbeSpec(
        id="PRJ-08",
        category="unowned_projections",
        title="Transfer orders with non-default in_transit_ownership",
        plan_refs=("M-08", "M-14", "C-09"),
        description="transfer_order rows where in_transit_ownership <> 'SOURCE'.",
        from_sql="inventory_ledger.transfer_order b",
        where_sql="b.in_transit_ownership <> 'SOURCE'",
        id_expr="b.id",
        requires=(_req("inventory_ledger.transfer_order", "id", "in_transit_ownership"),),
        interpretation=(
            "M-08: in_transit_ownership is stored but never applied by fulfilment. Non-default "
            "values show configuration/data beyond the as-built default; zero is not proof of use."
        ),
    ),
    # -- (f) review-06: manufacturing / WIP --------------------------------------------
    ProbeSpec(
        id="MFG-01",
        category="manufacturing_wip",
        title="WIP CLOSE transactions left in DRAFT",
        plan_refs=("M-22", "C-19", "F-12"),
        description="wip_transaction rows with wip_transaction_type='CLOSE' and status='DRAFT'.",
        from_sql="manufacturing.wip_transaction wt",
        where_sql="wt.wip_transaction_type = 'CLOSE' AND wt.status = 'DRAFT'",
        id_expr="wt.id",
        requires=(
            _req("manufacturing.wip_transaction", "id", "wip_transaction_type", "status"),
        ),
        interpretation=(
            "M-22: close_work_order creates a DRAFT CLOSE doc then calls T-19 with qty 1e-12/value; "
            "validation rejects it. DRAFT close rows are failed close attempts; if the surrounding "
            "transaction rolls back there may be no row at all."
        ),
    ),
    ProbeSpec(
        id="MFG-02",
        category="manufacturing_wip",
        title="T-19 transactions that are not value-only (qty <> 0 or value = 0)",
        plan_refs=("M-22", "C-19", "I-04"),
        description=(
            "inventory_transaction rows of type T-19 where total_qty_base <> 0 or total_value_base = 0."
        ),
        from_sql="inventory_ledger.inventory_transaction t",
        where_sql="t.transaction_type = 'T-19' AND (t.total_qty_base <> 0 OR t.total_value_base = 0)",
        id_expr="t.id",
        requires=(
            _req(_TXN, "id", "transaction_type", "total_qty_base", "total_value_base"),
        ),
        interpretation=(
            "M-22/C-19: WIP close T-19 must be value-only (qty 0, residual value) through both "
            "close_work_order and /wip-transactions/{id}/post. As built both paths fail validation."
        ),
    ),
    ProbeSpec(
        id="MFG-03",
        category="manufacturing_wip",
        title="Closed WIP work orders without a T-19 close transaction",
        plan_refs=("M-22", "C-19"),
        description=(
            "work_order rows with wo_type='WIP' and status='CLOSED' with no CLOSE wip_transaction "
            "for the order linked to a T-19 transaction via source_doc_type=WIP_TRANSACTION."
        ),
        from_sql="manufacturing.work_order wo",
        where_sql=(
            "wo.wo_type = 'WIP' AND wo.status = 'CLOSED' AND NOT EXISTS ("
            "SELECT 1 FROM manufacturing.wip_transaction wt "
            "JOIN inventory_ledger.inventory_transaction t "
            "ON t.tenant_id = wt.tenant_id AND t.source_doc_id = wt.id "
            "AND t.source_doc_type = 'WIP_TRANSACTION' AND t.transaction_type = 'T-19' "
            "WHERE wt.tenant_id = wo.tenant_id AND wt.work_order_id = wo.id "
            "AND wt.wip_transaction_type = 'CLOSE')"
        ),
        id_expr="wo.id",
        requires=(
            _req("manufacturing.work_order", "id", "tenant_id", "wo_type", "status"),
            _req("manufacturing.wip_transaction", "id", "tenant_id", "work_order_id", "wip_transaction_type"),
            _req(_TXN, "tenant_id", "source_doc_id", "source_doc_type", "transaction_type"),
        ),
        interpretation=(
            "C-19: a WIP close should produce a T-19 value-only transaction. This flags closed WIP "
            "orders with no linked T-19; a documented zero-residual exception may apply."
        ),
    ),
    ProbeSpec(
        id="MFG-04",
        category="manufacturing_wip",
        title="Closed work orders that still carry residual WIP value",
        plan_refs=("M-22", "C-19"),
        description=(
            "work_order rows in status CLOSED whose work_order_wip_balance.wip_value <> 0."
        ),
        from_sql=(
            "manufacturing.work_order wo JOIN manufacturing.work_order_wip_balance wb "
            "ON wb.tenant_id = wo.tenant_id AND wb.work_order_id = wo.id"
        ),
        where_sql="wo.status = 'CLOSED' AND wb.wip_value <> 0",
        id_expr="wo.id",
        requires=(
            _req("manufacturing.work_order", "id", "tenant_id", "status"),
            _req("manufacturing.work_order_wip_balance", "tenant_id", "work_order_id", "wip_value"),
        ),
        interpretation=(
            "M-22: successful close should clear WIP value through T-19. Residual value on a CLOSED "
            "order is direct evidence the close value true-up did not post."
        ),
    ),
    ProbeSpec(
        id="MFG-05",
        category="manufacturing_wip",
        title="Outstanding WORK_ORDER commitments after close/cancel/full issue",
        plan_refs=("M-22", "C-19", "M-10", "G-10"),
        description=(
            "ACTIVE/PARTIALLY_FULFILLED inventory_commitment rows with source_type=WORK_ORDER, "
            "joined by source_line_ref to a work_order_component, where the work order is "
            "CLOSED/CANCELLED/VOID/BUILT or the component is fully issued (qty_issued >= qty_committed)."
        ),
        from_sql=(
            "inventory_ledger.inventory_commitment c "
            "JOIN manufacturing.work_order_component wc "
            "ON wc.tenant_id = c.tenant_id AND c.source_line_ref = wc.id::text "
            "JOIN manufacturing.work_order_line wl "
            "ON wl.tenant_id = wc.tenant_id AND wl.id = wc.work_order_line_id "
            "JOIN manufacturing.work_order wo "
            "ON wo.tenant_id = wl.tenant_id AND wo.id = wl.work_order_id"
        ),
        where_sql=(
            "c.source_type = 'WORK_ORDER' AND c.status IN ('ACTIVE', 'PARTIALLY_FULFILLED') "
            "AND (wo.status IN ('CLOSED', 'CANCELLED', 'VOID', 'BUILT') "
            "OR wc.qty_issued >= wc.qty_committed)"
        ),
        id_expr="c.id",
        requires=(
            _req(
                "inventory_ledger.inventory_commitment",
                "id",
                "tenant_id",
                "source_type",
                "source_line_ref",
                "status",
            ),
            _req(
                "manufacturing.work_order_component",
                "id",
                "tenant_id",
                "work_order_line_id",
                "qty_issued",
                "qty_committed",
            ),
            _req("manufacturing.work_order_line", "id", "tenant_id", "work_order_id"),
            _req("manufacturing.work_order", "id", "tenant_id", "status"),
        ),
        interpretation=(
            "M-22: releasing a WO commits every component; issue/void/close never consume or release "
            "those commitments. Outstanding commitment after full issue or close/cancel is the leak."
        ),
    ),
    ProbeSpec(
        id="MFG-06",
        category="manufacturing_wip",
        title="Closed/cancelled/void work-order components still showing committed quantity above issued",
        plan_refs=("M-22", "C-19", "M-10"),
        description=(
            "work_order_component rows with qty_committed > qty_issued on work orders in status "
            "CLOSED, CANCELLED or VOID."
        ),
        from_sql=(
            "manufacturing.work_order_component wc "
            "JOIN manufacturing.work_order_line wl "
            "ON wl.tenant_id = wc.tenant_id AND wl.id = wc.work_order_line_id "
            "JOIN manufacturing.work_order wo "
            "ON wo.tenant_id = wl.tenant_id AND wo.id = wl.work_order_id"
        ),
        where_sql=(
            "wc.qty_committed > wc.qty_issued AND wo.status IN ('CLOSED', 'CANCELLED', 'VOID')"
        ),
        id_expr="wc.id",
        requires=(
            _req(
                "manufacturing.work_order_component",
                "id",
                "tenant_id",
                "work_order_line_id",
                "qty_committed",
                "qty_issued",
            ),
            _req("manufacturing.work_order_line", "id", "tenant_id", "work_order_id"),
            _req("manufacturing.work_order", "id", "tenant_id", "status"),
        ),
        interpretation=(
            "C-19 (b): released WO component commitments should not leak after close/void. "
            "qty_committed > qty_issued on a terminal work order is the component-level drift."
        ),
    ),
    ProbeSpec(
        id="MFG-07",
        category="manufacturing_wip",
        title="WIP CLOSE docs marked POSTED without a T-19 transaction",
        plan_refs=("M-22", "C-19", "C-11"),
        description=(
            "wip_transaction rows with wip_transaction_type='CLOSE' and status='POSTED' whose "
            "posted_transaction_id is NULL or does not resolve to a T-19 transaction."
        ),
        from_sql="manufacturing.wip_transaction wt",
        where_sql=(
            "wt.wip_transaction_type = 'CLOSE' AND wt.status = 'POSTED' AND ("
            "wt.posted_transaction_id IS NULL OR NOT EXISTS ("
            "SELECT 1 FROM inventory_ledger.inventory_transaction t "
            "WHERE t.tenant_id = wt.tenant_id AND t.id = wt.posted_transaction_id "
            "AND t.transaction_type = 'T-19'))"
        ),
        id_expr="wt.id",
        requires=(
            _req(
                "manufacturing.wip_transaction",
                "id",
                "tenant_id",
                "wip_transaction_type",
                "status",
                "posted_transaction_id",
            ),
            _req(_TXN, "id", "tenant_id", "transaction_type"),
        ),
        interpretation=(
            "A POSTED WIP close document must resolve to its T-19 ledger transaction; flags a "
            "falsely POSTED close or a dangling link."
        ),
    ),
    # -- (f) review-06: fiscal period and backdating fields ----------------------------
    ProbeSpec(
        id="FISC-01",
        category="fiscal_period",
        title="Ledger transactions with NULL fiscal_period_id",
        plan_refs=("M-23", "C-20", "INV-14"),
        description="inventory_transaction rows where fiscal_period_id IS NULL.",
        from_sql="inventory_ledger.inventory_transaction t",
        where_sql="t.fiscal_period_id IS NULL",
        id_expr="t.id",
        requires=(_req(_TXN, "id", "fiscal_period_id"),),
        interpretation=(
            "M-23: fiscal_period_id is never written/checked on any posting path. Every transaction "
            "with NULL (all as-built rows) shows the period gate is absent; not a per-row repair list."
        ),
    ),
    ProbeSpec(
        id="FISC-02",
        category="fiscal_period",
        title="Ledger transactions with inconsistent backdate/period-shift flags",
        plan_refs=("M-23", "C-20", "INV-14"),
        description=(
            "is_backdated=true with backdated_original_date NULL, or is_backdated=false with "
            "backdated_original_date set, or period_shifted=true with fiscal_period_id NULL."
        ),
        from_sql="inventory_ledger.inventory_transaction t",
        where_sql=(
            "(t.is_backdated AND t.backdated_original_date IS NULL) "
            "OR (NOT t.is_backdated AND t.backdated_original_date IS NOT NULL) "
            "OR (t.period_shifted AND t.fiscal_period_id IS NULL)"
        ),
        id_expr="t.id",
        requires=(
            _req(_TXN, "id", "is_backdated", "backdated_original_date", "period_shifted", "fiscal_period_id"),
        ),
        interpretation=(
            "M-23: is_backdated / backdated_original_date / period_shifted are never written. "
            "Inconsistency flags show partial or manual population."
        ),
    ),
    ProbeSpec(
        id="FISC-03",
        category="fiscal_period",
        title="Cost ledger entries with NULL fiscal_period_id",
        plan_refs=("M-23", "C-20", "R-3"),
        description="costing.cost_ledger_entry rows where fiscal_period_id IS NULL.",
        from_sql="costing.cost_ledger_entry e",
        where_sql="e.fiscal_period_id IS NULL",
        id_expr="e.id",
        requires=(_req("costing.cost_ledger_entry", "id", "fiscal_period_id"),),
        interpretation=(
            "M-23 (review 06 R-3): costing tables also carry fiscal_period_id and pass NULL defaults; "
            "the period gate is absent for cost entries too."
        ),
    ),
    ProbeSpec(
        id="FISC-04",
        category="fiscal_period",
        title="Cost variances with NULL fiscal_period_id",
        plan_refs=("M-23", "C-20", "R-3"),
        description="costing.cost_variance rows where fiscal_period_id IS NULL.",
        from_sql="costing.cost_variance v",
        where_sql="v.fiscal_period_id IS NULL",
        id_expr="v.id",
        requires=(_req("costing.cost_variance", "id", "fiscal_period_id"),),
        interpretation=(
            "M-23 (review 06 R-3): cost_variance.fiscal_period_id is never populated; the baseline "
            "inventories it alongside inventory_transaction."
        ),
    ),
    ProbeSpec(
        id="FISC-05",
        category="fiscal_period",
        title="Landed costs with NULL fiscal_period_id",
        plan_refs=("M-23", "C-20", "R-3"),
        description="costing.landed_cost rows where fiscal_period_id IS NULL.",
        from_sql="costing.landed_cost lc",
        where_sql="lc.fiscal_period_id IS NULL",
        id_expr="lc.id",
        requires=(_req("costing.landed_cost", "id", "fiscal_period_id"),),
        interpretation=(
            "M-23 (review 06 R-3): landed_cost.fiscal_period_id is never populated; closed-period "
            "posting is not blocked."
        ),
    ),
    # -- (f) review-06: standard cost versions / T-24 / supersede ----------------------
    ProbeSpec(
        id="CV-01",
        category="cost_version",
        title="ACTIVE cost versions with on-hand standard cost and no POSTED T-24 revaluation",
        plan_refs=("M-24", "C-21", "F-22", "INV-19"),
        description=(
            "cost_version rows in status ACTIVE that have standard_cost rows for an item with "
            "purchased/on-hand balance (qty_on_hand <> 0), but no POSTED cost_revaluation for the version."
        ),
        from_sql="costing.cost_version cv",
        where_sql=(
            "cv.status = 'ACTIVE' AND EXISTS ("
            "SELECT 1 FROM costing.standard_cost sc "
            "JOIN inventory_ledger.inventory_balance b "
            "ON b.tenant_id = sc.tenant_id AND b.item_id = sc.item_id "
            "WHERE sc.tenant_id = cv.tenant_id AND sc.cost_version_id = cv.id "
            "AND b.qty_on_hand <> 0) AND NOT EXISTS ("
            "SELECT 1 FROM costing.cost_revaluation cr "
            "WHERE cr.tenant_id = cv.tenant_id AND cr.cost_version_id = cv.id "
            "AND cr.status = 'POSTED')"
        ),
        id_expr="cv.id",
        requires=(
            _req("costing.cost_version", "id", "tenant_id", "status"),
            _req("costing.standard_cost", "tenant_id", "cost_version_id", "item_id"),
            _req("inventory_ledger.inventory_balance", "tenant_id", "item_id", "qty_on_hand"),
            _req("costing.cost_revaluation", "tenant_id", "cost_version_id", "status"),
        ),
        interpretation=(
            "M-24/C-21: activation creates standard_cost rows and an event but no T-24/cost_revaluation. "
            "An ACTIVE version with on-hand stock and no POSTED revaluation is the missing-T-24 state."
        ),
    ),
    ProbeSpec(
        id="CV-02",
        category="cost_version",
        title="More than one ACTIVE cost version for a tenant",
        plan_refs=("M-24", "C-21"),
        description=(
            "cost_version rows in status ACTIVE where the same tenant has more than one ACTIVE version."
        ),
        from_sql="costing.cost_version cv",
        where_sql=(
            "cv.status = 'ACTIVE' AND (SELECT count(*) FROM costing.cost_version cv2 "
            "WHERE cv2.tenant_id = cv.tenant_id AND cv2.status = 'ACTIVE') > 1"
        ),
        id_expr="cv.id",
        requires=(_req("costing.cost_version", "id", "tenant_id", "status"),),
        interpretation=(
            "C-21: exactly one ACTIVE version per scope. As built activation rejects while any ACTIVE "
            "exists; multiple ACTIVE rows would indicate a lost/absent guard."
        ),
    ),
    ProbeSpec(
        id="CV-03",
        category="cost_version",
        title="Cost versions in status SUPERSEDED",
        plan_refs=("M-24", "C-21"),
        description="cost_version rows in status SUPERSEDED (population observation).",
        from_sql="costing.cost_version cv",
        where_sql="cv.status = 'SUPERSEDED'",
        id_expr="cv.id",
        requires=(_req("costing.cost_version", "id", "status"),),
        interpretation=(
            "M-24: ACTIVE->SUPERSEDED is unreachable as built (no writer); zero is expected and "
            "non-zero would show a supersede path. Observational, not a failure count."
        ),
    ),
)

PROBE_IDS: tuple[str, ...] = tuple(spec.id for spec in PROBES)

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


def build_probe_sql(spec: ProbeSpec, sample_limit: int = 10) -> dict[str, str]:
    """Build the count and ordered-sample SELECTs for one probe (never DML)."""
    if sample_limit < 1 or sample_limit > 100:
        raise ValueError("sample_limit must be between 1 and 100")
    count_sql = f"SELECT count(*) FROM {spec.from_sql} WHERE {spec.where_sql}"
    sample_sql = (
        f"SELECT ({spec.id_expr})::text AS id FROM {spec.from_sql} WHERE {spec.where_sql} "
        f"ORDER BY 1 LIMIT {int(sample_limit)}"
    )
    assert_read_only_sql(count_sql)
    assert_read_only_sql(sample_sql)
    return {"count": count_sql, "sample": sample_sql}


def requirements_missing(
    spec: ProbeSpec, columns_by_table: Mapping[str, set[str] | frozenset[str]]
) -> list[str]:
    """Return missing relations/columns (as human strings) for a probe, without querying."""
    missing: list[str] = []
    for table, columns in spec.requires:
        if table not in columns_by_table:
            missing.append(f"relation {table}")
            continue
        present = columns_by_table[table]
        for column in columns:
            if column not in present:
                missing.append(f"column {table}.{column}")
    return missing


async def execute_probe(
    conn: Any,
    spec: ProbeSpec,
    columns_by_table: Mapping[str, set[str] | frozenset[str]],
    sample_limit: int = 10,
) -> dict[str, Any]:
    """Run one probe: preflight requirements, then count + ordered sample in a savepoint."""
    sql = build_probe_sql(spec, sample_limit)
    result: dict[str, Any] = {
        "id": spec.id,
        "category": spec.category,
        "title": spec.title,
        "plan_refs": list(spec.plan_refs),
        "description": spec.description,
        "status": "ok",
        "count": None,
        "sample_ids": [],
        "sql": sql["count"],
        "sample_sql": sql["sample"],
        "interpretation": spec.interpretation,
        "reason": None,
    }
    missing = requirements_missing(spec, columns_by_table)
    if missing:
        result["status"] = "unavailable"
        result["reason"] = "missing " + ", ".join(missing)
        return result
    try:
        async with conn.transaction():
            count = await conn.fetchval(sql["count"])
            rows = await conn.fetch(sql["sample"])
        result["count"] = int(count)
        result["sample_ids"] = [str(row["id"]) for row in rows]
    except Exception as exc:  # noqa: BLE001 - a probe must degrade, not abort the baseline
        result["status"] = "error"
        result["count"] = None
        result["sample_ids"] = []
        result["reason"] = _short_error(exc)
    return result


def probe_summary(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ok = [row for row in items if row["status"] == "ok"]
    unavailable = [row for row in items if row["status"] == "unavailable"]
    errors = [row for row in items if row["status"] == "error"]
    flagged = [row for row in ok if int(row.get("count") or 0) > 0]
    return {
        "total": len(items),
        "ok": len(ok),
        "unavailable": len(unavailable),
        "error": len(errors),
        "with_rows": len(flagged),
        "rows_flagged_total": sum(int(row["count"]) for row in flagged),
        "flagged_ids": [row["id"] for row in flagged],
        "unavailable_ids": [row["id"] for row in unavailable],
        "error_ids": [row["id"] for row in errors],
        "note": (
            "ok = query ran; count is rows matching that probe SQL in this snapshot. "
            "unavailable = required table/column absent; error = probe query failed. "
            "with_rows lists probes with count > 0 (review queue candidates)."
        ),
    }


# ------------------------------------------------------------------------ report build


def build_installed_section(
    tables: Sequence[Mapping[str, Any]],
    partitions: Sequence[Mapping[str, Any]],
    constraints: Sequence[Mapping[str, Any]],
    indexes: Sequence[Mapping[str, Any]],
    triggers: Sequence[Mapping[str, Any]],
    policies: Sequence[Mapping[str, Any]],
    grants_section: Mapping[str, Any],
    all_policies: Sequence[Mapping[str, Any]],
    all_grants_raw: Sequence[Mapping[str, Any]],
    all_constraints: Sequence[Mapping[str, Any]],
    all_indexes: Sequence[Mapping[str, Any]],
    all_triggers: Sequence[Mapping[str, Any]],
    row_counts_enabled: bool,
) -> dict[str, Any]:
    """Assemble the installed-catalog section (core detail + all-schema counts)."""
    core_set = set(CORE_SCHEMAS)

    def _counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
        return dict(sorted(Counter(row["schema"] for row in rows).items()))

    schema_rows = summarise_schemas(tables)
    relation_counts = {
        row["schema"]: row for row in schema_rows
    }
    # Policy counts by schema over the whole database; core policy items only.
    policy_counts = dict(sorted(Counter(row["schema"] for row in all_policies).items()))
    grant_counts = dict(sorted(Counter(row["schema"] for row in all_grants_raw).items()))
    rls_by_schema: dict[str, dict[str, int]] = {}
    for row in tables:
        entry = rls_by_schema.setdefault(
            row["schema"], {"relations": 0, "rls_enabled": 0, "rls_forced": 0}
        )
        entry["relations"] += 1
        if row["rls_enabled"]:
            entry["rls_enabled"] += 1
        if row["rls_forced"]:
            entry["rls_forced"] += 1
    rls_by_schema = dict(sorted(rls_by_schema.items()))

    core_relations = [row for row in tables if row["schema"] in core_set]
    core_parent_tables = [row for row in core_relations if not row["is_partition"]]
    core_partitions = [row for row in core_relations if row["is_partition"]]
    all_relations = len(tables)
    row_ok = sum(1 for row in tables if row["row_count_status"] == "ok")
    row_skipped = sum(1 for row in tables if row["row_count_status"] == "skipped")
    row_errors = sum(1 for row in tables if row["row_count_status"] == "error")
    core_policies = [row for row in policies if row["schema"] in core_set]
    core_parents_without_rls = sorted(
        row["full_name"] for row in core_parent_tables if not row["rls_enabled"]
    )
    core_grants_available = bool(grants_section.get("available"))

    return {
        "scope_note": (
            "Every installed user relation (relkind r/p) is inventoried with a row count. "
            "Catalog detail items (constraints/indexes/triggers/policies/grants) are limited to "
            "the six core inventory-model schemas; all-schema counts are in catalog_by_schema."
        ),
        "summary": {
            "user_relations": all_relations,
            "tables": sum(1 for row in tables if row["kind"] == "table"),
            "partitioned_parents": sum(1 for row in tables if row["kind"] == "partitioned"),
            "partitions": sum(1 for row in tables if row["kind"] == "partition"),
            "schemas": len(schema_rows),
            "core_relations": len(core_relations),
            "core_tables": len(core_parent_tables),
            "core_partitions": len(core_partitions),
            "row_counts_enabled": row_counts_enabled,
            "row_counts_ok": row_ok,
            "row_counts_skipped": row_skipped,
            "row_count_errors": row_errors,
            "rls_enabled_relations": sum(1 for row in tables if row["rls_enabled"]),
            "rls_forced_relations": sum(1 for row in tables if row["rls_forced"]),
        },
        "schemas": schema_rows,
        "tables": list(tables),
        "partitions": list(partitions),
        "constraints": {
            "scope": "core_schemas",
            "summary": summarise_constraints(constraints),
            "items": list(constraints),
        },
        "indexes": {
            "scope": "core_schemas",
            "summary": summarise_indexes(indexes),
            "items": list(indexes),
        },
        "triggers": {
            "scope": "core_schemas",
            "summary": summarise_triggers(triggers),
            "items": list(triggers),
        },
        "rls": {
            "scope": "core_schemas",
            "summary": {
                "core_relations": len(core_relations),
                "core_parents_with_rls": len(core_parent_tables) - len(core_parents_without_rls),
                "core_parents_without_rls": len(core_parents_without_rls),
                "core_relations_with_rls": sum(1 for row in core_relations if row["rls_enabled"]),
                "core_relations_with_force_rls": sum(1 for row in core_relations if row["rls_forced"]),
                "core_policies": len(core_policies),
                "all_relations_with_rls": sum(1 for row in tables if row["rls_enabled"]),
                "all_relations_with_force_rls": sum(1 for row in tables if row["rls_forced"]),
                "all_policies": len(all_policies),
            },
            "tables_without_rls_in_core": core_parents_without_rls,
            "policies": core_policies,
            "by_schema": rls_by_schema,
            "note": (
                "RLS flags come from pg_class (relrowsecurity/relforcerowsecurity); policies come "
                "from pg_policies. Partition children rely on the parent's RLS; missing RLS is "
                "checked on non-partition core tables only."
            ),
        },
        "grants": {
            "available": core_grants_available,
            "reason": None if core_grants_available else grants_section.get("reason"),
            "scope": "core_schemas",
            "summary": grants_section.get("summary", {}),
            "items": list(grants_section.get("items", [])),
            "note": grants_section.get("note"),
        },
        "catalog_by_schema": {
            "note": (
                "Whole-database catalog counts by schema. Detail items above are core-schema only; "
                "these counts include platform/procurement/manufacturing/wms/quality/etc."
            ),
            "tables": {
                schema: {
                    "relations": relation_counts[schema]["relations"],
                    "tables": relation_counts[schema]["tables"],
                    "partitioned_parents": relation_counts[schema]["partitioned_parents"],
                    "partitions": relation_counts[schema]["partitions"],
                }
                for schema in sorted(relation_counts)
            },
            "constraints": _counts(all_constraints),
            "indexes": _counts(all_indexes),
            "triggers": _counts(all_triggers),
            "policies": policy_counts,
            "grant_rows": grant_counts,
            "rls": rls_by_schema,
        },
    }


def build_summary(
    expected: ExpectedModel,
    alembic_section: Mapping[str, Any],
    table_diff: Mapping[str, Any],
    partition_diff: Mapping[str, Any],
    migration_fk_diff: Mapping[str, Any],
    fk_totals: Mapping[str, Any],
    probes: Mapping[str, Any],
) -> dict[str, Any]:
    """Small top-level summary so a reader does not have to walk the full payload."""
    expected_core_tables = table_diff.get("expected")
    if not expected_core_tables:
        expected_core_tables = len(expected.core_tables) if expected.loaded else TARGETS["core_tables"]
    expected_migration_fks = migration_fk_diff.get("expected")
    if not expected_migration_fks:
        expected_migration_fks = TARGETS["migration_only_fks"]
    return {
        "observational_only": True,
        "expected_model_loaded": expected.loaded,
        "expected": {
            "core_tables": expected_core_tables,
            "core_partitions": partition_diff.get("expected_total"),
            "migration_only_fks": expected_migration_fks,
            "installed_fks": fk_totals.get("expected"),
        },
        "core_tables": {
            "status": table_diff.get("status"),
            "installed": table_diff.get("installed_core_tables"),
            "missing": len(table_diff.get("missing") or []),
            "extra": len(table_diff.get("extra") or []),
        },
        "core_partitions": {
            "status": partition_diff.get("status"),
            "installed": partition_diff.get("installed_total"),
            "missing": partition_diff.get("missing_count", len(partition_diff.get("missing") or [])),
            "extra": partition_diff.get("extra_count", len(partition_diff.get("extra") or [])),
        },
        "migration_only_fks": {
            "status": migration_fk_diff.get("status"),
            "matched": migration_fk_diff.get("installed_matched"),
            "missing": len(migration_fk_diff.get("missing") or []),
            "definition_mismatches": len(migration_fk_diff.get("definition_mismatches") or []),
        },
        "installed_fks": {
            "status": fk_totals.get("status"),
            "installed": fk_totals.get("installed"),
            "expected": fk_totals.get("expected"),
            "delta": fk_totals.get("delta"),
        },
        "alembic_version": {
            "status": alembic_section.get("status"),
            "installed": alembic_section.get("installed"),
            "repo_head": alembic_section.get("repo_head"),
        },
        "probes": dict(probes),
        "verdict": "baseline_captured_observational_only",
    }


def strict_failures(report: Mapping[str, Any]) -> list[str]:
    """Return human-readable reasons ``--strict`` should exit non-zero (empty = strict pass)."""
    reasons: list[str] = []
    expected = report.get("model_expected", {})
    if not expected.get("loaded"):
        reasons.append(f"expected model artifact not loaded: {expected.get('error')}")
    diffs = report.get("expected_vs_installed", {})
    for key, label in (
        ("core_tables", "core tables"),
        ("core_partitions", "core partitions"),
        ("migration_only_fks", "migration-only FKs"),
        ("fk_totals", "installed FK total"),
    ):
        status = (diffs.get(key) or {}).get("status")
        if status != "match":
            reasons.append(f"{label} diff status={status!r}")
    alembic = report.get("alembic_version", {})
    if alembic.get("status") != "match":
        reasons.append(f"alembic version status={alembic.get('status')!r}")
    for probe in report.get("probes", {}).get("items", []):
        if probe.get("status") != "ok":
            reasons.append(f"probe {probe.get('id')} status={probe.get('status')!r}: {probe.get('reason')}")
        elif int(probe.get("count") or 0) > 0:
            reasons.append(f"probe {probe.get('id')} flagged {probe.get('count')} row(s)")
    return reasons


# --------------------------------------------------------------------- database I/O

_READ_ONLY_STATE_SQL = """
SELECT current_setting('transaction_read_only') AS transaction_read_only,
       current_setting('default_transaction_read_only') AS default_transaction_read_only,
       current_setting('transaction_isolation') AS transaction_isolation,
       current_setting('statement_timeout') AS statement_timeout,
       current_setting('application_name') AS application_name
"""


async def fetch_tables(conn: Any) -> list[dict[str, Any]]:
    return normalise_tables(await conn.fetch(_TABLES_SQL))


async def fetch_columns(conn: Any) -> list[Mapping[str, Any]]:
    return list(await conn.fetch(_COLUMNS_SQL))


async def fetch_constraints(conn: Any) -> list[dict[str, Any]]:
    return normalise_constraints(await conn.fetch(_CONSTRAINTS_SQL))


async def fetch_indexes(conn: Any) -> list[dict[str, Any]]:
    return normalise_indexes(await conn.fetch(_INDEXES_SQL))


async def fetch_triggers(conn: Any) -> list[dict[str, Any]]:
    return normalise_triggers(await conn.fetch(_TRIGGERS_SQL))


async def fetch_partitions(conn: Any) -> list[dict[str, Any]]:
    return normalise_partitions(await conn.fetch(_PARTITIONS_SQL))


async def fetch_policies(conn: Any) -> list[dict[str, Any]]:
    return normalise_policies(await conn.fetch(_POLICIES_SQL))


async def fetch_grants(conn: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return the raw grant rows (aggregated later for the report)."""
    return list(await conn.fetch(_GRANTS_SQL))


async def fetch_database(conn: Any, dsn_redacted: str, ro_state: Mapping[str, Any]) -> dict[str, Any]:
    row = await conn.fetchrow(_DATABASE_SQL)
    out: dict[str, Any] = dict(row) if row is not None else {}
    out.update(
        {
            "dsn_redacted": dsn_redacted,
            "transaction_read_only": ro_state["transaction_read_only"],
            "default_transaction_read_only": ro_state["default_transaction_read_only"],
            "transaction_isolation": ro_state["transaction_isolation"],
            "statement_timeout": ro_state["statement_timeout"],
        }
    )
    return out


async def fetch_alembic_version(conn: Any, tables: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    candidates = sorted(
        row["full_name"]
        for row in tables
        if row["name"] == "alembic_version" and not row["is_partition"]
    )
    if not candidates:
        return {
            "version_table": None,
            "installed": [],
            "reason": "no alembic_version table found in installed user relations",
        }
    table = candidates[0]
    schema, name = table.split(".", 1)
    try:
        rows = await conn.fetch(
            f"SELECT version_num FROM {quote_relation(schema, name)} ORDER BY version_num"
        )
    except Exception as exc:  # noqa: BLE001 - degrade to unavailable, do not abort
        return {"version_table": table, "installed": [], "reason": f"query failed: {_short_error(exc)}"}
    return {
        "version_table": table,
        "installed": [str(row["version_num"]) for row in rows],
        "reason": None,
    }


async def attach_row_counts(
    conn: Any, tables: Sequence[dict[str, Any]], *, enabled: bool
) -> None:
    """Attach exact COUNT(*) per relation; failures/timeouts are recorded per table."""
    for row in tables:
        if not enabled:
            row["row_count"] = None
            row["row_count_status"] = "skipped"
            row["row_count_error"] = None
            continue
        relation = quote_relation(row["schema"], row["name"])
        try:
            async with conn.transaction():
                count = await conn.fetchval(f"SELECT count(*) FROM {relation}")
            row["row_count"] = int(count)
            row["row_count_status"] = "ok"
            row["row_count_error"] = None
        except Exception as exc:  # noqa: BLE001 - one unreadable table must not lose the baseline
            row["row_count"] = None
            row["row_count_status"] = "error"
            row["row_count_error"] = _short_error(exc)


async def run_baseline(args: argparse.Namespace) -> dict[str, Any]:
    """Connect read-only, capture catalog + probes, and return the report dict."""
    raw_dsn = (
        args.dsn
        or os.environ.get("DATABASE_URL")
        or os.environ.get("ALEMBIC_DATABASE_URL")
        or ""
    )
    dsn = normalise_dsn(raw_dsn)
    if not dsn:
        raise BaselineError("no database DSN: pass --dsn or set DATABASE_URL")

    model_path = Path(args.model)
    expected = load_expected_model(model_path)
    repo_head = args.repo_head
    if repo_head is None and args.versions_dir:
        repo_head = discover_repo_alembic_head(Path(args.versions_dir))

    generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    server_settings = {
        "default_transaction_read_only": "on",
        "statement_timeout": str(int(args.statement_timeout_ms)),
        "timezone": "UTC",
        "application_name": "inventory_baseline",
    }
    try:
        conn = await asyncpg.connect(dsn, server_settings=server_settings, timeout=args.connect_timeout)
    except Exception as exc:  # noqa: BLE001 - connection failure maps to exit 2 with safe message
        raise BaselineError(f"connection failed: {_short_error(exc)}") from exc

    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            ro_row = await conn.fetchrow(_READ_ONLY_STATE_SQL)
            ro_state = dict(ro_row) if ro_row is not None else {}
            if ro_state.get("transaction_read_only") != "on":
                raise BaselineError(
                    "refusing to run: transaction_read_only is "
                    f"{ro_state.get('transaction_read_only')!r}, expected 'on'"
                )
            database = await fetch_database(conn, redact_dsn(raw_dsn), ro_state)
            tables = await fetch_tables(conn)
            column_rows = await fetch_columns(conn)
            columns_by_table = build_columns_index(tables, column_rows)
            for row in tables:
                row["column_count"] = len(columns_by_table.get(row["full_name"], set()))

            all_constraints = await fetch_constraints(conn)
            all_indexes = await fetch_indexes(conn)
            all_triggers = await fetch_triggers(conn)
            all_partitions = await fetch_partitions(conn)
            all_policies = await fetch_policies(conn)
            all_grants = await fetch_grants(conn)
            alembic_raw = await fetch_alembic_version(conn, tables)

            await attach_row_counts(conn, tables, enabled=bool(args.row_counts))
            probes = [
                await execute_probe(conn, spec, columns_by_table, args.sample_limit)
                for spec in PROBES
            ]
    except BaselineError:
        raise
    except Exception as exc:  # noqa: BLE001 - catalog/query failure maps to exit 2
        raise BaselineError(f"catalog query failed: {_short_error(exc)}") from exc
    finally:
        await conn.close()

    core_set = set(CORE_SCHEMAS)
    core_constraints = [row for row in all_constraints if row["schema"] in core_set]
    core_indexes = [row for row in all_indexes if row["schema"] in core_set]
    core_triggers = [row for row in all_triggers if row["schema"] in core_set]
    core_policies = [row for row in all_policies if row["schema"] in core_set]
    grants_section = aggregate_grants_for_report(all_grants, CORE_SCHEMAS)

    table_diff = diff_core_tables(tables, expected.core_tables)
    partition_diff = diff_core_partitions(all_partitions)
    migration_fk_diff = diff_migration_only_fks(expected, core_constraints)
    fk_totals = diff_fk_totals(expected, core_constraints)
    alembic_section = compare_alembic(alembic_raw, repo_head)
    installed = build_installed_section(
        tables=tables,
        partitions=all_partitions,
        constraints=core_constraints,
        indexes=core_indexes,
        triggers=core_triggers,
        policies=core_policies,
        grants_section=grants_section,
        all_policies=all_policies,
        all_grants_raw=all_grants,
        all_constraints=all_constraints,
        all_indexes=all_indexes,
        all_triggers=all_triggers,
        row_counts_enabled=bool(args.row_counts),
    )
    summary = probe_summary(probes)
    read_only_section = {
        "enforced": True,
        "mechanisms": [
            "asyncpg startup server setting default_transaction_read_only=on",
            "explicit REPEATABLE READ READ ONLY transaction around every query",
            "only SELECT / catalog reads issued by the tool; no DML or DDL",
            f"statement_timeout={int(args.statement_timeout_ms)}ms via startup server setting",
            "runtime assertion: transaction_read_only must be 'on' or the run aborts",
        ],
        "observed_transaction_read_only": ro_state.get("transaction_read_only"),
        "observed_default_transaction_read_only": ro_state.get("default_transaction_read_only"),
        "observed_transaction_isolation": ro_state.get("transaction_isolation"),
        "observed_statement_timeout": ro_state.get("statement_timeout"),
        "writes_issued": False,
    }
    report: dict[str, Any] = {
        "report_schema": REPORT_SCHEMA,
        "tool": {
            "name": "tools/inventory_baseline.py",
            "version": TOOL_VERSION,
            "read_only": True,
        },
        "label": args.label or "unlabelled",
        "generated_at": generated_at,
        "observational_only": True,
        "disclaimer": DISCLAIMER,
        "read_only": read_only_section,
        "database": database,
        "alembic_version": alembic_section,
        "model_expected": expected.to_report(),
        "installed": installed,
        "expected_vs_installed": {
            "core_tables": table_diff,
            "core_partitions": partition_diff,
            "migration_only_fks": migration_fk_diff,
            "fk_totals": fk_totals,
        },
        "probes": {
            "summary": summary,
            "items": probes,
        },
        "limitations": list(LIMITATIONS),
    }
    report["summary"] = build_summary(
        expected=expected,
        alembic_section=alembic_section,
        table_diff=table_diff,
        partition_diff=partition_diff,
        migration_fk_diff=migration_fk_diff,
        fk_totals=fk_totals,
        probes=summary,
    )
    return report


def discover_repo_alembic_head(versions_dir: Path) -> str | None:
    """Determine the single Alembic head from revision files without importing Alembic."""
    if not versions_dir.is_dir():
        return None
    revisions: set[str] = set()
    parents: set[str] = set()
    for path in sorted(versions_dir.glob("*.py")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        rev = re.search(r"^revision\s*(?::[^=]+)?=\s*[\"']([^\"']+)[\"']", text, re.MULTILINE)
        if rev is None:
            continue
        revisions.add(rev.group(1))
        down = re.search(
            r"^down_revision\s*(?::[^=]+)?=\s*(.+)$", text, re.MULTILINE
        )
        if down is not None:
            parents.update(re.findall(r"[\"']([^\"']+)[\"']", down.group(1)))
    heads = sorted(revisions - parents)
    return heads[0] if len(heads) == 1 else None


# ----------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inventory_baseline.py",
        description=(
            "Read-only Phase 0 installed-schema baseline and broken-state probes for SCM Suite "
            "inventory. Writes observational JSON; never writes to the database."
        ),
        epilog=(
            "Exit codes: 0 baseline captured; 1 --strict condition failed; 2 usage, connection, "
            "catalog-query, or output-write failure. A zero probe count is observational and does "
            "not prove correctness. See inventory-data-model/phase0/BASELINE.md."
        ),
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN (default: $DATABASE_URL, then $ALEMBIC_DATABASE_URL); asyncpg or +asyncpg URL accepted.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Path for the deterministic-shaped JSON report (e.g. inventory-data-model/phase0/audit.before.json).",
    )
    parser.add_argument(
        "--row-counts",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Capture exact COUNT(*) per installed relation (default: enabled; use --no-row-counts to skip).",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Indent output JSON (default: compact single-line JSON; key order and shape are identical).",
    )
    parser.add_argument(
        "--label",
        default="unlabelled",
        help="Free-text label stored in the report (e.g. demo-clean-migrated, prod-before).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Exit 1 unless the model diff and Alembic match, every probe is executable (status ok), "
            "and every probe count is zero. Intended as a post-repair gate, not for the as-built baseline."
        ),
    )
    parser.add_argument(
        "--model",
        default=str(DEFAULT_MODEL),
        help="Expected model artifact (default: inventory-data-model/inventory-data-model.json).",
    )
    parser.add_argument(
        "--versions-dir",
        default=str(DEFAULT_VERSIONS_DIR),
        help="Alembic versions directory used to determine the repo head (default: app/migrations/versions).",
    )
    parser.add_argument(
        "--repo-head",
        default=None,
        help="Override the expected Alembic head revision instead of discovering it from --versions-dir.",
    )
    parser.add_argument(
        "--sample-limit",
        type=int,
        default=10,
        help="Maximum sample ids returned per probe (1..100; default: 10).",
    )
    parser.add_argument(
        "--statement-timeout-ms",
        type=int,
        default=30000,
        help="PostgreSQL statement_timeout for the session (default: 30000 ms).",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=15.0,
        help="Connection timeout in seconds (default: 15).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Do not print the one-line summary to stdout (errors still go to stderr).",
    )
    return parser


def _print_run_summary(report: Mapping[str, Any], output_path: Path) -> None:
    summary = report["summary"]
    probes = summary["probes"]
    expected = summary["expected"]
    print(
        "inventory baseline: "
        f"label={report['label']} database={report['database'].get('database')} "
        f"alembic={summary['alembic_version'].get('status')} "
        f"core_tables={summary['core_tables'].get('installed')}/{expected.get('core_tables')} "
        f"core_partitions={summary['core_partitions'].get('installed')}/{expected.get('core_partitions')} "
        f"migration_fks={summary['migration_only_fks'].get('matched')}/{expected.get('migration_only_fks')} "
        f"installed_fks={summary['installed_fks'].get('installed')}/{summary['installed_fks'].get('expected')} "
        f"probes={probes['total']} total, {probes['ok']} ok, {probes['unavailable']} unavailable, "
        f"{probes['error']} error, {probes['with_rows']} with rows "
        f"(rows_flagged_total={probes['rows_flagged_total']})"
    )
    if probes["flagged_ids"]:
        print(f"probes with rows: {', '.join(probes['flagged_ids'])}")
    if probes["unavailable_ids"]:
        print(f"probes unavailable: {', '.join(probes['unavailable_ids'])}")
    print(f"wrote {output_path}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.sample_limit <= 100:
        parser.error("--sample-limit must be between 1 and 100")
    if args.statement_timeout_ms < 1000:
        parser.error("--statement-timeout-ms must be at least 1000")
    if args.connect_timeout <= 0:
        parser.error("--connect-timeout must be positive")

    try:
        report = asyncio.run(run_baseline(args))
    except BaselineError as exc:
        print(f"inventory_baseline: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("inventory_baseline: interrupted", file=sys.stderr)
        return 2

    output_path = Path(args.output)
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_path.with_name(output_path.name + ".tmp")
        tmp_path.write_text(stable_json(report, pretty=bool(args.pretty)), encoding="utf-8")
        os.replace(tmp_path, output_path)
    except OSError as exc:
        print(f"inventory_baseline: error: cannot write {output_path}: {_short_error(exc)}", file=sys.stderr)
        return 2

    if not args.quiet:
        _print_run_summary(report, output_path)

    if args.strict:
        failures = strict_failures(report)
        if failures:
            print("inventory_baseline: strict check failed:", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
