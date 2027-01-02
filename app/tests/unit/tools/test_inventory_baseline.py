"""Unit tests for tools/inventory_baseline.py (no database required)."""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[4]
MODULE_PATH = ROOT / "tools" / "inventory_baseline.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("inventory_baseline_under_test", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ib = _load_tool()


# --------------------------------------------------------------------------- helpers


def _table_rows(names: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for full in names:
        schema, name = full.split(".", 1)
        rows.append(
            {
                "schema": schema,
                "name": name,
                "full_name": full,
                "kind": "table",
                "is_partition": False,
            }
        )
    return rows


def _serial_months() -> list[tuple[int, int]]:
    return [(2026, 12), (2027, 1), (2027, 2), (2027, 3), (2027, 4), (2027, 5)]


def _expected_partition_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {
            "schema": entry["parent"].split(".")[0],
            "name": entry["name"],
            "parent": entry["parent"],
            "bound": entry["bound"],
            "is_core": True,
        }
        for entry in ib.expected_costing_partitions()
    ]
    for year, month in _serial_months():
        rows.append(
            {
                "schema": "traceability",
                "name": f"serial_number_history_{year:04d}{month:02d}",
                "parent": ib.SERIAL_HISTORY_PARENT,
                "bound": ib.expected_partition_bound(ib.SERIAL_HISTORY_PARENT, year, month),
                "is_core": True,
            }
        )
    for parent, name in ib.DEFAULT_PARTITIONS.items():
        rows.append(
            {
                "schema": parent.split(".")[0],
                "name": name,
                "parent": parent,
                "bound": "DEFAULT",
                "is_core": True,
            }
        )
    return rows


def _fk_constraint(fk: dict[str, Any], *, suffix: str = "") -> dict[str, Any]:
    return {
        "relation": fk["child_table"] + suffix,
        "name": fk["name"] + suffix,
        "type": "f",
        "inherited": False,
        "columns": list(fk["child_columns"]),
        "referenced_table": fk["target_table"],
        "referenced_columns": list(fk["target_columns"]),
        "on_delete": fk["on_delete"],
    }


def _constraints_from_expected(model: Any) -> list[dict[str, Any]]:
    return [_fk_constraint(fk) for fk in model.migration_only_fks]


def _fk_totals_constraints(count: int, *, inherited: int = 0) -> list[dict[str, Any]]:
    rows = [
        {
            "relation": "item_master.item",
            "name": f"fk_synthetic_{index}",
            "type": "f",
            "inherited": False,
        }
        for index in range(count)
    ]
    rows.extend(
        {
            "relation": "item_master.item",
            "name": f"fk_inherited_{index}",
            "type": "f",
            "inherited": True,
        }
        for index in range(inherited)
    )
    return rows


def _strict_report(model: Any) -> dict[str, Any]:
    return {
        "model_expected": model.to_report(),
        "expected_vs_installed": {
            "core_tables": {"status": "match"},
            "core_partitions": {"status": "match"},
            "migration_only_fks": {"status": "match"},
            "fk_totals": {"status": "match"},
        },
        "alembic_version": {"status": "match"},
        "probes": {
            "items": [
                {"id": "IMP-01", "status": "ok", "count": 0},
                {"id": "CNT-01", "status": "ok", "count": 0},
            ]
        },
    }


# ------------------------------------------------------------------------ DSN helpers


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgresql://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("postgresql+asyncpg://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("postgresql+psycopg2://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("postgres://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("  postgresql+asyncpg://u:p@h:5432/db  ", "postgresql://u:p@h:5432/db"),
        ("", ""),
    ],
)
def test_normalise_dsn(raw: str, expected: str) -> None:
    assert ib.normalise_dsn(raw) == expected


def test_redact_dsn_hides_password() -> None:
    redacted = ib.redact_dsn(
        "postgresql+asyncpg://inventory:s3cr3t@db.example:55430/inventory_phase0?sslmode=require"
    )
    assert "s3cr3t" not in redacted
    assert "inventory:***@" in redacted
    assert redacted == "postgresql://inventory:***@db.example:55430/inventory_phase0?sslmode=require"
    assert ib.redact_dsn("") == ""
    assert ib.redact_dsn("not-a-dsn") == "<unparseable-dsn>"


def test_quote_relation_escapes_identifiers() -> None:
    assert ib.quote_relation("inventory_ledger", "inventory_transaction") == (
        '"inventory_ledger"."inventory_transaction"'
    )
    assert ib.quote_ident('odd"name') == '"odd""name"'


# --------------------------------------------------------------------- expected model


