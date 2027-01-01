"""Static integration checks for the 0046_outbox_relay -> 0047_vendor_credit_location chain.

Shared migration manifests/oracle/FK metadata are owned by migration-integrator. Behavioural tests
for the two revisions themselves live in ``test_0046_outbox_relay.py`` and
``test_0047_vendor_credit_location.py``; this module only pins the shared chain/head/metadata
integration (no database required).
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
VERSIONS = REPO_ROOT / "app" / "migrations" / "versions"
REV_0045 = "0045_defaults_approval_rounds"
REV_0046 = "0046_outbox_relay"
REV_0047 = "0047_vendor_credit_location"
REV_0048 = "0048_attribute_libraries"
REV_0049 = "0049_supplier_integrations"
HEAD = "0050_carrier_tracking"


def test_0046_0047_revision_files_and_chain_order() -> None:
    from app.migrations import chain_guard

    r46, d46 = chain_guard.read_revision_file(VERSIONS / f"{REV_0046}.py")
    r47, d47 = chain_guard.read_revision_file(VERSIONS / f"{REV_0047}.py")
    assert (r46, d46) == (REV_0046, REV_0045)
    assert (r47, d47) == (REV_0047, REV_0046)
    assert len(REV_0046) <= 32 and len(REV_0047) <= 32

    result = chain_guard.run_guard(
        chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST, require_complete=True
    )
    assert result.ok, result.errors
    assert len(result.revisions) == 50
    assert result.revisions[-6:] == [REV_0045, REV_0046, REV_0047, REV_0048, REV_0049, HEAD]


def test_0046_0047_registered_in_feature_sets_and_parallel_plan() -> None:
    feature_sets = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    by_id = {fs["id"]: fs for fs in feature_sets["feature_sets"]}
    assert f"alembic:{REV_0046}" in by_id["FS-00"]["migrations"]
    assert f"alembic:{REV_0047}" in by_id["FS-08"]["migrations"]
    assert f"alembic:{REV_0049}" in by_id["FS-08"]["migrations"]
    assert f"alembic:{HEAD}" in by_id["FS-08"]["migrations"]
    assert f"alembic:{REV_0048}" in by_id["FS-09"]["migrations"]

    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    tasks = {task["id"]: task for task in parallel["tasks"]}
    assert REV_0046 in tasks["PAR-00"]["migration_revisions"]
    assert REV_0047 in tasks["PAR-08"]["migration_revisions"]
    assert REV_0049 in tasks["PAR-08"]["migration_revisions"]
    assert HEAD in tasks["PAR-08"]["migration_revisions"]
    assert REV_0048 in tasks["PAR-09"]["migration_revisions"]


def test_0046_0047_data_model_rows_and_oracle_metadata_heads() -> None:
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M30 | `{REV_0046}` | FS-00 |" in data_model
    assert f"| M31 | `{REV_0047}` | FS-08 |" in data_model
    assert f"| M32 | `{REV_0048}` | FS-09 |" in data_model
    assert f"| M33 | `{REV_0049}` | FS-08 |" in data_model
    assert f"| M34 | `{HEAD}` | FS-08 |" in data_model

    oracle_text = (REPO_ROOT / "tools" / "phase2_oracle.py").read_text(encoding="utf-8")
    assert f'EXPECTED_HEAD = "{HEAD}"' in oracle_text

    catalog = json.loads(
        (REPO_ROOT / "inventory-data-model" / "phase2" / "expected-head-catalog.json").read_text(encoding="utf-8")
    )
    assert catalog["head"] == HEAD
    # 0050 adds a tenant-private tracking table and two FKs beyond 0049.
    assert len(catalog["tables"]) == 296
    assert f"| **Base tables total** | | **{len(catalog['tables'])}** | |" in data_model
    assert len(catalog["fks"]) == 886
    vendor_credit_fk = [
        fk
        for fk in catalog["fks"]
        if fk["child"] == "procurement.vendor_credit_line" and fk["name"] == "fk_location_location_id"
    ]
    assert vendor_credit_fk == [
        {
            "child": "procurement.vendor_credit_line",
            "columns": ["tenant_id", "location_id"],
            "name": "fk_location_location_id",
            "on_delete": "NO ACTION",
            "target": "traceability.location",
            "target_columns": ["tenant_id", "id"],
        }
    ]
    vendor_credit = next(row for row in catalog["tables"] if row["name"] == "procurement.vendor_credit_line")
    assert "location_id" in vendor_credit["columns"]

    fk_edges = json.loads(
        (REPO_ROOT / "inventory-data-model" / "verification" / "fk_edges.json").read_text(encoding="utf-8")
    )
    meta = fk_edges["meta"]
    assert meta["oracle_head"] == HEAD
    # 0047's FK is on a non-core (procurement) table, so the 86-core-table appendix counts stay put.
    assert meta["core_table_count"] == 86
    assert meta["installed_fk_total_expected"] == 300
    assert meta["metadata_fk_total_all_targets"] == 257
    assert meta["migration_only_fk_total"] == 43
    assert meta["name_drifted_metadata_fk_count"] == 0

    inventory_doc = (REPO_ROOT / "inventory-data-model" / "INVENTORY-DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"head `{HEAD}` (50 revisions" in inventory_doc
