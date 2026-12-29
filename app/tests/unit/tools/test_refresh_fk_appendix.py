"""Unit tests for tools/refresh_fk_appendix.py (full 0037/0038 FK appendix refresh)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[4]
MODULE_PATH = ROOT / "tools" / "refresh_fk_appendix.py"
FK_EDGES = ROOT / "inventory-data-model" / "verification" / "fk_edges.json"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("refresh_fk_appendix_under_test", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _load_tool()


def test_fk_appendix_is_current_and_covers_post_phase2_metadata_fks() -> None:
    expected = tool.build_appendix()
    committed = json.loads(FK_EDGES.read_text(encoding="utf-8"))
    assert committed == expected, "fk_edges.json is stale; run tools/refresh_fk_appendix.py"
    meta = committed["meta"]
    assert meta["oracle_head"] == "0045_defaults_approval_rounds"
    assert meta["migration_only_fk_total"] == 43
    assert meta["metadata_fk_total_all_targets"] == 257
    assert meta["installed_fk_total_expected"] == 300
    assert meta["core_table_count"] == 86
    assert meta["name_drifted_metadata_fk_count"] == 0
    counts = meta["counts"]
    assert counts == {
        "migration_only_fk_count": 43,
        "cross_entity_edges": 151,
        "cross_entity_metadata_edges": 116,
        "cross_entity_migration_edges": 35,
        "distinct_entity_pairs": 135,
    }
    # Beyond the frozen 112-edge Phase 2 appendix: 39 metadata edges from 0035/0037/0038.
    old_edges = {
        (e["child_table"], e["constraint"])
        for e in committed["cross_entity_edges"]
        if e["source"] == "migration"
    }
    assert len(old_edges) == 35
    new_metadata_edges = {
        (e["child_table"], e["constraint"])
        for e in committed["cross_entity_edges"]
        if e["source"] == "metadata"
    }
    assert len(new_metadata_edges) == 116
    assert ("inventory_ledger.transfer_order_stage_link", "fk_transfer_order_stage_link_inventory_transaction_id") in new_metadata_edges
    assert ("inventory_ledger.import_batch_row", "fk_import_batch_row_inventory_transaction_id") in new_metadata_edges
    assert ("counts.inventory_count_snapshot", "fk_uom_uom_id") in new_metadata_edges
    assert ("inventory_ledger.inventory_balance", "fk_inventory_balance_item_id") in new_metadata_edges
    assert committed["name_drifted_metadata_fks"] == []


def test_fk_appendix_edges_are_well_formed() -> None:
    committed = json.loads(FK_EDGES.read_text(encoding="utf-8"))
    edges = committed["cross_entity_edges"]
    assert len({(e["child_entity"], e["parent_entity"]) for e in edges}) == 135
    for edge in edges:
        assert edge["child_entity"] != edge["parent_entity"], edge
        assert edge["source"] in {"metadata", "migration"}, edge
        assert edge["child_columns"] and edge["target_columns"], edge
        assert edge["source_ref"], edge
    assert committed["name_drifted_metadata_fks"] == []
    migration = committed["migration_only_fks"]
    assert len(migration) == 43
    assert all(row["source"] == "migration" for row in migration)


def test_metadata_fk_names_match_installed_ddl_and_pin_r31_alignment() -> None:
    """R-31: all 257 metadata FK names match the installed 0043 DDL names (no rename migration)."""
    meta_fks = tool._metadata_fks()
    core = tool._load_model_helpers().load_core_tables()
    oracle = json.loads(tool.ORACLE.read_text(encoding="utf-8"))
    installed = {(fk["child"], fk["name"]) for fk in oracle["fks"] if fk["child"] in core}
    assert sorted(set(meta_fks) - installed) == []
    pinned = {
        ("inventory_ledger.inventory_balance", "inventory_balance_tenant_id_fkey"),
        ("inventory_ledger.inventory_balance_bin", "inventory_balance_bin_tenant_id_fkey"),
        ("inventory_ledger.inventory_balance_lot", "inventory_balance_lot_tenant_id_fkey"),
        (
            "consigned.consignment_ownership_transfer_line",
            "fk_consignment_ownership_transfer_consignment_ownership_transfe",
        ),
    }
    assert pinned <= set(meta_fks)