def test_load_expected_model_matches_phase0_targets() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    assert model.loaded is True
    assert model.error is None
    assert len(model.core_tables) == 87
    assert len(set(model.core_tables)) == 87
    assert all("." in table for table in model.core_tables)
    assert len(model.migration_only_fks) == 43
    assert model.artifact_counts == {
        "core_tables": 87,
        "migration_only_fks": 43,
        "metadata_fks": 259,
        "installed_fks": 302,
    }
    assert model.consistent_with_targets is True
    assert model.targets == {
        "core_tables": 87,
        "core_partitions": 57,
        "migration_only_fks": 43,
        "metadata_fks": 259,
        "installed_fks": 302,
    }
    report = model.to_report()
    assert report["loaded"] is True
    assert report["expected_core_tables"] == 87
    assert report["expected_migration_only_fks"] == 43


def test_load_expected_model_missing_artifact_degrades(tmp_path: Path) -> None:
    model = ib.load_expected_model(tmp_path / "does-not-exist.json")
    assert model.loaded is False
    assert model.error is not None
    assert model.core_tables == ()
    assert model.migration_only_fks == ()
    assert model.consistent_with_targets is False
    assert model.to_report()["loaded"] is False


def test_expected_costing_partitions_shape() -> None:
    rows = ib.expected_costing_partitions()
    assert len(rows) == 48
    assert len({row["name"] for row in rows}) == 48
    by_name = {row["name"]: row for row in rows}
    first = by_name["cost_ledger_entry_202601"]
    assert first["parent"] == "costing.cost_ledger_entry"
    assert first["bound"] == "FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')"
    layer = by_name["cost_layer_consumption_202601"]
    assert layer["parent"] == "costing.cost_layer_consumption"
    assert layer["bound"] == (
        "FOR VALUES FROM ('2026-01-01 00:00:00+00') TO ('2026-02-01 00:00:00+00')"
    )
    last = by_name["cost_ledger_entry_202712"]
    assert last["bound"] == "FOR VALUES FROM ('2027-12-01') TO ('2028-01-01')"
    assert len(rows) + ib.SERIAL_HISTORY_PARTITION_COUNT + len(ib.DEFAULT_PARTITIONS) == 57


def test_month_parsing_and_next_months_roll_over_year() -> None:
    assert ib._month_from_partition_name("serial_number_history_202612") == (2026, 12)
    assert ib._month_from_partition_name("cost_ledger_entry_202702") == (2027, 2)
    assert ib._month_from_partition_name("no_month_here") is None
    assert ib._month_from_partition_name("serial_number_history_202613") is None
    assert ib._next_months((2026, 11), 4) == [(2026, 11), (2026, 12), (2027, 1), (2027, 2)]


# --------------------------------------------------------------- expected vs installed


def test_diff_core_tables_match_with_outside_model_tables() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    rows = _table_rows(list(model.core_tables))
    rows.append(
        {
            "schema": "platform",
            "name": "tenant",
            "full_name": "platform.tenant",
            "kind": "table",
            "is_partition": False,
        }
    )
    # A partition row in a core schema must not count as an installed core table.
    rows.append(
        {
            "schema": "costing",
            "name": "cost_ledger_entry_202601",
            "full_name": "costing.cost_ledger_entry_202601",
            "kind": "partition",
            "is_partition": True,
        }
    )
    diff = ib.diff_core_tables(rows, model.core_tables)
    assert diff["status"] == "match"
    assert diff["expected"] == 87
    assert diff["installed_core_tables"] == 87
    assert diff["installed_core_partitions"] == 1
    assert diff["missing"] == []
    assert diff["extra"] == []
    assert diff["unknown"] == []
    assert diff["outside_core_model"]["table_count"] == 1
    assert diff["outside_core_model"]["by_schema"] == {"platform": 1}


def test_diff_core_tables_reports_missing_and_extra() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    names = list(model.core_tables)
    missing_name = names.pop(0)
    rows = _table_rows(names)
    rows.append(
        {
            "schema": "costing",
            "name": "unexpected_costing_table",
            "full_name": "costing.unexpected_costing_table",
            "kind": "table",
            "is_partition": False,
        }
    )
    diff = ib.diff_core_tables(rows, model.core_tables)
    assert diff["status"] == "mismatch"
    assert diff["missing"] == [missing_name]
    assert diff["extra"] == ["costing.unexpected_costing_table"]
    assert diff["installed_core_tables"] == 87


def test_diff_core_tables_unavailable_without_model() -> None:
    diff = ib.diff_core_tables([], ())
    assert diff["status"] == "unavailable"
    assert diff["reason"]


