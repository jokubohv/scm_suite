"""No-DB unit tests for tools/provenance_checks.py (Phase 4 P4-3b provenance gate).

The database-backed positive/negative fixture tests live in
``app/tests/integration/provenance/test_provenance_gate.py``. Keep this module importable without
Postgres.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "provenance_checks.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("provenance_checks_under_test", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pv = _load_tool()

GATE_IDS = ["P-00", "P-01", "P-02", "P-03", "P-04", "P-05", "P-06", "P-07"]
REPORT_IDS = ["R-01", "R-02", "R-03"]


# --------------------------------------------------------------------------- registry / filters
def test_check_registry_has_all_gates_and_report_only_checks() -> None:
    assert [spec.id for spec in pv.CHECK_SPECS] == GATE_IDS + REPORT_IDS
    assert set(pv.CHECK_BY_ID) == set(GATE_IDS + REPORT_IDS) == set(pv.CHECK_FUNCS)
    assert [spec.id for spec in pv.CHECK_SPECS if spec.kind == "gate"] == GATE_IDS
    assert [spec.id for spec in pv.CHECK_SPECS if spec.kind == "report-only"] == REPORT_IDS
    assert all(spec.title and spec.rule and spec.authority for spec in pv.CHECK_SPECS)


def test_check_id_normalisation_and_selection() -> None:
    assert pv._normalise_check_id("p1") == "P-01"
    assert pv._normalise_check_id("P-4") == "P-04"
    assert pv._normalise_check_id("r-2") == "R-02"
    with pytest.raises(ValueError):
        pv._normalise_check_id("X-01")
    assert pv.select_check_ids(["p1,p4"], None, None) == ["P-01", "P-04"]
    assert pv.select_check_ids(None, ["R-02"], "report-only") == ["R-01", "R-03"]
    assert pv.select_check_ids(None, None, "gate") == GATE_IDS
    assert pv.select_check_ids(None, ["p2"], None) == ["P-00", "P-01", "P-03", "P-04", "P-05", "P-06", "P-07", "R-01", "R-02", "R-03"]
    with pytest.raises(ValueError):
        pv.select_check_ids(["Z-99"], None, None)


def test_registry_vocabulary_is_the_35_code_seed() -> None:
    expected = pv.EXPECTED_SOURCE_DOCUMENT_TYPES
    assert len(expected) == 35
    assert "quality.inspection" in expected  # legacy dotted lower-case code kept exact
    assert {"WMS_INVENTORY_CREATE", "WMS_PUTAWAY_TASK", "WMS_PICK_TASK", "WMS_SHIPMENT",
            "WMS_REPLENISHMENT_TASK", "WMS_STATUS_CHANGE_TASK"} <= expected
    assert {"ASSEMBLY_BUILD", "ASSEMBLY_UNBUILD", "WIP_TRANSACTION"} <= expected
    assert {"COST_REVALUATION_REVERSAL", "COGS_ADJUSTMENT_REVERSAL", "LANDED_COST_REVERSAL"} <= expected
    assert {"SALES_ORDER", "PURCHASE_ORDER", "STANDALONE"} <= expected  # boundary/event labels
    assert "IMPORT" not in expected and "STANDARD" not in expected  # not source_doc_type codes
    # Registry seed must be unique strings that satisfy the published code pattern.
    assert all(isinstance(code, str) and pv.SOURCE_DOCUMENT_CODE_PATTERN.match(code) for code in expected)
    assert expected.isdisjoint(pv.KNOWN_PLATFORM_ENTITY_TYPES)  # first-class codes vs platform entities


def test_cutover_default_and_override_parsing() -> None:
    assert pv.DEFAULT_LEGACY_BEFORE == "2026-12-27T00:00:00+00:00"
    parsed = pv._parse_legacy_before(None)
    assert parsed.isoformat() == "2026-12-27T00:00:00+00:00"
    assert pv._parse_legacy_before("2026-12-28T05:00:00Z").isoformat() == "2026-12-28T05:00:00+00:00"
    assert pv._parse_legacy_before("2026-12-28T05:00:00").isoformat() == "2026-12-28T05:00:00+00:00"
    with pytest.raises(pv.ToolError):
        pv._parse_legacy_before("not-a-timestamp")


# --------------------------------------------------------------------------- SQL guard / helpers
def test_read_only_sql_guard_accepts_gate_sql_and_rejects_writes() -> None:
    assert pv.assert_read_only_sql("SELECT 1").startswith("SELECT")
    cte = pv._LEDGER_ISSUE_CTE + " SELECT reason, count(*) FROM issues GROUP BY reason"
    assert pv.assert_read_only_sql(cte).startswith("WITH")
    orphan_sql = (
        "SELECT count(*) FROM platform.document_link l WHERE l.created_at >= $2 AND "
        + pv.orphan_predicate()
    )
    assert pv.assert_read_only_sql(orphan_sql).startswith("SELECT")
    for bad in (
        "DELETE FROM platform.document_link",
        "UPDATE platform.document_link SET link_type = 'X'",
        "INSERT INTO platform.document_link (id) VALUES (1)",
        "SELECT 1; SELECT 2",
        "WITH x AS (SELECT 1) DELETE FROM platform.document_link",
        "VACUUM",
    ):
        with pytest.raises(ValueError):
            pv.assert_read_only_sql(bad)


def test_orphan_predicate_maps_known_transaction_and_boundary_families() -> None:
    predicate = pv.orphan_predicate()
    for table in (
        "inventory_ledger.inventory_transaction",
        "counts.inventory_count",
        "quality.inspection",
        "procurement.vendor_bill",
        "procurement.item_receipt",
        "item_master.item",
        "pricing.coupon",
        "pricing.price_update",
        "pricing.item_price",
        "platform.approval_request",
        "platform.attachment_metadata",
        "costing.landed_cost",
        "costing.cost_variance",
    ):
        assert table in predicate
    assert "l.link_type NOT IN ('LEDGER_SOURCE','LEDGER_REVERSAL')" in predicate
    assert "l.to_type = 'inventory.transaction'" in predicate  # legacy quality target retained
    with pytest.raises(pv.ToolError):
        pv._not_exists("bad table;drop", "to_id")
    with pytest.raises(pv.ToolError):
        pv._not_exists("platform.document_link", "id")


def test_dsn_normalisation_and_redaction() -> None:
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://", "postgres+asyncpg://", "postgres://"):
        assert pv.normalise_dsn(f"{prefix}u:p@h:5432/db") == "postgresql://u:p@h:5432/db"
    redacted = pv.redact_dsn("postgresql://u:s3cret@h:5432/db")
    assert "s3cret" not in redacted and "u:***@h:5432" in redacted


# --------------------------------------------------------------------------- report helpers
def _result(check_id: str, *, kind: str = "gate", violations: int = 0, status: str | None = None) -> dict:
    spec = pv.CHECK_BY_ID[check_id]
    return {
        "id": check_id,
        "title": spec.title,
        "kind": kind,
        "rule": spec.rule,
        "authority": spec.authority,
        "status": status or ("FAIL" if kind == "gate" and violations else "PASS"),
        "violations": violations,
        "metrics": {},
        "samples": [],
        "notes": None,
    }


def test_build_report_gate_pass_fail_and_report_only_semantics() -> None:
    clean = pv.build_report(
        [_result("P-00"), _result("P-01"), _result("R-01", kind="report-only", violations=3)],
        label="unit", dsn_redacted="postgresql://u:***@h/db", database={"database": "db"},
        read_only={"enforced": True}, filters={"legacy_before": pv.DEFAULT_LEGACY_BEFORE},
    )
    assert clean["ok"] is True and clean["summary"]["overall"] == "PASS"
    assert clean["summary"]["gates"] == 2 and clean["summary"]["gates_passed"] == 2
    assert clean["summary"]["report_only_findings"] == 3
    assert pv.report_exit_code(clean) == 0
    assert "PASS" in pv.format_human(clean)

    failing = pv.build_report(
        [_result("P-01", violations=2, status="FAIL"), _result("R-03", kind="report-only", violations=1)],
        label="unit", dsn_redacted="postgresql://u:***@h/db", database={"database": "db"},
        read_only={"enforced": True}, filters={"legacy_before": pv.DEFAULT_LEGACY_BEFORE},
    )
    assert failing["ok"] is False and failing["summary"]["overall"] == "FAIL"
    assert failing["summary"]["gate_failures"] == ["P-01"]
    assert failing["summary"]["gate_violations"] == 2
    assert pv.report_exit_code(failing) == 1
    human = pv.format_human(failing)
    assert "FAIL" in human and "Failed gates: P-01" in human


def test_cli_list_and_invalid_arguments(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert pv.main(["--list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in listed] == GATE_IDS + REPORT_IDS
    assert pv.main(["--list"]) == 0
    text = capsys.readouterr().out
    assert "P-00" in text and "R-03" in text
    assert pv.main(["--checks", "Z-99", "--dsn", "postgresql://u:p@localhost/db"]) == 2
    assert "unknown check id" in capsys.readouterr().err
    assert pv.main(["--legacy-before", "nope", "--dsn", "postgresql://u:p@localhost/db"]) == 2
    assert "legacy-before" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc_info:
        pv.main(["--sample-limit", "101", "--dsn", "postgresql://u:p@localhost/db"])
    assert exc_info.value.code == 2
    assert "--sample-limit must be between 0 and 100" in capsys.readouterr().err
