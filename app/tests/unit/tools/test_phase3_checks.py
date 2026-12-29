"""No-DB unit tests for tools/phase3_checks.py (registry, filters, SQL guard, state rules, report).

The database-backed fixture tests live in app/tests/integration/phase3/test_phase3_gates.py.
Keep this module importable without Postgres.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "phase3_checks.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("phase3_checks_under_test", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


p3 = _load_tool()


# --------------------------------------------------------------------------- registry / filters
def test_registry_has_all_phase3_gates_and_nothing_not_evaluated() -> None:
    expected = {
        "C-01", "C-02a", "C-02b", "C-03", "C-04", "C-05", "C-06", "C-07", "C-08", "C-09",
        "C-10", "C-11", "C-12", "C-13", "C-14", "C-15", "C-16", "C-17", "C-18", "C-19", "C-20", "C-21",
    }
    assert set(p3.CHECK_BY_ID) == expected
    assert set(p3.CHECK_FUNCS) == expected
    # All remaining deliverable checks are gates; C-02b is now a gate for new rows with a
    # report-only legacy-zero exception component (not a report-only top-level check).
    assert [spec.id for spec in p3.CHECK_SPECS if spec.kind == "report-only"] == []
    assert {spec.id for spec in p3.CHECK_SPECS if spec.kind == "gate"} == expected
    assert p3.CHECK_BY_ID["C-02b"].kind == "gate"
    assert all(spec.rule and spec.authority for spec in p3.CHECK_SPECS)
    # Registry order is sorted by numeric check id (C-02a/C-02b before C-03, etc.).
    assert [spec.id for spec in p3.CHECK_SPECS] == [
        "C-01", "C-02a", "C-02b", "C-03", "C-04", "C-05", "C-06", "C-07", "C-08", "C-09",
        "C-10", "C-11", "C-12", "C-13", "C-14", "C-15", "C-16", "C-17", "C-18", "C-19", "C-20", "C-21",
    ]
    # C-08 was wired after p3-ledger delivered 0039_serial_projection_writers + serial_c08 helper;
    # the not_evaluated list is now empty (all C-01..C-21 checks are evaluated).
    not_evaluated = {item["id"] for item in p3.NOT_EVALUATED}
    assert not_evaluated == set()
    assert p3.CHECK_BY_ID["C-08"].kind == "gate"


def test_check_id_normalisation_and_selection_filters() -> None:
    assert p3.canonical_check_id("c-4") == "C-04"
    assert p3.canonical_check_id("4") == "C-04"
    assert p3.canonical_check_id("C-2A") == "C-02a"
    assert p3.canonical_check_id("17") == "C-17"
    assert p3.canonical_check_id(" c-05 ") == "C-05"
    with pytest.raises(ValueError):
        p3.canonical_check_id("C-99")
    with pytest.raises(ValueError):
        p3.canonical_check_id("nonsense")

    assert p3.select_check_ids(["c-4,5,C-17"], None) == ["C-04", "C-05", "C-17"]
    assert p3.select_check_ids(None, ["C-14", "c-16"]) == [
        spec.id for spec in p3.CHECK_SPECS if spec.id not in {"C-14", "C-16"}
    ]
    assert p3.select_check_ids(None, None, "report-only") == []
    assert p3.select_check_ids(None, None, "gate") == [spec.id for spec in p3.CHECK_SPECS]
    assert p3.select_check_ids(["C-04,C-05"], None, "report-only") == []
    # Selection order follows the registry, not the user's order.
    assert p3.select_check_ids(["C-17,C-04"], None) == ["C-04", "C-17"]


def test_c02b_legacy_cutoff_default_env_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PHASE3_C02B_LEGACY_CUTOFF", raising=False)
    assert p3.c02b_legacy_cutoff() == datetime(2026, 12, 24, tzinfo=UTC)
    monkeypatch.setenv("PHASE3_C02B_LEGACY_CUTOFF", "2027-01-02T03:04:05Z")
    assert p3.c02b_legacy_cutoff() == datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    monkeypatch.setenv("PHASE3_C02B_LEGACY_CUTOFF", "2027-01-02T03:04:05")
    assert p3.c02b_legacy_cutoff().tzinfo == UTC
    monkeypatch.setenv("PHASE3_C02B_LEGACY_CUTOFF", "not-a-timestamp")
    with pytest.raises(p3.ToolError):
        p3.c02b_legacy_cutoff()


# --------------------------------------------------------------------------- read-only guard
def test_read_only_sql_guard_allows_select_with_and_rejects_writes() -> None:
    assert p3.assert_read_only_sql("SELECT 1") == "SELECT 1"
    assert p3.assert_read_only_sql("  WITH x AS (SELECT 1 AS a) SELECT a FROM x; ") == (
        "WITH x AS (SELECT 1 AS a) SELECT a FROM x"
    )
    # Keywords inside string literals are data, not statements.
    assert p3.assert_read_only_sql("SELECT 'UPDATE inventory_balance SET x = 1' AS text") == (
        "SELECT 'UPDATE inventory_balance SET x = 1' AS text"
    )
    for bad in (
        "UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 1",
        "INSERT INTO inventory_ledger.inventory_balance VALUES (1)",
        "DELETE FROM inventory_ledger.inventory_balance",
        "ALTER TABLE inventory_ledger.inventory_balance DROP COLUMN x",
        "SELECT 1; DELETE FROM inventory_ledger.inventory_balance",
        "SELECT 1; SELECT 2",
        "SET default_transaction_read_only = off",
        "BEGIN; SELECT 1",
        "",
    ):
        with pytest.raises(ValueError):
            p3.assert_read_only_sql(bad)


# --------------------------------------------------------------------------- C-17 state rules
def test_transfer_line_derived_state_classifier() -> None:
    cases = [
        # requested, fulfilled, received, closed_qty, is_closed -> state
        (5, 0, 0, 0, False, "OPEN"),
        (5, 0, 0, 0, True, "CANCELLED_DRAFT"),  # known draft-cancel extension
        (5, 5, 0, 0, False, "IN_TRANSIT"),
        (5, 5, 5, 0, False, "RECEIVED_OPEN"),
        (5, 5, 5, 0, True, "RECEIVED_CLOSED"),
        (5, 0, 0, 5, True, "SHORT_CLOSED"),
        # Not reachable from the delivered writers -> illegal/unknown.
        (5, 5, 0, 0, True, None),  # in transit yet closed
        (5, 0, 0, 0, False, "OPEN"),  # control
        (5, 5, 0, 5, False, None),  # closed qty beyond requested - fulfilled
        (5, 0, 0, 2, True, None),  # partial short-close (writer closes the full remainder)
        (5, 5, 0, 0, True, None),
        (5, 0, 0, 5, False, None),  # closed qty without is_closed
        (5, 2, 0, 0, False, None),  # partial fulfilment (D-04 whole-line)
        (5, 5, 2, 0, False, None),  # partial receipt (D-04 whole-line)
        (0, 0, 0, 0, False, None),  # requested must be > 0
    ]
    for requested, fulfilled, received, closed, is_closed, expected in cases:
        got = p3.classify_transfer_line_state(requested, fulfilled, received, closed, is_closed)
        assert got == expected, (requested, fulfilled, received, closed, is_closed, got, expected)


def test_allowed_state_sets_match_declared_tables_and_keep_known_extensions_legal() -> None:
    from app.modules.costing import tables as costing_tables
    from app.modules.counts import tables as counts_tables
    from app.modules.manufacturing import state_machines as mfg_machines
    from app.modules.manufacturing import tables as mfg_tables

    rules = {(rule.relation, rule.column): rule for rule in p3.ALLOWED_STATES}
    assert len(rules) == len(p3.ALLOWED_STATES), "duplicate (relation, column) state rules"
    for rule in p3.ALLOWED_STATES:
        assert rule.allowed, (rule.relation, rule.column)
        assert len(set(rule.allowed)) == len(rule.allowed), rule
        assert set(rule.extension_states) <= set(rule.allowed), rule
        assert set(rule.declared_only_states) <= set(rule.allowed), rule
        assert not (set(rule.extension_states) & set(rule.declared_only_states)), rule

    # Allowed sets mirror the repo's declared enums / state machines.
    assert set(rules[("counts.count_plan", "status")].allowed) == set(counts_tables.PLAN_STATUSES)
    assert set(rules[("counts.inventory_count", "status")].allowed) == set(counts_tables.COUNT_STATUSES)
    assert set(rules[("counts.inventory_count_line", "count_status")].allowed) == set(counts_tables.LINE_STATUSES)
    assert set(rules[("manufacturing.work_order", "status")].allowed) == set(mfg_tables.WO_STATUSES)
    assert set(rules[("manufacturing.work_order_line", "status")].allowed) == set(mfg_tables.WO_LINE_STATUSES)
    assert set(rules[("manufacturing.work_order_operation", "status")].allowed) == set(mfg_tables.OPERATION_STATUSES)
    assert set(rules[("manufacturing.wip_transaction", "status")].allowed) == set(mfg_tables.WIP_STATUSES)
    assert set(rules[("manufacturing.assembly_build", "status")].allowed) == set(mfg_tables.BUILD_STATUSES)
    assert set(rules[("manufacturing.assembly_unbuild", "status")].allowed) == set(mfg_tables.BUILD_STATUSES)
    assert set(rules[("manufacturing.outsourced_operation", "status")].allowed) == set(mfg_tables.OUTSOURCED_STATUSES)
    assert set(rules[("manufacturing.eco", "status")].allowed) == set(mfg_tables.ECO_STATUSES)
    assert set(rules[("manufacturing.eco_line", "status")].allowed) == set(mfg_tables.ECO_LINE_STATUSES)
    assert set(rules[("manufacturing.scheduling_run", "status")].allowed) == set(mfg_tables.SCHEDULING_RUN_STATUSES)
    assert set(rules[("manufacturing.work_order_wip_balance", "status")].allowed) == set(mfg_tables.WIP_BALANCE_STATUSES)
    assert set(rules[("costing.item_cost", "status")].allowed) == set(costing_tables.COST_STATUSES)
    assert set(rules[("costing.cost_layer", "status")].allowed) == set(costing_tables.LAYER_STATUSES)
    assert set(rules[("costing.location_costing_group", "status")].allowed) == set(costing_tables.GROUP_STATUSES)

    # Every transition declared by a state machine stays inside the allowed set (and no declared
    # target is missing from the rule).
    machine_rules = {
        "work_order": ("manufacturing.work_order", "status"),
        "wip_transaction": ("manufacturing.wip_transaction", "status"),
        "assembly_build": ("manufacturing.assembly_build", "status"),
        "assembly_unbuild": ("manufacturing.assembly_unbuild", "status"),
        "outsourced_operation": ("manufacturing.outsourced_operation", "status"),
        "eco": ("manufacturing.eco", "status"),
        "scheduling_run": ("manufacturing.scheduling_run", "status"),
    }
    for machine, (relation, column) in machine_rules.items():
        transitions = mfg_machines.MACHINES[machine]
        allowed = set(rules[(relation, column)].allowed)
        seen = set(transitions)
        for targets in transitions.values():
            seen |= set(targets)
        assert seen <= allowed, (machine, sorted(seen - allowed))

    # Known extension / declared-only states are legal, explicitly labelled, and not in "illegal"
    # territory: counts CANCELLED (internal stale-DRAFT cleanup) and in_transit PARTIALLY_RECEIVED
    # (declared CHECK state, unreachable under whole-line).
    count_rule = rules[("counts.inventory_count", "status")]
    assert "CANCELLED" in count_rule.allowed
    assert count_rule.extension_states == ("CANCELLED",)
    assert "CANCELLED" in count_rule.notes and "extension" in count_rule.notes.lower()
    transit_rule = rules[("inventory_ledger.inventory_in_transit", "status")]
    assert "PARTIALLY_RECEIVED" in transit_rule.allowed
    assert transit_rule.declared_only_states == ("PARTIALLY_RECEIVED",)
    line_rule = rules[("counts.inventory_count_line", "count_status")]
    assert {"RECOUNT_REQUIRED", "APPROVED", "REJECTED"} <= set(line_rule.declared_only_states)
    assert {"RECOUNT_REQUIRED", "APPROVED", "REJECTED"} <= set(line_rule.allowed)
    # The derived TO line state list includes the draft-cancel extension.
    assert "CANCELLED_DRAFT" in p3.TRANSFER_LINE_DERIVED_STATES
    assert set(p3.TRANSFER_LINE_DERIVED_STATES) == {
        "OPEN", "IN_TRANSIT", "RECEIVED_OPEN", "RECEIVED_CLOSED", "SHORT_CLOSED", "CANCELLED_DRAFT",
    }


# --------------------------------------------------------------------------- C-14 expected FKs
def test_expected_fk_specs_include_migration_appendix_and_head_migration_additions() -> None:
    specs = p3.expected_fk_specs()
    assert len(specs) >= 100
    by_key = {(spec["child"], spec["name"]): spec for spec in specs}
    assert len(by_key) == len(specs)

    model = json.loads((ROOT / "inventory-data-model" / "inventory-data-model.json").read_text(encoding="utf-8"))
    migration_fks = model["foreign_key_appendix"]["migration_only_fks"]
    assert len(migration_fks) == 43
    for row in migration_fks:
        assert (row["child_table"], row["name"]) in by_key
        local = [column for column in row["child_columns"] if column != "tenant_id"]
        assert by_key[(row["child_table"], row["name"])]["column"] == local[0]
        assert by_key[(row["child_table"], row["name"])]["target"] == row["target_table"]

    assert by_key[("inventory_ledger.inventory_in_transit", "fk_inventory_in_transit_holder_location_id")]["column"] == "holder_location_id"
    assert ("inventory_ledger.transfer_order_stage_link", "fk_to_stage_order") in by_key
    assert ("inventory_ledger.import_batch_row", "fk_import_batch_row_inventory_transaction_id") in by_key
    assert ("inventory_ledger.inventory_transaction_detail", "fk_detail_line") in by_key
    assert ("inventory_ledger.inventory_transaction_line", "fk_line_status") in by_key
    assert ("inventory_ledger.inventory_transaction_line", "fk_line_uom") in by_key

    # C-16 partition parents are all six partitioned parents (P4-4a / 0043).
    parents = {parent.relation for parent in p3.PARTITION_PARENTS}
    assert parents == {
        "costing.cost_ledger_entry",
        "costing.cost_layer_consumption",
        "traceability.serial_number_history",
        "platform.audit_event",
        "platform.outbox_event",
        "replenishment.demand_history",
    }
    assert sum(parent.min_months for parent in p3.PARTITION_PARENTS) + len(p3.PARTITION_PARENTS) == 92
    fixed = {parent.relation for parent in p3.PARTITION_PARENTS if parent.window_policy == "fixed_minimum"}
    anchored = {parent.relation for parent in p3.PARTITION_PARENTS if parent.window_policy == "anchored_minimum"}
    assert fixed == {
        "costing.cost_ledger_entry",
        "costing.cost_layer_consumption",
        "replenishment.demand_history",
    }
    assert anchored == {
        "traceability.serial_number_history",
        "platform.audit_event",
        "platform.outbox_event",
    }


def test_partition_bound_parser_handles_date_timestamp_and_default() -> None:
    assert p3._parse_partition_bound("FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')") == ((2026, 1), (2026, 2))
    assert p3._parse_partition_bound(
        "FOR VALUES FROM ('2026-12-01 00:00:00+00') TO ('2027-01-01 00:00:00+00')"
    ) == ((2026, 12), (2027, 1))
    assert p3._parse_partition_bound("DEFAULT") is None
    assert p3._next_month((2026, 12)) == (2027, 1)

    assert p3._jsonable(Decimal("9.000000000000")) == "9"
    assert p3._jsonable(Decimal("0")) == "0"
    assert p3._jsonable(Decimal("-30.500")) == "-30.5"


# --------------------------------------------------------------------------- C-10 underwater exception
def test_c10_layer_projection_documents_underwater_exception_and_metrics() -> None:
    """Review 19 M2: C-10 layer rule allows a negative layer-method position only at layers 0/0."""
    spec = p3.CHECK_BY_ID["C-10"]
    rule = spec.rule
    assert "qty_on_hand >= 0" in rule
    assert "qty_on_hand < 0" in rule
    assert "underwater negative position" in rule.lower()
    assert "0 qty and 0 value" in rule
    assert "no open layers" in rule.lower()

    note = p3.C10_LAYER_PROJECTION_NOTE
    assert "FIFO/LIFO/SPECIFIC/LOT" in note
    assert "qty_on_hand >= 0" in note
    assert "qty_on_hand < 0" in note
    assert "underwater negative position" in note.lower()
    assert "not equated to layer sums" in note
    assert "DM-COST-02" in note
    for metric in (
        "underwater_layer_method_item_costs",
        "underwater_layer_mismatches",
        "layer_sum_mismatches",
        "nonlayer_open_layers",
    ):
        assert metric in note

    # The counts and the sample predicate both apply the sign-dependent rule, and the existing
    # metric keys stay wired alongside the additive underwater metrics.
    source = inspect.getsource(p3.check_c10)
    assert source.count("'FIFO', 'LIFO', 'SPECIFIC', 'LOT'") >= 6
    assert source.count("COALESCE(ls.layer_qty, 0) IS DISTINCT FROM 0") >= 4
    assert source.count("COALESCE(ls.layer_value, 0) IS DISTINCT FROM 0") >= 4
    for token in (
        '"underwater_layer_method_item_costs"',
        '"underwater_layer_mismatches"',
        '"layer_sum_mismatches"',
        '"nonlayer_open_layers"',
        '"item_costs_checked"',
        "C10_LAYER_PROJECTION_NOTE",
    ):
        assert token in source


# --------------------------------------------------------------------------- report / human output
def _result(
    *,
    cid: str,
    title: str,
    kind: str,
    status: str,
    violations: int = 0,
    findings: int = 0,
    components: list[dict] | None = None,
) -> dict:
    return {
        "id": cid,
        "title": title,
        "kind": kind,
        "status": status,
        "rule": "rule",
        "authority": "authority",
        "violations": violations,
        "findings": findings,
        "components": components or [],
        "notes": "",
    }


def _report(results: list[dict]) -> dict:
    return p3.build_report(
        results,
        label="unit",
        dsn_redacted="postgresql://u:***@localhost:5432/db",
        database={"database": "db", "server_version": "17"},
        read_only={"enforced": True, "observed_transaction_read_only": "on", "writes_issued": False},
        filters={"checks": [item["id"] for item in results], "tenant": None},
    )


def test_report_summary_exit_code_and_human_format() -> None:
    passing = _result(
        cid="C-04",
        title="Bin conservation",
        kind="gate",
        status="PASS",
        components=[{"name": "bin_vs_detail", "gating": True, "violations": 0, "metrics": {}, "samples": []}],
    )
    report_only = _result(
        cid="C-02b",
        title="Detail value",
        kind="report-only",
        status="REPORT",
        violations=0,
        findings=2,
        components=[
            {
                "name": "detail_value_projection",
                "gating": False,
                "violations": 2,
                "metrics": {},
                "samples": [{"line_id": "abc", "value_base": "50", "detail_value": "0"}],
            }
        ],
    )
    report = _report([passing, report_only])
    assert report["summary"]["gates"] == 1
    assert report["summary"]["gates_passed"] == 1
    assert report["summary"]["gates_failed"] == 0
    assert report["summary"]["gate_failures"] == []
    assert report["summary"]["report_only"] == 1
    assert report["summary"]["report_only_findings"] == 2
    assert report["summary"]["all_selected_gates_pass"] is True
    assert p3.report_exit_code(report) == 0

    human = p3.format_human(report)
    assert "[PASS] C-04 Bin conservation" in human
    assert "[REPORT] C-02b Detail value" in human
    assert "NOT a gate" in human
    assert "overall PASS" in human
    # C-08 was wired after 0039 landed, so the not_evaluated list is empty and no "not evaluated"
    # line is rendered; the check list itself still enumerates exactly what ran.
    assert "Not evaluated by this runner:" not in human

    failing = _result(
        cid="C-17",
        title="Legal state",
        kind="gate",
        status="FAIL",
        violations=3,
        findings=3,
        components=[
            {
                "name": "derived_state:inventory_ledger.transfer_order_line",
                "gating": True,
                "violations": 3,
                "metrics": {},
                "samples": [{"line_id": "bad-line", "is_closed": True}],
            }
        ],
    )
    failing_report = _report([failing, report_only])
    assert failing_report["summary"]["gate_failures"] == ["C-17"]
    assert failing_report["summary"]["all_selected_gates_pass"] is False
    assert p3.report_exit_code(failing_report) == 1
    failed_human = p3.format_human(failing_report)
    assert "[FAIL] C-17 Legal state" in failed_human
    assert "derived_state:inventory_ledger.transfer_order_line=3" in failed_human
    assert "bad-line" in failed_human
    assert "Failed gates: C-17" in failed_human
    assert "overall FAIL" in failed_human