def test_diff_core_partitions_match_on_clean_shape() -> None:
    diff = ib.diff_core_partitions(_expected_partition_rows())
    assert diff["status"] == "match"
    assert diff["expected_total"] == 57
    assert diff["installed_total"] == 57
    assert diff["missing"] == []
    assert diff["missing_count"] == 0
    assert diff["extra"] == []
    assert diff["extra_count"] == 0
    assert diff["bounds_mismatch"] == []
    assert diff["per_parent"] == {
        "costing.cost_ledger_entry": {"expected": 25, "installed": 25},
        "costing.cost_layer_consumption": {"expected": 25, "installed": 25},
        "traceability.serial_number_history": {"expected": 7, "installed": 7},
    }
    assert diff["default_partitions"]["installed"] == [
        "cost_layer_consumption_default",
        "cost_ledger_entry_default",
        "serial_number_history_default",
    ]
    assert diff["default_partitions"]["missing"] == []
    serial = diff["serial_history"]
    assert serial["contiguous_six_months"] is True
    assert serial["window_start"] == "2026-12"
    assert serial["window_end"] == "2027-05"
    assert serial["missing"] == []
    assert serial["extra"] == []


def test_diff_core_partitions_detects_missing_default_partition() -> None:
    rows = [row for row in _expected_partition_rows() if row["name"] != "cost_ledger_entry_default"]
    diff = ib.diff_core_partitions(rows)
    assert diff["status"] == "mismatch"
    assert diff["missing"] == ["cost_ledger_entry_default"]
    assert diff["default_partitions"]["missing"] == ["cost_ledger_entry_default"]
    assert diff["per_parent"]["costing.cost_ledger_entry"]["installed"] == 24


def test_diff_core_partitions_detects_missing_extra_and_bad_bound() -> None:
    rows = _expected_partition_rows()
    dropped = next(row for row in rows if row["name"] == "cost_ledger_entry_202606")
    rows = [row for row in rows if row["name"] != dropped["name"]]
    # A contiguous month after the fixed window is an accepted maintenance extension ...
    rows.append(
        {
            "schema": "costing",
            "name": "cost_layer_consumption_202801",
            "parent": "costing.cost_layer_consumption",
            "bound": ib.expected_partition_bound("costing.cost_layer_consumption", 2028, 1),
            "is_core": True,
        }
    )
    # ... while a non-month partition name in a core parent is still an unexpected extra.
    rows.append(
        {
            "schema": "costing",
            "name": "cost_layer_consumption_misc",
            "parent": "costing.cost_layer_consumption",
            "bound": "FOR VALUES FROM ('2028-02-01') TO ('2028-03-01')",
            "is_core": True,
        }
    )
    for row in rows:
        if row["name"] == "cost_ledger_entry_202601":
            row["bound"] = "FOR VALUES FROM ('2026-01-02') TO ('2026-02-01')"
    diff = ib.diff_core_partitions(rows)
    assert diff["status"] == "mismatch"
    assert diff["missing"] == ["cost_ledger_entry_202606"]
    assert diff["missing_count"] == 1
    assert diff["extensions"] == ["cost_layer_consumption_202801"]
    assert diff["extension_count"] == 1
    assert diff["extra"] == ["cost_layer_consumption_misc"]
    assert [item["name"] for item in diff["bounds_mismatch"]] == ["cost_ledger_entry_202601"]
    assert diff["per_parent"]["costing.cost_ledger_entry"]["installed"] == 24


def test_diff_core_partitions_accepts_contiguous_extensions() -> None:
    rows = _expected_partition_rows()
    for year, month in ((2028, 1), (2028, 2)):
        rows.append(
            {
                "schema": "costing",
                "name": f"cost_layer_consumption_{year:04d}{month:02d}",
                "parent": "costing.cost_layer_consumption",
                "bound": ib.expected_partition_bound("costing.cost_layer_consumption", year, month),
                "is_core": True,
            }
        )
    rows.append(
        {
            "schema": "traceability",
            "name": "serial_number_history_202706",
            "parent": ib.SERIAL_HISTORY_PARENT,
            "bound": ib.expected_partition_bound(ib.SERIAL_HISTORY_PARENT, 2027, 6),
            "is_core": True,
        }
    )
    diff = ib.diff_core_partitions(rows)
    assert diff["status"] == "match"
    assert diff["expected_total"] == 57  # minimum
    assert diff["installed_total"] == 60
    assert diff["extensions"] == [
        "cost_layer_consumption_202801",
        "cost_layer_consumption_202802",
        "serial_number_history_202706",
    ]
    assert diff["extension_count"] == 3
    assert diff["gaps"] == []
    assert diff["per_parent"]["costing.cost_layer_consumption"] == {"expected": 25, "installed": 27}
    assert diff["per_parent"]["traceability.serial_number_history"] == {"expected": 7, "installed": 8}
    assert diff["serial_history"]["contiguous_six_months"] is True
    assert diff["serial_history"]["extensions"] == ["serial_number_history_202706"]


def test_diff_core_partitions_rejects_gapped_extension() -> None:
    rows = _expected_partition_rows()
    rows.append(
        {
            "schema": "costing",
            "name": "cost_layer_consumption_202802",
            "parent": "costing.cost_layer_consumption",
            "bound": ib.expected_partition_bound("costing.cost_layer_consumption", 2028, 2),
            "is_core": True,
        }
    )
    diff = ib.diff_core_partitions(rows)
    assert diff["status"] == "mismatch"
    assert diff["gaps_count"] == 1
    assert diff["gaps"][0]["previous"] == "cost_layer_consumption_202712"
    assert diff["gaps"][0]["current"] == "cost_layer_consumption_202802"


