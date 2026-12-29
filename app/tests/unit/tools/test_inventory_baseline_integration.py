"""Optional database integration test for tools/inventory_baseline.py.

Marked ``integration`` and skipped unless ``INVENTORY_BASELINE_TEST_DSN`` points at a
disposable, migrated PostgreSQL database. Never point this at production: the test only
runs the read-only baseline CLI, but it is intended for a throwaway DB.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "inventory_baseline.py"
DSN_ENV = "INVENTORY_BASELINE_TEST_DSN"


@pytest.mark.integration
def test_baseline_cli_against_migrated_database(tmp_path: Path) -> None:
    dsn = os.environ.get(DSN_ENV)
    if not dsn:
        pytest.skip(f"{DSN_ENV} not set; skipping disposable-database integration test")

    output = tmp_path / "audit.integration.json"
    env = {**os.environ, "DATABASE_URL": dsn}
    env.pop("ALEMBIC_DATABASE_URL", None)
    proc = subprocess.run(
        [
            sys.executable,
            str(TOOL),
            "--output",
            str(output),
            "--label",
            "integration-test",
            "--no-row-counts",
            "--pretty",
            "--quiet",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    report = json.loads(output.read_text(encoding="utf-8"))

    assert report["report_schema"] == "inventory-phase0-baseline/1"
    assert report["observational_only"] is True
    assert report["label"] == "integration-test"
    assert report["read_only"]["enforced"] is True
    assert report["read_only"]["observed_transaction_read_only"] == "on"
    assert report["read_only"]["observed_default_transaction_read_only"] == "on"
    assert report["read_only"]["writes_issued"] is False
    assert report["database"]["database"]
    assert report["database"]["server_version_num"] >= 140000
    assert "password" not in report["database"]["dsn_redacted"].lower()
    assert "***@" in report["database"]["dsn_redacted"] or report["database"]["dsn_redacted"].endswith(
        report["database"]["database"]
    )

    assert report["alembic_version"]["installed"], "expected a migrated database with alembic_version"
    assert report["model_expected"]["loaded"] is True
    diffs = report["expected_vs_installed"]
    assert diffs["core_tables"]["status"] == "match"
    assert diffs["core_tables"]["installed_core_tables"] == 86
    assert diffs["core_partitions"]["expected_total"] == 57
    assert diffs["migration_only_fks"]["status"] == "match"
    assert diffs["migration_only_fks"]["installed_matched"] == 43
    assert diffs["fk_totals"]["status"] == "match"
    assert diffs["fk_totals"]["installed"] == 300

    probes = report["probes"]
    assert probes["summary"]["total"] == len(report["probes"]["items"])
    assert probes["summary"]["error"] == 0, [row for row in probes["items"] if row["status"] == "error"]
    assert all(row["status"] in {"ok", "unavailable"} for row in probes["items"])
    statuses = {row["id"]: row["status"] for row in probes["items"]}
    # Phase 2 slice 3 adds snapshot uom_id + qty_class, so both probes are executable at head;
    # a fresh database has no snapshots, so each legitimately reports zero rows.
    assert statuses["CNT-01"] == "ok"
    assert statuses["CNT-02"] == "ok"
    assert statuses["CNT-03"] == "ok"
    assert statuses["CNT-04"] == "ok"
    counts = {row["id"]: row["count"] for row in report["probes"]["items"]}
    assert counts["CNT-01"] == 0
    assert counts["CNT-02"] == 0
    assert counts["CNT-03"] == 0
    assert counts["CNT-04"] == 0

    assert report["installed"]["summary"]["row_counts_enabled"] is False
    assert all(row["row_count"] is None for row in report["installed"]["tables"])
    assert all(row["row_count_status"] == "skipped" for row in report["installed"]["tables"])
    assert report["installed"]["summary"]["core_tables"] == 86
    assert report["installed"]["constraints"]["summary"]["local_foreign_keys"] == 300
    assert report["installed"]["rls"]["summary"]["core_parents_without_rls"] == 0
