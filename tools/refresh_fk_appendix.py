#!/usr/bin/env python3
"""Refresh the full FK appendix (``verification/fk_edges.json``) for the current head.

The appendix was frozen at the Phase 2 snapshot and only partially refreshed by P4-1; it did not
include the C-14 metadata FKs (0035) or the 0037/0038 metadata FKs. This tool rebuilds it
deterministically from:

* the installed FK oracle ``inventory-data-model/phase2/expected-head-catalog.json`` (head 0044:
  865 FKs; 300 on the 86 core tables), and
* the SQLAlchemy metadata for the 86 core tables (constraint names, columns and targets), and
* the model entity coverage map from ``inventory-data-model/build_model.py``.

It emits:

* ``migration_only_fks`` — the frozen 43 migration-only constraints (verified against the oracle);
* ``cross_entity_edges`` — every installed core FK whose child/parent map to different logical
  entities (both metadata and migration constraints);
* ``name_drifted_metadata_fks`` — installed FKs whose installed DDL name differs from the SQLAlchemy
  metadata name. R-31 aligned the 4 I-05 rows to the installed 0044 DDL names, so this is empty
  (0 rows); the check is retained to catch regressions and keeps the 43 migration-only rows
  distinct from the 257 metadata declarations;
* updated ``meta`` counts (``metadata_fk_total_all_targets`` 257, migration-only 43, installed 300,
  core tables 86, entities 52).

Usage::

    python3 tools/refresh_fk_appendix.py --check    # verify committed fk_edges.json is current
    python3 tools/refresh_fk_appendix.py            # write fk_edges.json
    python3 tools/refresh_fk_appendix.py --json     # print summary

Exit codes: 0 ok, 1 stale/mismatch, 2 input error.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "inventory-data-model"
ORACLE = MODEL_DIR / "phase2" / "expected-head-catalog.json"
FK_EDGES = MODEL_DIR / "verification" / "fk_edges.json"
CORE_MODULES = ("item_master", "traceability", "traceability_numbered", "inventory_ledger", "costing", "counts", "consigned")


def _load_model_helpers() -> Any:
    if str(MODEL_DIR) not in sys.path:
        sys.path.insert(0, str(MODEL_DIR))
    return importlib.import_module("build_model")


def _metadata_fks() -> dict[tuple[str, str], dict[str, Any]]:
    """Return {(child_table, constraint_name): {columns, target_table, target_columns}} for core tables."""
    from sqlalchemy import ForeignKeyConstraint

    model = _load_model_helpers()
    core = model.load_core_tables()
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for module in CORE_MODULES:
        md = importlib.import_module(f"app.modules.{module}.tables").metadata
        for table in md.tables.values():
            full = f"{table.schema}.{table.name}"
            if full not in core:
                continue
            for constraint in table.constraints:
                if not isinstance(constraint, ForeignKeyConstraint):
                    continue
                name = str(constraint.name)
                target = None
                target_columns: list[str] = []
                for element in constraint.elements:
                    parts = str(element.target_fullname).split(".")
                    if len(parts) == 3:
                        target = f"{parts[0]}.{parts[1]}"
                    target_columns.append(parts[-1])
                found[(full, name)] = {
                    "child_columns": [column.name for column in constraint.columns],
                    "target_table": target,
                    "target_columns": target_columns,
                }
    return found


def _signature(child: str, columns: list[str], target: str, target_columns: list[str]) -> tuple[Any, ...]:
    return (child, tuple(columns), target, tuple(target_columns))


def build_appendix() -> dict[str, Any]:
    model = _load_model_helpers()
    core = model.load_core_tables()
    entity_of = model.TABLE_COVERAGE
    oracle = json.loads(ORACLE.read_text(encoding="utf-8"))
    old = json.loads(FK_EDGES.read_text(encoding="utf-8")) if FK_EDGES.exists() else {}
    old_migration = list(old.get("migration_only_fks") or [])
    old_migration_by_key = {(row["child_table"], row["name"]): row for row in old_migration}
    old_edge_refs = {
        (row["child_table"], row["constraint"]): row.get("source_ref", "")
        for row in old.get("cross_entity_edges") or []
    }

    meta_fks = _metadata_fks()
    meta_by_name = set(meta_fks)
    meta_by_signature = {
        _signature(table, info["child_columns"], info["target_table"] or "", info["target_columns"]): (table, name)
        for (table, name), info in meta_fks.items()
    }

    installed_core = [fk for fk in oracle.get("fks") or [] if fk["child"] in core]
    installed_keys = {(fk["child"], fk["name"]) for fk in installed_core}

    # --- migration-only rows: frozen 43 list, verified by name and definition -------------------
    migration_rows: list[dict[str, Any]] = []
    missing_migration: list[str] = []
    installed_by_key = {(fk["child"], fk["name"]): fk for fk in installed_core}
    for row in old_migration:
        key = (row["child_table"], row["name"])
        installed = installed_by_key.get(key)
        if installed is None:
            missing_migration.append(f"{key[0]} {key[1]}")
            continue
        if (
            list(installed["columns"]) != list(row["child_columns"])
            or installed["target"] != row["target_table"]
            or list(installed["target_columns"]) != list(row["target_columns"])
            or installed["on_delete"] != row["on_delete"]
        ):
            missing_migration.append(f"{key[0]} {key[1]} definition mismatch")
            continue
        migration_rows.append(dict(row))
    if missing_migration:
        raise SystemExit("migration-only appendix mismatch: " + "; ".join(missing_migration[:10]))

    # --- name-drifted metadata FKs (installed name differs from metadata name) ------------------
    name_drifted: list[dict[str, Any]] = []
    non_metadata = [fk for fk in installed_core if (fk["child"], fk["name"]) not in meta_by_name]
    for fk in non_metadata:
        if (fk["child"], fk["name"]) in old_migration_by_key:
            continue
        signature = _signature(fk["child"], list(fk["columns"]), fk["target"], list(fk["target_columns"]))
        metadata_match = meta_by_signature.get(signature)
        if metadata_match is None:
            raise SystemExit(f"installed FK not in metadata or migration-only list: {fk['child']} {fk['name']}")
        name_drifted.append(
            {
                "child_table": fk["child"],
                "installed_name": fk["name"],
                "metadata_name": metadata_match[1],
                "child_columns": list(fk["columns"]),
                "target_table": fk["target"],
                "target_columns": list(fk["target_columns"]),
                "on_delete": fk["on_delete"],
                "note": "unexpected metadata<->DDL name drift after R-31 alignment; counted as metadata declaration, not migration-only.",
            }
        )
    name_drifted.sort(key=lambda row: (row["child_table"], row["installed_name"]))
    uninstalled_metadata = sorted(set(meta_by_name) - installed_keys)
    if uninstalled_metadata:
        raise SystemExit(
            f"metadata declarations not installed under their declared DDL names: {uninstalled_metadata}"
        )

    # --- cross-entity edges --------------------------------------------------------------------
    # Every installed core FK is either one of the 43 migration-only constraints or a metadata
    # declaration (257 name-matched after R-31 metadata-name alignment; 0 name-drifted rows).
    metadata_count = len(installed_core) - len(migration_rows)
    cross_edges: list[dict[str, Any]] = []
    for fk in installed_core:
        child_entity = entity_of.get(fk["child"])
        parent_entity = entity_of.get(fk["target"])
        if fk["target"] not in core or child_entity is None or parent_entity is None:
            continue
        if child_entity == parent_entity:
            continue
        is_migration = (fk["child"], fk["name"]) in old_migration_by_key
        source = "migration" if is_migration else "metadata"
        if source == "migration":
            source_ref = old_migration_by_key[(fk["child"], fk["name"])].get("source_ref", "") or old_edge_refs.get(
                (fk["child"], fk["name"]), ""
            )
        else:
            source_ref = f"app/modules/{core[fk['child']]}/tables.py"
        cross_edges.append(
            {
                "child_entity": child_entity,
                "parent_entity": parent_entity,
                "child_table": fk["child"],
                "child_columns": list(fk["columns"]),
                "target_table": fk["target"],
                "target_columns": list(fk["target_columns"]),
                "source": source,
                "constraint": fk["name"],
                "source_ref": source_ref,
                "on_delete": fk["on_delete"],
            }
        )
    cross_edges.sort(
        key=lambda row: (
            row["child_entity"],
            row["parent_entity"],
            row["child_table"],
            row["constraint"],
        )
    )
    pairs = {(row["child_entity"], row["parent_entity"]) for row in cross_edges}
    source_counts = Counter(row["source"] for row in cross_edges)

    # Consistency invariants.
    if len(installed_core) != 300:
        raise SystemExit(f"expected 300 installed core FKs, oracle has {len(installed_core)}")
    if metadata_count != 257:
        raise SystemExit(f"expected 257 metadata declarations, derived {metadata_count}")
    if len(migration_rows) != 43:
        raise SystemExit(f"expected 43 migration-only rows, derived {len(migration_rows)}")
    if len(meta_fks) != 257:
        raise SystemExit(f"expected 257 SQLAlchemy FK constraints on core tables, got {len(meta_fks)}")
    if len(name_drifted) != 0:
        raise SystemExit(f"expected 0 name-drifted metadata FKs, derived {len(name_drifted)}")

    return {
        "meta": {
            "generated_by": "tools/refresh_fk_appendix.py (task-66 R-31 metadata FK name alignment)",
            "repo_baseline": "main @ 8058075",
            "verified_snapshot": f"2026-12-28 task-66 R-31 metadata FK name alignment (head {oracle.get('head')}); "
            "metadata FK names pinned to installed 0044 DDL names; full 0035/0037/0038 metadata FK refresh "
            "from installed oracle + SQLAlchemy metadata",
            "oracle_head": oracle.get("head"),
            "definitions": {
                "migration_only_fks": "FK constraints added by migration DDL on the 86 core tables whose constraint name is not declared in SQLAlchemy metadata. 43 total = 1 (0005) + 3 (0006) + 6 (0007) + 8 (0008) + 21 (0013) + 1 (0015) + 3 (0017). Includes 4 target tables outside the core (pricing.*, procurement.*).",
                "cross_entity_edges": "Installed FK edges whose child and target tables both belong to the 86 core tables and whose child and parent map to different logical entities (52 entity ids), including both metadata and migration-only constraints. Deduplicated by (child_entity, parent_entity, child_table, child_columns, target_table, target_columns).",
                "entity_pairs": f"Distinct (child_entity, parent_entity) pairs among cross_entity_edges: {len(pairs)}.",
                "name_drifted_metadata_fks": "Installed FKs whose DDL name differs from the SQLAlchemy metadata name. R-31 aligned the 4 I-05 rows to the installed 0044 names (inventory_balance/inventory_balance_bin/inventory_balance_lot tenant FKs pinned as *_tenant_id_fkey; consignment transfer-line FK pinned as the 63-char truncated fk_consignment_ownership_transfer_consignment_ownership_transfe), so this list is empty (0 rows). Counted as metadata declarations; the 43 migration-only rows stay distinct.",
                "source": "metadata = declared in app/modules/<module>/tables.py; migration = added by migration DDL under app/migrations/versions/; installed truth = phase2/expected-head-catalog.json.",
            },
            "counts": {
                "migration_only_fk_count": len(migration_rows),
                "cross_entity_edges": len(cross_edges),
                "cross_entity_metadata_edges": source_counts.get("metadata", 0),
                "cross_entity_migration_edges": source_counts.get("migration", 0),
                "distinct_entity_pairs": len(pairs),
            },
            "metadata_fk_total_all_targets": metadata_count,
            "migration_only_fk_total": len(migration_rows),
            "installed_fk_total_expected": len(installed_core),
            "entity_count": len(model.ENTITIES),
            "core_table_count": len(core),
            "name_drifted_metadata_fk_count": len(name_drifted),
        },
        "migration_only_fks": migration_rows,
        "name_drifted_metadata_fks": name_drifted,
        "cross_entity_edges": cross_edges,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh the full FK appendix for the current head")
    parser.add_argument("--check", action="store_true", help="verify committed fk_edges.json is current")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        payload = build_appendix()
    except SystemExit as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.check:
        actual = json.loads(FK_EDGES.read_text(encoding="utf-8")) if FK_EDGES.exists() else None
        if actual != payload:
            print(
                "fk appendix is stale (run tools/refresh_fk_appendix.py): "
                f"committed edges={len((actual or {}).get('cross_entity_edges') or [])} "
                f"expected edges={len(payload['cross_entity_edges'])}",
                file=sys.stderr,
            )
            return 1
        print("fk appendix is current")
        return 0
    FK_EDGES.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(payload["meta"], indent=2))
    else:
        meta = payload["meta"]
        print(
            f"wrote {FK_EDGES.relative_to(ROOT)}: migration_only={meta['migration_only_fk_total']} "
            f"cross_entity_edges={meta['counts']['cross_entity_edges']} "
            f"pairs={meta['counts']['distinct_entity_pairs']} "
            f"metadata_edges={meta['counts']['cross_entity_metadata_edges']} "
            f"migration_edges={meta['counts']['cross_entity_migration_edges']} "
            f"name_drifted={meta['name_drifted_metadata_fk_count']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