def test_diff_core_partitions_detects_serial_window_gap() -> None:
    rows = [row for row in _expected_partition_rows() if row["name"] != "serial_number_history_202702"]
    diff = ib.diff_core_partitions(rows)
    assert diff["status"] == "mismatch"
    assert diff["serial_history"]["contiguous_six_months"] is False
    assert diff["serial_history"]["installed"] == 5
    assert diff["serial_history"]["missing"] == ["serial_number_history_202702"]
    assert diff["serial_history"]["missing_count"] == 1
    assert "serial_number_history_202702" in diff["missing"]


def test_diff_migration_only_fks_matches_expected_definitions() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    constraints = _constraints_from_expected(model)
    constraints.append(
        {
            "relation": "item_master.item",
            "name": "fk_item_metadata_only",
            "type": "f",
            "inherited": False,
        }
    )
    diff = ib.diff_migration_only_fks(model, constraints)
    assert diff["status"] == "match"
    assert diff["expected"] == 43
    assert diff["installed_matched"] == 43
    assert diff["installed_local_fks_total"] == 44
    assert diff["missing"] == []
    assert diff["definition_mismatches"] == []
    assert diff["other_installed_fks"] == 1


def test_diff_migration_only_fks_detects_missing_and_definition_mismatch() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    constraints = _constraints_from_expected(model)
    removed = constraints.pop(0)
    constraints[0] = dict(constraints[0])
    constraints[0]["referenced_table"] = "pg_catalog.pg_class"
    constraints[0]["on_delete"] = "CASCADE"
    diff = ib.diff_migration_only_fks(model, constraints)
    assert diff["status"] == "mismatch"
    assert diff["installed_matched"] == 42
    assert diff["missing"] == [{"name": removed["name"], "child_table": removed["relation"]}]
    assert len(diff["definition_mismatches"]) == 1
    fields = {item["field"] for item in diff["definition_mismatches"][0]["differences"]}
    assert fields == {"target_table", "on_delete"}


def test_diff_migration_only_fks_unavailable_without_model() -> None:
    model = ib.load_expected_model(Path("/nonexistent/model.json"))
    diff = ib.diff_migration_only_fks(model, [])
    assert diff["status"] == "unavailable"


def test_diff_fk_totals_counts_local_only() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    assert ib.diff_fk_totals(model, _fk_totals_constraints(302, inherited=12)) == {
        "status": "match",
        "expected": 302,
        "installed": 302,
        "delta": 0,
        "expected_breakdown": {"metadata_fks": 259, "migration_only_fks": 43},
        "scope": (
            "Local FK constraints (pg_constraint.contype='f', conparentid=0) on relations "
            "in the six core schemas; inherited partition copies are excluded."
        ),
    }
    short = ib.diff_fk_totals(model, _fk_totals_constraints(301))
    assert short["status"] == "mismatch"
    assert short["installed"] == 301
    assert short["delta"] == -1
    too_many = ib.diff_fk_totals(model, _fk_totals_constraints(303))
    assert too_many["status"] == "mismatch"
    assert too_many["delta"] == 1


def test_compare_alembic() -> None:
    match = ib.compare_alembic(
        {"version_table": "public.alembic_version", "installed": ["0032_x"], "reason": None}, "0032_x"
    )
    assert match["status"] == "match"
    mismatch = ib.compare_alembic(
        {"version_table": "public.alembic_version", "installed": ["0031_y"], "reason": None}, "0032_x"
    )
    assert mismatch["status"] == "mismatch"
    unavailable = ib.compare_alembic({"version_table": None, "installed": [], "reason": "no table"}, "0032_x")
    assert unavailable["status"] == "unavailable"
    unknown = ib.compare_alembic(
        {"version_table": "public.alembic_version", "installed": ["0032_x"], "reason": None}, None
    )
    assert unknown["status"] == "unknown_repo_head"


# --------------------------------------------------------------------------- probes


def test_probe_ids_and_plan_coverage_are_complete() -> None:
    ids = [spec.id for spec in ib.PROBES]
    assert len(ids) == len(set(ids))
    assert ids == list(ib.PROBE_IDS)
    assert len(ids) >= 30
    refs = {ref for spec in ib.PROBES for ref in spec.plan_refs}
    # Core gaps the Phase 0 baseline must cover (plan §Phase 0 + review 06).
    required = {
        "R-01",
        "R-02",
        "R-08",
        "C-12",
        "C-13",
        "C-18",
        "C-19",
        "C-20",
        "C-21",
        "M-01",
        "M-07",
        "M-08",
        "M-14",
        "M-16",
        "M-17",
        "M-21",
        "M-22",
        "M-23",
        "M-24",
    }
    assert required <= refs
    categories = {spec.category for spec in ib.PROBES}
    assert {
        "imports",
        "cost_documents",
        "counts",
        "transfer_order",
        "unowned_projections",
        "manufacturing_wip",
        "fiscal_period",
        "cost_version",
    } <= categories


@pytest.mark.parametrize("spec", ib.PROBES, ids=[spec.id for spec in ib.PROBES])
def test_build_probe_sql_is_single_select_with_ordered_sample(spec: Any) -> None:
    sql = ib.build_probe_sql(spec, 5)
    assert set(sql) == {"count", "sample"}
    assert sql["count"].startswith("SELECT count(*) FROM ")
    assert "WHERE " in sql["count"]
    assert sql["sample"].startswith("SELECT (")
    assert " AS id FROM " in sql["sample"]
    assert sql["sample"].endswith("ORDER BY 1 LIMIT 5")
    for statement in sql.values():
        assert ";" not in statement
        assert ib.assert_read_only_sql(statement) == statement


def test_build_probe_sql_validates_sample_limit() -> None:
    with pytest.raises(ValueError):
        ib.build_probe_sql(ib.PROBES[0], 0)
    with pytest.raises(ValueError):
        ib.build_probe_sql(ib.PROBES[0], 101)
    for limit in (1, 100):
        assert ib.build_probe_sql(ib.PROBES[0], limit)["sample"].endswith(f"LIMIT {limit}")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "SELECT count(*) FROM inventory_ledger.import_batch",
        "WITH x AS (SELECT 1 AS id) SELECT * FROM x",
        "SELECT 1;",
    ],
)
def test_assert_read_only_sql_accepts_selects(sql: str) -> None:
    assert ib.assert_read_only_sql(sql) == sql.rstrip(";").strip()


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "DELETE FROM inventory_ledger.import_batch",
        "UPDATE inventory_ledger.import_batch SET status = 'POSTED'",
        "INSERT INTO inventory_ledger.import_batch VALUES (1)",
        "ALTER TABLE inventory_ledger.import_batch ADD COLUMN x int",
        "DROP TABLE inventory_ledger.import_batch",
        "SELECT 1; DROP TABLE inventory_ledger.import_batch",
        "SELECT 1; SELECT 2",
        "SELECT * INTO new_table FROM inventory_ledger.import_batch",
        "SET statement_timeout = 0",
        "WITH d AS (DELETE FROM inventory_ledger.import_batch RETURNING *) SELECT * FROM d",
    ],
)
def test_assert_read_only_sql_rejects_writes_and_multi_statements(sql: str) -> None:
    with pytest.raises(ValueError):
        ib.assert_read_only_sql(sql)


def test_requirements_missing_reports_relation_and_column() -> None:
    spec = next(item for item in ib.PROBES if item.id == "IMP-01")
    full = {
        "inventory_ledger.import_batch_row": {
            "id",
            "tenant_id",
            "status",
            "inventory_transaction_id",
        },
        "inventory_ledger.inventory_transaction": {"id", "tenant_id"},
    }
    assert ib.requirements_missing(spec, full) == []
    without_column = {
        "inventory_ledger.import_batch_row": {"id", "tenant_id", "status"},
        "inventory_ledger.inventory_transaction": {"id", "tenant_id"},
    }
    assert ib.requirements_missing(spec, without_column) == [
        "column inventory_ledger.import_batch_row.inventory_transaction_id"
    ]
    assert ib.requirements_missing(spec, {"inventory_ledger.inventory_transaction": {"id", "tenant_id"}}) == [
        "relation inventory_ledger.import_batch_row"
    ]


def test_counts_probes_degrade_when_snapshot_columns_absent() -> None:
    spec = next(item for item in ib.PROBES if item.id == "CNT-01")
    # Columns as installed at 0032: inventory_count_snapshot has no uom_id/qty_class.
    columns = {"counts.inventory_count_snapshot": {"id", "snapshot_qty"}}
    assert ib.requirements_missing(spec, columns) == [
        "column counts.inventory_count_snapshot.uom_id"
    ]
    # If a later migration adds the column the probe becomes executable.
    assert ib.requirements_missing(spec, {"counts.inventory_count_snapshot": {"id", "uom_id"}}) == []


def test_cnt03_probe_scopes_in_transit_to_positions_without_on_hand_balance() -> None:
    """Review 11 MINOR-2: separate IN_TRANSIT stock must not flag an ON_HAND-snapshotted count line."""
    spec = next(item for item in ib.PROBES if item.id == "CNT-03")
    sql = ib.build_probe_sql(spec, 5)["count"]
    assert "b.qty_class = 'IN_TRANSIT'" in sql
    assert "h.qty_class = 'ON_HAND'" in sql and "NOT EXISTS" in sql
    assert "l.snapshot_qty <> 0" in sql
    requirements = dict(spec.requires)
    assert "snapshot_qty" in requirements["counts.inventory_count_line"]
    assert "qty_class" in requirements["inventory_ledger.inventory_balance"]


def test_cnt04_probe_requires_t20_for_owned_and_allows_t23_for_consigned() -> None:
    """Review 11 MINOR-2 / D-15: consigned counts posted through T-23 are valid, not missing-T-20."""
    spec = next(item for item in ib.PROBES if item.id == "CNT-04")
    sql = ib.build_probe_sql(spec, 5)["count"]
    assert "t.id = c.posted_transaction_id" in sql
    assert "t.transaction_type = 'T-20'" in sql
    assert "t.transaction_type = 'T-23'" in sql
    assert "l.ownership = 'CONSIGNED'" in sql
    assert "t.source_doc_type = 'INVENTORY_COUNT'" in sql and "t.source_doc_id = c.id" in sql
    requirements = dict(spec.requires)
    assert {"counted_qty", "snapshot_qty", "ownership"} <= set(requirements["counts.inventory_count_line"])
    assert {"source_doc_type", "source_doc_id"} <= set(requirements["inventory_ledger.inventory_transaction"])
    assert "zero-variance" in spec.interpretation.lower()


@pytest.mark.asyncio
async def test_execute_probe_unavailable_does_not_query() -> None:
    class _NoQueryConnection:
        def transaction(self) -> Any:
            raise AssertionError("a probe with missing columns must not run SQL")

    spec = next(item for item in ib.PROBES if item.id == "CNT-01")
    result = await ib.execute_probe(_NoQueryConnection(), spec, {"counts.inventory_count_snapshot": {"id"}})
    assert result["status"] == "unavailable"
    assert result["count"] is None
    assert result["sample_ids"] == []
    assert "counts.inventory_count_snapshot.uom_id" in result["reason"]
    assert result["sql"].startswith("SELECT count(*) FROM counts.inventory_count_snapshot s")


def test_probe_summary_separates_ok_unavailable_error_and_flagged() -> None:
    items = [
        {"id": "A", "status": "ok", "count": 0},
        {"id": "B", "status": "ok", "count": 3},
        {"id": "C", "status": "unavailable", "count": None},
        {"id": "D", "status": "error", "count": None},
        {"id": "E", "status": "ok", "count": 2},
    ]
    summary = ib.probe_summary(items)
    assert summary["total"] == 5
    assert summary["ok"] == 3
    assert summary["unavailable"] == 1
    assert summary["error"] == 1
    assert summary["with_rows"] == 2
    assert summary["rows_flagged_total"] == 5
    assert summary["flagged_ids"] == ["B", "E"]
    assert summary["unavailable_ids"] == ["C"]
    assert summary["error_ids"] == ["D"]


# ------------------------------------------------------------------------- reporting


def test_stable_json_is_deterministic_sorted_and_type_safe() -> None:
    payload = {
        "b": Decimal("1.20"),
        "a": [uuid.UUID("00000000-0000-0000-0000-000000000001")],
        "c": {"z": 1, "a": 2},
        "s": {3, 1, 2},
        "n": None,
        "flag": True,
    }
    pretty = ib.stable_json(payload, pretty=True)
    compact = ib.stable_json(payload, pretty=False)
    assert pretty == ib.stable_json(payload, pretty=True)
    assert compact == ib.stable_json(payload, pretty=False)
    assert pretty.endswith("\n")
    assert compact.endswith("\n")
    assert compact.count("\n") == 1
    parsed = json.loads(pretty)
    assert parsed["b"] == "1.20"
    assert parsed["s"] == ["1", "2", "3"]
    assert parsed["c"] == {"a": 2, "z": 1}
    # Sorted key order: top-level "a" before "b" before "c".
    assert pretty.index('"a":') < pretty.index('"b":') < pretty.index('"c":')
    with pytest.raises(ValueError):
        ib.stable_json({"bad": float("nan")})


def test_build_summary_uses_expected_and_diff_counts() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    summary = ib.build_summary(
        expected=model,
        alembic_section={"status": "match", "installed": ["0032_x"], "repo_head": "0032_x"},
        table_diff={"status": "match", "expected": 87, "installed_core_tables": 87, "missing": [], "extra": []},
        partition_diff={
            "status": "match",
            "expected_total": 57,
            "installed_total": 57,
            "missing": [],
            "missing_count": 0,
            "extra": [],
            "extra_count": 0,
        },
        migration_fk_diff={
            "status": "match",
            "expected": 43,
            "installed_matched": 43,
            "missing": [],
            "definition_mismatches": [],
        },
        fk_totals={"status": "match", "expected": 302, "installed": 302, "delta": 0},
        probes=ib.probe_summary([{"id": "X", "status": "ok", "count": 0}]),
    )
    assert summary["observational_only"] is True
    assert summary["expected_model_loaded"] is True
    assert summary["expected"] == {
        "core_tables": 87,
        "core_partitions": 57,
        "migration_only_fks": 43,
        "installed_fks": 302,
    }
    assert summary["core_tables"] == {"status": "match", "installed": 87, "missing": 0, "extra": 0}
    assert summary["core_partitions"]["installed"] == 57
    assert summary["migration_only_fks"]["matched"] == 43
    assert summary["installed_fks"]["delta"] == 0
    assert summary["verdict"] == "baseline_captured_observational_only"


def test_strict_failures_passes_clean_report_and_flags_each_condition() -> None:
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    clean = _strict_report(model)
    assert ib.strict_failures(clean) == []

    flagged = _strict_report(model)
    flagged["probes"]["items"][0]["count"] = 2
    assert any("flagged 2" in reason for reason in ib.strict_failures(flagged))

    unavailable = _strict_report(model)
    unavailable["probes"]["items"][1] = {
        "id": "CNT-01",
        "status": "unavailable",
        "count": None,
        "reason": "missing column",
    }
    assert any("unavailable" in reason for reason in ib.strict_failures(unavailable))

    broken_diff = _strict_report(model)
    broken_diff["expected_vs_installed"]["core_tables"]["status"] = "mismatch"
    assert any("core tables" in reason for reason in ib.strict_failures(broken_diff))

    broken_alembic = _strict_report(model)
    broken_alembic["alembic_version"]["status"] = "mismatch"
    assert any("alembic" in reason for reason in ib.strict_failures(broken_alembic))

    broken_model = _strict_report(model)
    broken_model["model_expected"]["loaded"] = False
    broken_model["model_expected"]["error"] = "boom"
    assert any("expected model artifact" in reason for reason in ib.strict_failures(broken_model))


def test_build_installed_section_summarises_core_catalog() -> None:
    tables = [
        {
            "schema": "costing",
            "name": "cost_ledger_entry",
            "full_name": "costing.cost_ledger_entry",
            "kind": "partitioned",
            "is_partition": False,
            "parent": None,
            "rls_enabled": True,
            "rls_forced": False,
            "row_count": 0,
            "row_count_status": "ok",
            "row_count_error": None,
            "column_count": 3,
        },
        {
            "schema": "costing",
            "name": "cost_ledger_entry_202601",
            "full_name": "costing.cost_ledger_entry_202601",
            "kind": "partition",
            "is_partition": True,
            "parent": "costing.cost_ledger_entry",
            "rls_enabled": False,
            "rls_forced": False,
            "row_count": 0,
            "row_count_status": "ok",
            "row_count_error": None,
            "column_count": 3,
        },
        {
            "schema": "platform",
            "name": "tenant",
            "full_name": "platform.tenant",
            "kind": "table",
            "is_partition": False,
            "parent": None,
            "rls_enabled": False,
            "rls_forced": False,
            "row_count": 5,
            "row_count_status": "ok",
            "row_count_error": None,
            "column_count": 2,
        },
    ]
    constraints = [
        {"schema": "costing", "type": "p", "inherited": False},
        {"schema": "costing", "type": "f", "inherited": False},
        {"schema": "costing", "type": "f", "inherited": True},
        {"schema": "platform", "type": "f", "inherited": False},
    ]
    indexes = [
        {"schema": "costing", "method": "btree", "is_unique": True, "is_primary": True, "is_valid": True},
    ]
    triggers = [
        {"schema": "costing", "enabled_code": "O", "inherited": False},
    ]
    policies = [
        {"schema": "costing"},
        {"schema": "platform"},
    ]
    grants_section = {
        "available": True,
        "reason": None,
        "summary": {"core_table_grantee_pairs": 1},
        "items": [{"table": "costing.cost_ledger_entry", "grantee": "inventory"}],
        "note": "n",
    }
    section = ib.build_installed_section(
        tables=tables,
        partitions=[],
        constraints=constraints[:3],
        indexes=indexes,
        triggers=triggers,
        policies=policies,
        grants_section=grants_section,
        all_policies=policies,
        all_grants_raw=[{"schema": "costing"}, {"schema": "platform"}],
        all_constraints=constraints,
        all_indexes=indexes,
        all_triggers=triggers,
        row_counts_enabled=True,
    )
    assert section["summary"]["user_relations"] == 3
    assert section["summary"]["core_tables"] == 1
    assert section["summary"]["core_partitions"] == 1
    assert section["summary"]["row_counts_ok"] == 3
    assert section["constraints"]["summary"] == {
        "total": 3,
        "inherited": 1,
        "local": 2,
        "local_by_type": {"f": 1, "p": 1},
        "local_foreign_keys": 1,
    }
    assert section["constraints"]["items"] == constraints[:3]
    assert section["rls"]["summary"]["core_parents_without_rls"] == 0
    assert section["rls"]["tables_without_rls_in_core"] == []
    assert section["rls"]["policies"] == [{"schema": "costing"}]
    assert section["grants"]["items"] == grants_section["items"]
    assert section["catalog_by_schema"]["constraints"] == {"costing": 3, "platform": 1}
    assert section["catalog_by_schema"]["policies"] == {"costing": 1, "platform": 1}
    assert section["catalog_by_schema"]["tables"]["platform"] == {
        "relations": 1,
        "tables": 1,
        "partitioned_parents": 0,
        "partitions": 0,
    }


def test_aggregate_grants_collapses_privileges_per_table_and_grantee() -> None:
    rows = [
        {
            "schema": "costing",
            "table": "cost_ledger_entry",
            "grantee": "inventory",
            "privilege": "SELECT",
            "is_grantable": False,
        },
        {
            "schema": "costing",
            "table": "cost_ledger_entry",
            "grantee": "inventory",
            "privilege": "UPDATE",
            "is_grantable": True,
        },
        {
            "schema": "costing",
            "table": "cost_ledger_entry",
            "grantee": "PUBLIC",
            "privilege": "SELECT",
            "is_grantable": False,
        },
        {
            "schema": "platform",
            "table": "tenant",
            "grantee": "inventory",
            "privilege": "SELECT",
            "is_grantable": False,
        },
    ]
    section = ib.aggregate_grants_for_report(rows, ib.CORE_SCHEMAS)
    assert section["available"] is True
    assert section["summary"]["core_table_grantee_pairs"] == 2
    assert section["summary"]["core_tables_with_grants"] == 1
    assert section["summary"]["core_grantees"] == ["PUBLIC", "inventory"]
    assert section["summary"]["core_public_grantee_pairs"] == 1
    assert section["summary"]["all_grant_rows_by_schema"] == {"costing": 3, "platform": 1}
    by_grantee = {item["grantee"]: item for item in section["items"]}
    assert by_grantee["inventory"]["privileges"] == ["SELECT", "UPDATE"]
    assert by_grantee["inventory"]["grantable"] == ["UPDATE"]
    assert by_grantee["PUBLIC"]["privileges"] == ["SELECT"]


# ------------------------------------------------------------------- repo/CLI helpers


def test_discover_repo_alembic_head_real_and_synthetic(tmp_path: Path) -> None:
    real_head = ib.discover_repo_alembic_head(ib.DEFAULT_VERSIONS_DIR)
    assert real_head is not None
    assert real_head.startswith("0051_")
    (tmp_path / "0001_a.py").write_text('revision = "0001_a"\ndown_revision = None\n', encoding="utf-8")
    (tmp_path / "0002_b.py").write_text('revision = "0002_b"\ndown_revision = "0001_a"\n', encoding="utf-8")
    assert ib.discover_repo_alembic_head(tmp_path) == "0002_b"
    (tmp_path / "0003_c.py").write_text('revision = "0003_c"\ndown_revision = "0002_b"\n', encoding="utf-8")
    (tmp_path / "0003_d.py").write_text('revision = "0003_d"\ndown_revision = "0002_b"\n', encoding="utf-8")
    assert ib.discover_repo_alembic_head(tmp_path) is None
    assert ib.discover_repo_alembic_head(tmp_path / "missing") is None


def test_build_parser_defaults_and_flags() -> None:
    parser = ib.build_parser()
    args = parser.parse_args(["--output", "out.json"])
    assert args.output == "out.json"
    assert args.dsn is None
    assert args.row_counts is True
    assert args.pretty is False
    assert args.label == "unlabelled"
    assert args.strict is False
    assert args.sample_limit == 10
    assert args.statement_timeout_ms == 30000
    assert args.model == str(ib.DEFAULT_MODEL)

    args = parser.parse_args(
        [
            "--dsn",
            "postgresql://u:p@h/db",
            "--output",
            "out.json",
            "--no-row-counts",
            "--pretty",
            "--label",
            "demo",
            "--strict",
            "--sample-limit",
            "3",
        ]
    )
    assert args.dsn == "postgresql://u:p@h/db"
    assert args.row_counts is False
    assert args.pretty is True
    assert args.label == "demo"
    assert args.strict is True
    assert args.sample_limit == 3


def test_report_schema_constants_and_disclaimer_are_explicit() -> None:
    assert ib.REPORT_SCHEMA == "inventory-phase0-baseline/1"
    assert ib.DISCLAIMER.startswith("OBSERVATIONAL BASELINE ONLY")
    assert "does not prove" in ib.DISCLAIMER
    assert any("not from production" in item for item in ib.LIMITATIONS)
    assert any("Row counts are exact COUNT(*)" in item for item in ib.LIMITATIONS)
