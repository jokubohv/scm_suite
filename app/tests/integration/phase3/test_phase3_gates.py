"""Phase 3 gate-runner fixture tests on a disposable, freshly upgraded PostgreSQL database.

Clean fixture: every gate (C-01, C-02a, C-02b, C-03, C-04, C-05, C-06, C-07, C-08, C-09,
C-10, C-11, C-12, C-13, C-14, C-15, C-16, C-17, C-18, C-19, C-20, C-21) PASSES; dedicated costing
and WIP fixtures exercise C-10/C-19/C-20/C-21 with non-vacuous rows. Targeted corruptions: bin
mismatch (C-04), lot mismatch (C-05), illegal state (C-17), serial projection (C-08), allocation
(C-07), C-15 identity, C-18 stage links, C-20 period bounds, C-21 versions/events, canonical
group-average cost corruption (C-10; P4-1/0041 removed the mirror, so the probe corrupts the
canonical ``item_cost`` group row) and one deliberate corruption per other gate are detected (FAIL,
exit 1). Known report-only shapes (C-02b
legacy zeros, lot-master expiry source, unbinned remainder, null document numbers) never gate;
C-06 over-commit is a gate (allowed only with a backordered commitment; over-commit requires
qty_committed > 0); 0040 retired the lot qty_committed/expiry columns and owns the balance value
projection (W1).

The module creates and drops its own throwaway database; never point it at production.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.tests.integration.phase3._helpers import (
    _detail,
    _insert,
    _insert_txn,
    _line,
    run_tool,
    seed_clean_fixture,
    seed_costing_fixture,
    seed_wip_fixture,
)

pytestmark = pytest.mark.integration


# --------------------------------------------------------------------------- helpers
def _run_json(dsn: str, tenant: uuid.UUID, *args: str) -> tuple[int, dict[str, Any], str]:
    proc = run_tool(dsn, "--json", "--tenant", str(tenant), *args)
    assert proc.returncode in (0, 1), f"tool crashed rc={proc.returncode}: stderr={proc.stderr!r} stdout={proc.stdout[:500]!r}"
    report = json.loads(proc.stdout)
    return proc.returncode, report, proc.stderr


def _run_single(dsn: str, tenant: uuid.UUID, check_id: str) -> tuple[int, dict[str, Any]]:
    code, report, _stderr = _run_json(dsn, tenant, "--checks", check_id)
    checks = report["checks"]
    assert len(checks) == 1 and checks[0]["id"] == check_id
    return code, checks[0]


def _component(check: dict[str, Any], name: str) -> dict[str, Any]:
    for component in check["components"]:
        if component["name"] == name:
            return component
    raise AssertionError(f"component {name!r} not found in {[c['name'] for c in check['components']]}")


# --------------------------------------------------------------------------- clean fixture
async def test_clean_fixture_all_gates_pass(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, report, _stderr = _run_json(phase3_db, tenant)

    assert code == 0
    summary = report["summary"]
    assert report["report_schema"] == "inventory-phase3-gates/1"
    assert summary["selected"] == 22
    assert summary["gates"] == 22
    assert summary["gates_passed"] == 22
    assert summary["gates_failed"] == 0
    assert summary["gate_failures"] == []
    assert summary["gate_violations"] == 0
    assert summary["report_only"] == 0
    assert summary["all_selected_gates_pass"] is True
    assert summary["report_only_findings"] == 0

    assert report["read_only"]["enforced"] is True
    assert report["read_only"]["observed_transaction_read_only"] == "on"
    assert report["read_only"]["writes_issued"] is False
    assert report["filters"]["tenant"] == str(tenant)
    not_evaluated = {item["id"] for item in report["not_evaluated"]}
    assert not_evaluated == set()
    assert not_evaluated.isdisjoint({check["id"] for check in report["checks"]})

    by_id = {check["id"]: check for check in report["checks"]}
    assert set(by_id) == {
        "C-01", "C-02a", "C-02b", "C-03", "C-04", "C-05", "C-06", "C-07", "C-08", "C-09",
        "C-10", "C-11", "C-12", "C-13", "C-14", "C-15", "C-16", "C-17", "C-18", "C-19", "C-20", "C-21",
    }
    for cid, check in by_id.items():
        assert check["kind"] == "gate", cid
        assert check["status"] == "PASS", (cid, check["components"])
        assert check["violations"] == 0, cid

    # C-02b is now a gate for new rows: fixture details are allocated, no legacy exception rows.
    c02b_new = _component(by_id["C-02b"], "new_row_detail_value_allocation")
    c02b_legacy = _component(by_id["C-02b"], "legacy_zero_detail_exception")
    assert c02b_new["gating"] is True and c02b_new["violations"] == 0
    assert c02b_legacy["gating"] is False and c02b_legacy["violations"] == 0
    assert c02b_new["metrics"]["legacy_cutoff"]

    # C-04: in-transit binned detail is excluded (no false positive), unbinned remainder is report-only.
    c04_bin = _component(by_id["C-04"], "bin_vs_detail")
    c04_unbinned = _component(by_id["C-04"], "unbinned_remainder")
    assert c04_bin["violations"] == 0
    assert c04_bin["metrics"]["in_transit_binned_details_excluded"] >= 1
    assert c04_unbinned["gating"] is False and c04_unbinned["violations"] == 0

    # C-05: lot projection includes IN_TRANSIT + serial-grain balances; expiry is read from the
    # lot master (0040 retired the lot qty_committed/expiry_date columns).
    c05_expiry = _component(by_id["C-05"], "lot_master_expiry_source")
    assert c05_expiry["gating"] is False
    assert c05_expiry["metrics"]["in_transit_lot_balance_rows"] == 1
    assert c05_expiry["metrics"]["serial_lot_balance_rows"] == 1
    assert c05_expiry["metrics"]["lot_rows"] == 1
    assert c05_expiry["metrics"]["lot_rows_with_master_expiry"] == 1
    assert "lot_unowned_columns" not in {c["name"] for c in by_id["C-05"]["components"]}

    # C-06: backordered COMPLETE-mode commitment is allowed; over-commit without a backorder is gated.
    c06_policy = _component(by_id["C-06"], "policy_over_commitment")
    assert c06_policy["gating"] is True
    assert c06_policy["metrics"]["over_committed_positions"] == 1
    assert c06_policy["metrics"]["over_committed_with_backorder"] == 1
    assert c06_policy["metrics"]["over_committed_without_backorder"] == 0
    assert c06_policy["violations"] == 0

    # C-07: allocation writer rows are actually exercised (not a zero-row vacuous pass).
    c07_alloc = _component(by_id["C-07"], "allocation_bounds_and_backorder")
    assert c07_alloc["violations"] == 0
    assert c07_alloc["metrics"]["commitments_checked"] == 4
    assert c07_alloc["metrics"]["allocation_rows"] == 3
    assert c07_alloc["metrics"]["active_allocation_rows"] == 2
    assert c07_alloc["metrics"]["active_allocated_qty"] == "6"
    assert _component(by_id["C-07"], "active_serial_allocation_uniqueness")["violations"] == 0

    # C-08: the clean fixture's in-scope serial (latest RECEIVED at loc1/bin2/status) reconciles.
    c08 = _component(by_id["C-08"], "serial_projection")
    assert c08["violations"] == 0
    assert c08["metrics"]["scope_count"] == 1
    assert c08["metrics"]["issue_kinds"] == 0

    # C-09: DAP in-transit fixture reconciles through projection, holder, ledger and T-10 legs.
    c09_proj = _component(by_id["C-09"], "projection_vs_to_line")
    assert c09_proj["violations"] == 0 and c09_proj["metrics"]["qty_vs_line_mismatches"] == 0
    c09_ledger = _component(by_id["C-09"], "ledger_transit_vs_projection")
    assert c09_ledger["violations"] == 0
    assert _component(by_id["C-09"], "t10_t11_ledger_legs")["violations"] == 0

    # C-10 (W1): the derived balance value projection equals detail truth on the clean fixture.
    c10_balance_value = _component(by_id["C-10"], "balance_value_projection")
    assert c10_balance_value["violations"] == 0
    assert c10_balance_value["metrics"]["mismatched_value_rows"] == 0
    assert c10_balance_value["metrics"]["missing_value_rows"] == 0

    # C-11/C-12 linked documents resolve; partial unique indexes installed.
    assert _component(by_id["C-11"], "duplicate_posted_links")["violations"] == 0
    assert _component(by_id["C-11"], "partial_unique_link_indexes")["metrics"]["present_indexes"] == 9
    assert _component(by_id["C-12"], "posted_rows_real_txn_links")["violations"] == 0
    assert _component(by_id["C-12"], "import_batch_invariants")["violations"] == 0

    # C-13: zero-variance POSTED count with NULL txn is reported as legal, not flagged.
    c13_policy = _component(by_id["C-13"], "null_txn_zero_variance_policy")
    assert c13_policy["violations"] == 0
    assert c13_policy["metrics"]["zero_variance_null_txn"] == 1
    assert c13_policy["metrics"]["nonzero_variance_null_txn"] == 0
    assert _component(by_id["C-13"], "approved_variance_vs_t20_t23")["violations"] == 0

    # C-14/C-16: expected FKs installed+validated, 92 minimum partitions across 6 parents, no DEFAULT rows.
    assert _component(by_id["C-14"], "expected_fks_installed_validated")["metrics"]["missing_fks"] == 0
    assert _component(by_id["C-14"], "expected_fks_installed_validated")["metrics"]["unvalidated_fks"] == 0
    assert _component(by_id["C-14"], "composite_fk_orphans")["violations"] == 0
    assert _component(by_id["C-16"], "rows_outside_partitions")["violations"] == 0
    coverage = _component(by_id["C-16"], "partition_coverage")["metrics"]
    assert coverage["total_partitions_seen"] == 92
    assert coverage["minimum_expected_partitions"] == 92
    assert coverage["parents_checked"] == 6
    assert coverage["serial_window"]["months"] == 6

    # C-15: document-number duplicates and enum sets pass; null/blank doc numbers are report-only.
    c15_dup = _component(by_id["C-15"], "document_number_duplicates")
    assert c15_dup["violations"] == 0 and c15_dup["metrics"]["tables_checked"] >= 10
    c15_nulls = _component(by_id["C-15"], "document_number_nulls_and_blanks")
    assert c15_nulls["gating"] is False
    c15_line = _component(by_id["C-15"], "transaction_line_ownership_qty_class")
    assert c15_line["metrics"]["line_rows"] == 9
    assert c15_line["metrics"]["legacy_intransit_ownership_rows"] == 0
    assert _component(by_id["C-15"], "canonical_ownership_values")["metrics"]["columns_checked"] == 10

    # C-18: one FULFILL stage link resolves to T-10 and matches the line/ledger legs.
    c18_links = _component(by_id["C-18"], "stage_link_resolution")
    assert c18_links["violations"] == 0 and c18_links["metrics"]["links_checked"] == 1
    assert _component(by_id["C-18"], "line_stage_link_requirements")["metrics"]["lines_checked"] == 1
    assert _component(by_id["C-18"], "header_status_vs_lines")["metrics"]["orders_checked"] == 1
    assert _component(by_id["C-18"], "link_ledger_legs")["metrics"]["links_checked"] == 1

    # C-17: extension/declared-only states are allowed; derived TO line state is IN_TRANSIT.
    c17 = by_id["C-17"]
    assert c17["metrics"]["illegal_rows_total"] == 0
    assert "CANCELLED" in c17["metrics"]["extension_states_allowed"]
    assert "PARTIALLY_RECEIVED" in c17["metrics"]["declared_only_states_allowed"]
    derived = _component(c17, "derived_state:inventory_ledger.transfer_order_line")
    assert derived["violations"] == 0
    assert derived["metrics"]["counts_by_state"] == {"IN_TRANSIT": 1}
    assert "CANCELLED_DRAFT" in derived["metrics"]["extension_states_allowed"]

    # C-20: all five fixture transactions reference the AUTO-2028-02 period; flags are clean.
    c20_ledger = _component(by_id["C-20"], "ledger_fiscal_period_consistency")
    assert c20_ledger["metrics"]["transactions_total"] == 5
    assert c20_ledger["metrics"]["auto_period_refs"] == 5
    assert c20_ledger["metrics"]["non_open_period_refs"] == 0
    assert _component(by_id["C-20"], "auto_period_default_calendar_shape")["metrics"]["auto_periods"] == 1
    assert _component(by_id["C-20"], "backdate_and_shift_flag_invariants")["violations"] == 0

    # C-10/C-19/C-21 are exercised with dedicated fixtures below; on the base clean tenant they are
    # structurally clean (no cost / manufacturing / cost-version rows) and pass with zero counts.
    assert _component(by_id["C-10"], "item_cost_vs_cost_ledger_entries")["metrics"]["item_costs_checked"] == 0
    assert _component(by_id["C-21"], "active_cost_version_uniqueness")["metrics"]["versions_checked"] == 0

    # Human output is explicit about PASS and the overall result; no top-level report-only checks remain.
    human = run_tool(phase3_db, "--tenant", str(tenant))
    assert human.returncode == 0, human.stderr
    assert "[PASS] C-04 Bin conservation" in human.stdout
    assert "[PASS] C-02b Detail value" in human.stdout
    assert "[PASS] C-07 Allocations" in human.stdout
    assert "[PASS] C-19 Manufacturing/WIP" in human.stdout
    assert "overall PASS" in human.stdout
    assert "[REPORT]" not in human.stdout


async def test_cli_filters_and_output_file(pg_conn: Any, phase3_db: str, tmp_path: Path) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    out = tmp_path / "phase3-report.json"
    proc = run_tool(
        phase3_db,
        "--json",
        "--tenant",
        str(tenant),
        "--checks",
        "c-4,5,C-17",
        "--output",
        str(out),
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert [check["id"] for check in report["checks"]] == ["C-04", "C-05", "C-17"]
    assert report["summary"]["gates"] == 3
    assert report["summary"]["report_only"] == 0
    assert out.is_file()
    assert json.loads(out.read_text(encoding="utf-8"))["summary"]["gates"] == 3
    # exclude filter
    excluded = run_tool(phase3_db, "--json", "--tenant", str(tenant), "--exclude", "C-16,C-14")
    assert excluded.returncode == 0, excluded.stderr
    excluded_report = json.loads(excluded.stdout)
    assert "C-14" not in {check["id"] for check in excluded_report["checks"]}
    assert "C-16" not in {check["id"] for check in excluded_report["checks"]}


# --------------------------------------------------------------------------- required negatives
async def test_bin_mismatch_detected(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-04")
    assert code == 0 and clean["status"] == "PASS"

    # Deliberate corruption: bin B1 says 4 but ON_HAND bin detail truth is 3.
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_balance_bin SET qty_on_hand = 4 WHERE id = $1",
        ids["bin_row_ids"]["b1"],
    )
    code, check = _run_single(phase3_db, tenant, "C-04")
    assert code == 1
    assert check["status"] == "FAIL"
    assert check["violations"] >= 1
    bin_comp = _component(check, "bin_vs_detail")
    assert bin_comp["violations"] == 1
    assert bin_comp["metrics"]["mismatched_bin_rows"] == 1
    assert bin_comp["samples"], "mismatch sample should show the bad bin row"
    # bins sum (4+4+1=9) still <= balance 9, so only the detail-truth component fails;
    # the unbinned remainder is report-only and must not be the gate reason.
    assert _component(check, "sum_bin_le_balance_on_hand")["violations"] == 0
    unbinned = _component(check, "unbinned_remainder")
    assert unbinned["gating"] is False and unbinned["violations"] >= 1
    assert "NOT a gate" not in _component(check, "bin_vs_detail")["note"]


async def test_lot_mismatch_detected(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-05")
    assert code == 0 and clean["status"] == "PASS"
    # 0040 retired inventory_balance_lot.qty_committed/expiry_date (W1): the gate only owns
    # qty_on_hand; expiry is reported from the lot master.
    component_names = {component["name"] for component in clean["components"]}
    assert "lot_unowned_columns" not in component_names
    assert "lot_master_expiry_source" in component_names

    # Deliberate corruption: lot qty_on_hand 99 vs balance aggregate 13.
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_balance_lot SET qty_on_hand = 99 WHERE id = $1",
        ids["lot_balance_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-05")
    assert code == 1
    assert check["status"] == "FAIL"
    comp = _component(check, "balance_lot_projection")
    assert comp["violations"] == 1
    assert comp["metrics"]["mismatched_lot_rows"] == 1
    assert comp["samples"]


async def test_illegal_state_detected_extension_states_allowed(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-17")
    assert code == 0 and clean["status"] == "PASS"
    assert clean["metrics"]["illegal_rows_total"] == 0

    # Known extension/declared-only states are legal and must NOT be flagged:
    #   counts CANCELLED (internal stale-DRAFT cleanup extension, D-12)
    #   in_transit PARTIALLY_RECEIVED (declared CHECK state, unreachable under whole-line D-04)
    # POSTED counts are immutable, so seed the CANCELLED extension row directly (a cancelled count
    # is never POSTED); the in-transit projection is mutable and can be moved to the declared state.
    await _insert(
        pg_conn,
        "counts.inventory_count",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "count_number": f"CNT-CANCEL-{ids['suffix']}",
            "count_type": "MANUAL",
            "status": "CANCELLED",
            "count_date": date(2028, 2, 20),
        },
    )
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_in_transit SET status = 'PARTIALLY_RECEIVED' WHERE id = $1",
        ids["inventory_in_transit_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-17")
    assert code == 0 and check["status"] == "PASS", _component(check, "state:counts.inventory_count.status")["metrics"]
    assert "CANCELLED" in check["metrics"]["extension_states_allowed"]
    assert "PARTIALLY_RECEIVED" in check["metrics"]["declared_only_states_allowed"]

    # Deliberate illegal derived TO-line state: an in-transit line marked closed. DB CHECKs allow
    # (qty_fulfilled=qty_requested, qty_received=0, qty_closed=0, is_closed=true) but no delivered
    # writer can produce it; C-17's derived-state audit must flag it.
    await pg_conn.execute(
        "UPDATE inventory_ledger.transfer_order_line SET is_closed = true WHERE id = $1",
        ids["transfer_order_line_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-17")
    assert code == 1
    assert check["status"] == "FAIL"
    derived = _component(check, "derived_state:inventory_ledger.transfer_order_line")
    assert derived["violations"] == 1
    assert derived["metrics"]["counts_by_state"] == {"ILLEGAL": 1}
    assert derived["samples"] and derived["samples"][0]["line_id"] == str(ids["transfer_order_line_id"])


# --------------------------------------------------------------------------- one corruption per other gate
async def test_targeted_corruptions_fail_each_other_gate(pg_conn: Any, phase3_db: str) -> None:
    async def mutate_c01(ids: dict[str, Any]) -> None:
        # Header totals with no lines -> C-01 mismatch.
        await _insert_txn(
            pg_conn,
            tenant_id=ids["tenant_id"],
            txn_id=uuid.uuid4(),
            transaction_type="T-01",
            transaction_date=date(2028, 3, 1),
            ledger_sequence=90,
            total_qty_base=5,
            total_value_base=0,
        )

    async def mutate_c02a(ids: dict[str, Any]) -> None:
        # Physical line with no detail rows -> C-02a mismatch.
        txn = uuid.uuid4()
        await _insert_txn(
            pg_conn,
            tenant_id=ids["tenant_id"],
            txn_id=txn,
            transaction_type="T-01",
            transaction_date=date(2028, 3, 1),
            ledger_sequence=91,
            total_qty_base=2,
            total_value_base=0,
        )
        line = _line(
            tenant_id=ids["tenant_id"],
            txn_id=txn,
            line_number=1,
            item_id=ids["item3_id"],
            location_id=ids["location1_id"],
            status_id=ids["status_id"],
            uom_id=ids["uom_id"],
            qty_class="ON_HAND",
            qty=2,
            value=0,
            movement_type="ADJUSTMENT",
            transaction_date=date(2028, 3, 1),
        )
        await _insert(pg_conn, "inventory_ledger.inventory_transaction_line", line)

    async def mutate_c03(ids: dict[str, Any]) -> None:
        await pg_conn.execute(
            "UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 5"
            " WHERE tenant_id = $1 AND item_id = $2 AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL",
            ids["tenant_id"],
            ids["item3_id"],
        )

    async def mutate_c06(ids: dict[str, Any]) -> None:
        # qty_backordered 6 > qty_committed 5 breaks both the bounds and the balance projection.
        await pg_conn.execute(
            "UPDATE inventory_ledger.inventory_commitment SET qty_backordered = 6 WHERE id = $1",
            ids["commitment_ids"][3],
        )

    async def mutate_c09(ids: dict[str, Any]) -> None:
        await pg_conn.execute(
            "UPDATE inventory_ledger.inventory_in_transit SET qty_in_transit = 2 WHERE id = $1",
            ids["inventory_in_transit_id"],
        )

    async def mutate_c11(ids: dict[str, Any]) -> None:
        # 0040 posted-immutability guard: this is a deliberate gate-corruption probe, so use the
        # audited maintenance exception (it writes a platform.audit_event row).
        await pg_conn.execute("SET app.immutable_maintenance = 'test:phase3-gate-corruption'")
        try:
            await pg_conn.execute(
                "UPDATE inventory_ledger.inventory_adjustment SET posted_transaction_id = NULL WHERE id = $1",
                ids["adjustment_id"],
            )
        finally:
            await pg_conn.execute("RESET app.immutable_maintenance")

    async def mutate_c12(ids: dict[str, Any]) -> None:
        await pg_conn.execute(
            "UPDATE inventory_ledger.import_batch_row SET inventory_transaction_id = NULL WHERE id = $1",
            ids["import_row_id"],
        )

    async def mutate_c13(ids: dict[str, Any]) -> None:
        # counted 5 - snapshot 2 = 3, but the T-20 line posted 2.
        await pg_conn.execute(
            "UPDATE counts.inventory_count_line SET counted_qty = 5 WHERE id = $1",
            ids["count1_line_id"],
        )

    cases = [
        ("C-01", mutate_c01),
        ("C-02a", mutate_c02a),
        ("C-03", mutate_c03),
        ("C-06", mutate_c06),
        ("C-09", mutate_c09),
        ("C-11", mutate_c11),
        ("C-12", mutate_c12),
        ("C-13", mutate_c13),
    ]
    for check_id, mutate in cases:
        ids = await seed_clean_fixture(pg_conn)
        tenant = ids["tenant_id"]
        # Prove the tenant is clean for the gate immediately before corrupting it.
        clean_code, clean_check = _run_single(phase3_db, tenant, check_id)
        assert clean_code == 0 and clean_check["status"] == "PASS", (check_id, clean_check["components"])
        await mutate(ids)
        code, check = _run_single(phase3_db, tenant, check_id)
        assert code == 1, check_id
        assert check["status"] == "FAIL", check_id
        assert check["violations"] >= 1, check_id
        assert any(
            component["gating"] and component["violations"] > 0 for component in check["components"]
        ), check_id


# --------------------------------------------------------------------------- C-02b: new-row gate + legacy exception
async def _insert_value_line(
    conn: Any,
    ids: dict[str, Any],
    *,
    detail_value: Any,
    line_value: Any = 50,
    created_at: datetime | None = None,
    ledger_sequence: int = 95,
) -> uuid.UUID:
    """Insert a physical value-bearing receipt line with the given detail value."""
    txn = uuid.uuid4()
    extra: dict[str, Any] = {"created_at": created_at} if created_at is not None else {}
    await _insert_txn(
        conn,
        tenant_id=ids["tenant_id"],
        txn_id=txn,
        transaction_type="T-01",
        transaction_date=date(2028, 2, 22),
        ledger_sequence=ledger_sequence,
        total_qty_base=5,
        total_value_base=line_value,
        source_doc_type=None,
        source_doc_id=None,
        import_batch_id=None,
        fiscal_period_id=ids.get("period_id"),
        **extra,
    )
    line = _line(
        tenant_id=ids["tenant_id"],
        txn_id=txn,
        line_number=1,
        item_id=ids["item3_id"],
        location_id=ids["location1_id"],
        status_id=ids["status_id"],
        uom_id=ids["uom_id"],
        qty_class="ON_HAND",
        qty=5,
        value=line_value,
        movement_type="RECEIPT",
        transaction_date=date(2028, 2, 22),
    )
    await _insert(conn, "inventory_ledger.inventory_transaction_line", line)
    detail = _detail(
        tenant_id=ids["tenant_id"],
        line_id=line["id"],
        txn_id=txn,
        status_id=ids["status_id"],
        qty=5,
        value=detail_value,
        transaction_date=date(2028, 2, 22),
    )
    await _insert(conn, "inventory_ledger.inventory_transaction_detail", detail)
    return txn


async def test_c02b_new_row_gate_and_legacy_zero_exception(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-02b")
    assert code == 0 and clean["status"] == "PASS"
    assert _component(clean, "new_row_detail_value_allocation")["violations"] == 0
    assert _component(clean, "legacy_zero_detail_exception")["violations"] == 0

    # Legacy-shaped row: transaction created BEFORE the allocation cutover, line value 50, detail 0.
    legacy_txn = await _insert_value_line(
        pg_conn,
        ids,
        detail_value=0,
        created_at=datetime(2026, 12, 23, 12, tzinfo=UTC),
    )
    code, check = _run_single(phase3_db, tenant, "C-02b")
    assert code == 0, (check["components"], check.get("notes"))
    assert check["status"] == "PASS"
    new_comp = _component(check, "new_row_detail_value_allocation")
    legacy_comp = _component(check, "legacy_zero_detail_exception")
    assert new_comp["violations"] == 0 and new_comp["gating"] is True
    assert legacy_comp["violations"] == 1 and legacy_comp["gating"] is False
    assert legacy_comp["metrics"]["legacy_zero_rows"] == 1
    assert legacy_comp["metrics"]["legacy_zero_value_gap"] == "50"
    assert legacy_comp["samples"] and legacy_comp["samples"][0]["line_id"]

    # A new (post-cutover) row with a wrong non-zero allocation is gated.
    await _insert_value_line(pg_conn, ids, detail_value=1, ledger_sequence=96)
    code, check = _run_single(phase3_db, tenant, "C-02b")
    assert code == 1
    assert check["status"] == "FAIL"
    new_comp = _component(check, "new_row_detail_value_allocation")
    assert new_comp["violations"] >= 1
    assert new_comp["samples"]
    # The legacy zero row is still only a reported exception.
    assert _component(check, "legacy_zero_detail_exception")["violations"] == 1

    # A new all-zero allocation is NOT exempt (cutover distinguishes it from the legacy row).
    ids2 = await seed_clean_fixture(pg_conn)
    await _insert_value_line(pg_conn, ids2, detail_value=0)
    code, check = _run_single(phase3_db, ids2["tenant_id"], "C-02b")
    assert code == 1 and check["status"] == "FAIL"
    assert _component(check, "new_row_detail_value_allocation")["violations"] == 1
    assert _component(check, "legacy_zero_detail_exception")["violations"] == 0
    # F1: a physical line with line.value_base = 0 and a non-zero detail value is a mismatch and
    # must be visible to the gate (the old predicate skipped value_base = 0 lines).
    ids3 = await seed_clean_fixture(pg_conn)
    await _insert_value_line(pg_conn, ids3, detail_value=5, line_value=0, ledger_sequence=97)
    code, check = _run_single(phase3_db, ids3["tenant_id"], "C-02b")
    assert code == 1 and check["status"] == "FAIL"
    new_comp = _component(check, "new_row_detail_value_allocation")
    assert new_comp["violations"] >= 1
    assert _component(check, "legacy_zero_detail_exception")["violations"] == 0
    assert any(sample["line_id"] for sample in new_comp["samples"])
    # legacy_txn is referenced to keep the intent explicit in the assertions above.
    assert legacy_txn is not None


# --------------------------------------------------------------------------- C-07 allocation
async def test_allocation_mismatch_detected(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-07")
    assert code == 0 and clean["status"] == "PASS"
    alloc = _component(clean, "allocation_bounds_and_backorder")
    assert alloc["metrics"]["commitments_checked"] == 4
    assert alloc["metrics"]["allocation_rows"] == 3

    # Deliberate over-allocation: c1 active allocation 3 -> 5 while outstanding is 4.
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_commitment_allocation SET qty = 5"
        " WHERE tenant_id = $1 AND commitment_id = $2 AND allocation_seq = 1",
        tenant,
        ids["commitment_ids"][0],
    )
    code, check = _run_single(phase3_db, tenant, "C-07")
    assert code == 1 and check["status"] == "FAIL"
    comp = _component(check, "allocation_bounds_and_backorder")
    assert comp["violations"] >= 1
    assert comp["metrics"]["over_allocated"] == 1
    assert comp["samples"]


# --------------------------------------------------------------------------- C-10 / C-20 / C-21 costing fixture
async def test_costing_fixture_c10_c20_c21_positive(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_costing_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, report, _stderr = _run_json(phase3_db, tenant, "--checks", "C-10,C-20,C-21")
    assert code == 0, report["summary"]
    checks = {check["id"]: check for check in report["checks"]}
    assert set(checks) == {"C-10", "C-20", "C-21"}
    for cid, check in checks.items():
        assert check["status"] == "PASS", (cid, check["components"])
        assert check["violations"] == 0, cid

    # C-10 is exercised on real rows (not an empty-table pass): 4 cost objects, 1 canonical
    # group-average cost object, layers, method/fallback grain. P4-1/0041 removed the mirror store.
    c10 = checks["C-10"]
    entries = _component(c10, "item_cost_vs_cost_ledger_entries")
    assert entries["metrics"]["item_costs_checked"] == 4
    assert entries["metrics"]["qty_mismatches"] == 0 and entries["metrics"]["value_mismatches"] == 0
    group_canonical = _component(c10, "group_average_canonical_cost")
    assert group_canonical["metrics"]["canonical_group_cost_objects"] == 1
    assert group_canonical["metrics"]["avg_cost_mismatches"] == 0
    assert group_canonical["metrics"]["zero_qty_value_rows"] == 0
    group_ledger = _component(c10, "group_cost_qty_vs_ledger_balances")
    assert group_ledger["metrics"]["groups_checked"] == 1
    layers = _component(c10, "layer_projection_vs_item_cost")
    assert layers["metrics"]["item_costs_checked"] == 4
    assert layers["metrics"]["layer_sum_mismatches"] == 0
    method = _component(c10, "cost_method_and_group_fallback_grain")
    assert method["metrics"]["item_costs_checked"] == 4
    assert method["metrics"]["item_costs_without_item_method"] == 0

    # C-20: T-24 + cost_ledger_entry periods + AUTO-2026-12 shape.
    c20 = checks["C-20"]
    assert _component(c20, "ledger_fiscal_period_consistency")["metrics"]["transactions_total"] == 2
    assert _component(c20, "ledger_fiscal_period_consistency")["metrics"]["auto_period_refs"] == 2
    landed = _component(c20, "landed_cost_fiscal_period")
    assert landed["metrics"]["posted_total"] == 1
    assert landed["metrics"]["posted_missing_period"] == 0
    assert landed["metrics"]["posted_missing_txn"] == 0
    assert landed["metrics"]["posted_period_mismatch"] == 0
    cost_period = _component(c20, "cost_ledger_entry_fiscal_period")
    assert cost_period["metrics"]["cost_entries_total"] == 6
    assert cost_period["metrics"]["null_period"] == 0
    assert cost_period["metrics"]["mismatch_with_transaction_period"] == 0
    assert _component(c20, "auto_period_default_calendar_shape")["metrics"]["auto_periods"] == 1

    # C-21: two versions, one active/superseded, one STANDARD_CHANGE T-24 chain and two events.
    c21 = checks["C-21"]
    versions = _component(c21, "active_cost_version_uniqueness")
    assert versions["metrics"]["versions_checked"] == 2
    assert versions["metrics"]["active_versions"] == 1
    assert versions["metrics"]["superseded_versions"] == 1
    reval = _component(c21, "standard_change_revaluation_chain")
    assert reval["metrics"]["revaluations_checked"] == 1
    assert reval["metrics"]["revalue_value_mismatch"] == 0
    events = _component(c21, "standard_cost_revalued_events")
    assert events["metrics"]["activated_versions_checked"] == 2
    assert events["metrics"]["standard_cost_revalued_events"] == 2
    assert events["metrics"]["event_issues"] == 0


async def test_c10_group_average_canonical_cost_detected(pg_conn: Any, phase3_db: str) -> None:
    """P4-1 (D-07): C-10 gates the canonical group item_cost row directly, not a mirror store.

    The removed mirror's corruption probe is replaced by canonical negatives: (a) a corrupted
    ``item_cost.avg_cost`` on the canonical (item, group) row fails the group-average canonical
    component only; (b) a corrupted canonical group qty/value fails the item_cost-vs-cost-ledger
    and group-qty-vs-ledger components. Restoring the canonical row makes C-10 pass again.
    """
    ids = await seed_costing_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and clean["status"] == "PASS"
    cost_g = ids["item_cost_group_id"]
    assert _component(clean, "group_average_canonical_cost")["violations"] == 0
    assert _component(clean, "item_cost_vs_cost_ledger_entries")["violations"] == 0

    # (a) Canonical average corruption: item_cost.avg_cost 7 -> 999 while qty/value stay 30 / 210.
    await pg_conn.execute(
        "UPDATE costing.item_cost SET avg_cost = 999 WHERE tenant_id = $1 AND id = $2",
        tenant,
        cost_g,
    )
    code, check = _run_single(phase3_db, tenant, "C-10")
    assert code == 1 and check["status"] == "FAIL"
    canonical = _component(check, "group_average_canonical_cost")
    assert canonical["violations"] == 1
    assert canonical["metrics"]["canonical_group_cost_objects"] == 1
    assert canonical["metrics"]["avg_cost_mismatches"] == 1
    assert canonical["samples"] and (
        canonical["samples"][0]["problem"] == "group_average_avg_cost_differs_from_value_over_qty"
    )
    sample = canonical["samples"][0]
    assert sample["item_cost_id"] == str(cost_g)
    assert str(sample["stored_avg_cost"]) in {"999", "999.000000000000"}
    assert str(sample["expected_avg_cost"]) in {"7", "7.000000000000"}
    # The avg_cost corruption is isolated: qty/value still reconcile to the cost ledger.
    assert _component(check, "item_cost_vs_cost_ledger_entries")["violations"] == 0
    # Restoring the canonical avg_cost makes the gate pass again.
    await pg_conn.execute(
        "UPDATE costing.item_cost SET avg_cost = 7 WHERE tenant_id = $1 AND id = $2", tenant, cost_g
    )
    code, again = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and again["status"] == "PASS"

    # (b) Canonical quantity corruption: item_cost.qty_on_hand 30 -> 31 (avg left at 7) is caught by
    # the canonical item_cost/cost-ledger and group-qty-vs-ledger checks, not by a mirror comparison.
    await pg_conn.execute(
        "UPDATE costing.item_cost SET qty_on_hand = 31 WHERE tenant_id = $1 AND id = $2", tenant, cost_g
    )
    code, bad_qty = _run_single(phase3_db, tenant, "C-10")
    assert code == 1 and bad_qty["status"] == "FAIL"
    entries = _component(bad_qty, "item_cost_vs_cost_ledger_entries")
    assert entries["violations"] >= 1 and entries["metrics"]["qty_mismatches"] >= 1
    assert entries["samples"], "canonical item_cost corruption must include the offending sample"
    assert any(str(item.get("item_cost_id")) == str(cost_g) for item in entries["samples"])
    group_ledger = _component(bad_qty, "group_cost_qty_vs_ledger_balances")
    assert group_ledger["violations"] >= 1
    assert group_ledger["samples"], "canonical group qty corruption must include the offending sample"
    assert any(str(item.get("item_id")) == str(ids["item_group_id"]) for item in group_ledger["samples"])


async def test_c21_active_version_identity_and_missing_event_detected(pg_conn: Any, phase3_db: str) -> None:
    # Negative 1: ACTIVE version lacks activated_at (the status-transition trigger forbids faking a
    # second ACTIVE by flipping SUPERSEDED->ACTIVE, so the audit is exercised via the identity field).
    ids = await seed_costing_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-21")
    assert code == 0 and clean["status"] == "PASS"
    await pg_conn.execute(
        "UPDATE costing.cost_version SET activated_at = NULL WHERE tenant_id = $1 AND id = $2",
        tenant,
        ids["version_active_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-21")
    assert code == 1 and check["status"] == "FAIL"
    versions = _component(check, "active_cost_version_uniqueness")
    assert versions["violations"] >= 1
    assert any(sample["problem"] == "activated_version_without_activated_at" for sample in versions["samples"])

    # Negative 2: an activated (SUPERSEDED) version exists without its standard_cost.revalued event.
    # outbox_event is append-only (UPDATE/DELETE blocked), so seed an extra SUPERSEDED version
    # without an event instead of removing the existing event.
    ids2 = await seed_costing_fixture(pg_conn)
    unannounced_version = uuid.uuid4()
    await _insert(
        pg_conn,
        "costing.cost_version",
        {
            "id": unannounced_version,
            "tenant_id": ids2["tenant_id"],
            "code": f"V-UNANNOUNCED-{ids2['suffix']}",
            "name": "Unannounced superseded version",
            "status": "SUPERSEDED",
            "effective_from": date(2026, 6, 1),
            "activated_at": datetime(2026, 6, 1, tzinfo=UTC),
        },
    )
    code, check = _run_single(phase3_db, ids2["tenant_id"], "C-21")
    assert code == 1 and check["status"] == "FAIL"
    events = _component(check, "standard_cost_revalued_events")
    assert events["violations"] == 1
    assert events["samples"] and events["samples"][0]["problem"] == "missing_standard_cost_revalued_event"
    assert events["samples"][0]["cost_version_id"] == str(unannounced_version)


async def test_c20_period_bound_and_cost_period_negatives(pg_conn: Any, phase3_db: str) -> None:
    # Negative 1 (ledger): shrink the AUTO period so transaction dates fall outside it.
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-20")
    assert code == 0 and clean["status"] == "PASS"
    await pg_conn.execute(
        "UPDATE platform.fiscal_period SET end_date = DATE '2028-02-14' WHERE tenant_id = $1 AND id = $2",
        tenant,
        ids["period_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-20")
    assert code == 1 and check["status"] == "FAIL"
    ledger = _component(check, "ledger_fiscal_period_consistency")
    assert ledger["violations"] == 5
    assert ledger["metrics"]["date_outside_period"] == 5

    # Negative 2 (costing): cost entry references a period that does not cover effective_date.
    ids2 = await seed_costing_fixture(pg_conn)
    code, clean2 = _run_single(phase3_db, ids2["tenant_id"], "C-20")
    assert code == 0 and clean2["status"] == "PASS"
    await pg_conn.execute(
        "UPDATE platform.fiscal_period SET start_date = DATE '2026-12-02' WHERE tenant_id = $1 AND id = $2",
        ids2["tenant_id"],
        ids2["period_id"],
    )
    code, check2 = _run_single(phase3_db, ids2["tenant_id"], "C-20")
    assert code == 1 and check2["status"] == "FAIL"
    cost = _component(check2, "cost_ledger_entry_fiscal_period")
    assert cost["violations"] >= 1
    assert cost["metrics"]["effective_date_outside_period"] >= 1


# --------------------------------------------------------------------------- C-15 identity
async def test_c15_identity_negative_and_report_only_doc_nulls(pg_conn: Any, phase3_db: str) -> None:
    # Negative 1: canonical ownership value outside OWNED|CONSIGNED on a balance row.
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-15")
    assert code == 0 and clean["status"] == "PASS"
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_balance SET ownership = 'IN_TRANSIT'"
        " WHERE tenant_id = $1 AND item_id = $2 AND qty_class = 'ON_HAND'"
        " AND lot_id IS NULL AND serial_id IS NULL",
        tenant,
        ids["item3_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-15")
    assert code == 1 and check["status"] == "FAIL"
    own = _component(check, "canonical_ownership_values")
    assert own["violations"] == 1
    assert own["metrics"]["violations_by_relation"]["inventory_ledger.inventory_balance"] == 1

    # Negative 2: legacy ownership='IN_TRANSIT' alongside qty_class='IN_TRANSIT' on a txn line.
    ids2 = await seed_clean_fixture(pg_conn)
    bad_line = _line(
        tenant_id=ids2["tenant_id"],
        txn_id=ids2["transactions"]["t1"],
        line_number=99,
        item_id=ids2["item1_id"],
        location_id=ids2["location1_id"],
        status_id=ids2["status_id"],
        uom_id=ids2["uom_id"],
        qty_class="IN_TRANSIT",
        qty=1,
        value=0,
        movement_type="RECEIPT",
    )
    bad_line["ownership"] = "IN_TRANSIT"
    await _insert(pg_conn, "inventory_ledger.inventory_transaction_line", bad_line)
    code, check = _run_single(phase3_db, ids2["tenant_id"], "C-15")
    assert code == 1 and check["status"] == "FAIL"
    line_comp = _component(check, "transaction_line_ownership_qty_class")
    assert line_comp["metrics"]["intransit_ownership_with_intransit_class"] == 1
    assert line_comp["metrics"]["legacy_intransit_ownership_rows"] == 1

    # Report-only M-05: a NULL document_number is reported, not gated (unique constraints prevent dupes).
    ids3 = await seed_clean_fixture(pg_conn)
    await _insert(
        pg_conn,
        "inventory_ledger.transfer_order",
        {
            "id": uuid.uuid4(),
            "tenant_id": ids3["tenant_id"],
            "document_number": None,
            "status": "DRAFT",
            "transaction_date": date(2028, 2, 20),
            "from_location_id": ids3["location1_id"],
            "to_location_id": ids3["location2_id"],
            "fulfilment_status": "PENDING",
            "receipt_status": "PENDING",
            "in_transit_ownership": "DAP",
        },
    )
    code, check = _run_single(phase3_db, ids3["tenant_id"], "C-15")
    assert code == 0 and check["status"] == "PASS"
    nulls = _component(check, "document_number_nulls_and_blanks")
    assert nulls["gating"] is False and nulls["violations"] >= 1
    assert nulls["metrics"]["null_rows"] >= 1
    assert _component(check, "document_number_duplicates")["violations"] == 0


# --------------------------------------------------------------------------- C-18 stage links
async def test_c18_stage_link_negative(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-18")
    assert code == 0 and clean["status"] == "PASS"
    assert _component(clean, "stage_link_resolution")["metrics"]["links_checked"] == 1

    # Deliberate corruption: stage-link qty 3 -> 2 (line fulfilled 3, T-10 legs 3).
    await pg_conn.execute(
        "UPDATE inventory_ledger.transfer_order_stage_link SET qty = 2 WHERE tenant_id = $1 AND id = $2",
        tenant,
        ids["stage_link_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-18")
    assert code == 1 and check["status"] == "FAIL"
    links = _component(check, "stage_link_resolution")
    assert links["metrics"]["qty_vs_stage_mismatch"] == 1
    legs = _component(check, "link_ledger_legs")
    assert legs["violations"] == 1
    assert legs["metrics"]["fulfil_leg_mismatch"] == 1


# --------------------------------------------------------------------------- C-19 WIP
async def test_wip_fixture_c19_positive(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_wip_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, report, _stderr = _run_json(phase3_db, tenant, "--checks", "C-19,C-20,C-11,C-15,C-02b")
    assert code == 0, report["summary"]
    checks = {check["id"]: check for check in report["checks"]}
    for cid, check in checks.items():
        assert check["status"] == "PASS", (cid, check["components"])
    c19 = checks["C-19"]
    close = _component(c19, "wip_close_t19_transaction")
    assert close["metrics"]["close_txns_checked"] == 1
    assert close["metrics"]["t19_without_posted_close_source"] == 0
    shape = _component(c19, "wip_close_t19_line_shape")
    assert shape["metrics"]["close_txns_with_txn"] == 1
    assert shape["metrics"]["nonzero_qty_lines"] == 0
    wip_line = _component(c19, "wip_transaction_line_shape")
    assert wip_line["metrics"]["posted_wip_txns_checked"] == 3
    residual = _component(c19, "closed_work_order_residual")
    assert residual["metrics"]["work_orders_checked"] == 1
    comp = _component(c19, "work_order_component_commitments")
    assert comp["metrics"]["components_checked"] == 1
    terminal = _component(c19, "terminal_work_order_commitments")
    assert terminal["metrics"]["terminal_commitments_checked"] == 1
    events = _component(c19, "manufacturing_events")
    assert events["metrics"]["expected_events"] == 7
    assert events["metrics"]["missing_events"] == 0


async def test_c19_residual_commitment_and_event_negatives(pg_conn: Any, phase3_db: str) -> None:
    # Negative 1: closed WO with non-zero wip residual (missing T-19 zeroing).
    ids = await seed_wip_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-19")
    assert code == 0 and clean["status"] == "PASS"
    await pg_conn.execute(
        "UPDATE manufacturing.work_order_wip_balance SET wip_value = 5, status = 'OPEN'"
        " WHERE tenant_id = $1 AND id = $2",
        tenant,
        ids["wip_balance_id"],
    )
    code, check = _run_single(phase3_db, tenant, "C-19")
    assert code == 1 and check["status"] == "FAIL"
    residual = _component(check, "closed_work_order_residual")
    assert residual["metrics"]["closed_wo_nonzero_wip"] == 1
    assert residual["metrics"]["closed_wo_balance_not_closed"] == 1

    # Negative 2: WO commitment leaks 1 outstanding on the closed order.
    ids2 = await seed_wip_fixture(pg_conn)
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_commitment SET qty_fulfilled = 19 WHERE tenant_id = $1 AND id = $2",
        ids2["tenant_id"],
        ids2["commitment_id"],
    )
    code, check = _run_single(phase3_db, ids2["tenant_id"], "C-19")
    assert code == 1 and check["status"] == "FAIL"
    comp = _component(check, "work_order_component_commitments")
    assert comp["metrics"]["terminal_outstanding"] == 1
    assert comp["metrics"]["component_projection_mismatches"] == 1
    terminal = _component(check, "terminal_work_order_commitments")
    assert terminal["metrics"]["outstanding"] == 1
    assert terminal["metrics"]["nonterminal_status"] == 0

    # Negative 3: required wip.closed event is missing. outbox_event is append-only (UPDATE/DELETE
    # blocked), so seed the same WIP state while omitting the event.
    ids3 = await seed_wip_fixture(pg_conn, omit_events=("wip.closed",))
    code, check = _run_single(phase3_db, ids3["tenant_id"], "C-19")
    assert code == 1 and check["status"] == "FAIL"
    events = _component(check, "manufacturing_events")
    assert events["violations"] == 1
    assert events["samples"] and events["samples"][0]["event_type"] == "wip.closed"
    assert events["samples"][0]["aggregate_id"] == str(ids3["wip_close_id"])


# --------------------------------------------------------------------------- C-08 serial projections
async def test_c08_serial_projection_negative(pg_conn: Any, phase3_db: str) -> None:
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-08")
    assert code == 0 and clean["status"] == "PASS"
    comp = _component(clean, "serial_projection")
    assert comp["metrics"]["scope_count"] == 1
    assert comp["metrics"]["components"]["bin_mismatch"] == 0

    # Negative 1: a serial whose current_bin_id (bin1) disagrees with the latest positioning
    # event's to_bin_id (bin2). serial_number is append/trigger-protected against projection edits
    # (DM-TRACE-08), so seed an inconsistent in-scope serial directly instead of updating one.
    bad_bin_serial = uuid.uuid4()
    await _insert(
        pg_conn,
        "traceability.serial_number",
        {
            "id": bad_bin_serial,
            "tenant_id": tenant,
            "item_id": ids["item1_id"],
            "serial_number": f"SN-BADBIN-{ids['suffix']}",
            "state": "AVAILABLE",
            "current_location_id": ids["location1_id"],
            "current_bin_id": ids["bin1_id"],
            "current_status_id": ids["status_id"],
            "ownership": "OWNED",
        },
    )
    await _insert(
        pg_conn,
        "traceability.serial_number_history",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "serial_id": bad_bin_serial,
            "event": "RECEIVED",
            "to_location_id": ids["location1_id"],
            "to_bin_id": ids["bin2_id"],
            "to_status_id": ids["status_id"],
            "ownership": "OWNED",
            "occurred_at": datetime.now(UTC),
        },
    )
    await _insert(
        pg_conn,
        "inventory_ledger.inventory_balance",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "item_id": ids["item1_id"],
            "location_id": ids["location1_id"],
            "inventory_status_id": ids["status_id"],
            "ownership": "OWNED",
            "qty_class": "ON_HAND",
            "lot_id": ids["lot_id"],
            "serial_id": bad_bin_serial,
            "qty_on_hand": 1,
            "qty_committed": 0,
            "qty_backordered": 0,
        },
    )
    code, check = _run_single(phase3_db, tenant, "C-08")
    assert code == 1 and check["status"] == "FAIL"
    comp = _component(check, "serial_projection")
    assert comp["violations"] == 1
    assert comp["metrics"]["components"]["bin_mismatch"] == 1
    assert comp["samples"] and comp["samples"][0]["serial_id"] == str(bad_bin_serial)
    assert "bin_mismatch" in comp["samples"][0]["issues"]

    # Negative 2: a serial marked COMMITTED without an active serial allocation (and position says
    # AVAILABLE). Seed another inconsistent in-scope serial.
    bad_state_serial = uuid.uuid4()
    await _insert(
        pg_conn,
        "traceability.serial_number",
        {
            "id": bad_state_serial,
            "tenant_id": tenant,
            "item_id": ids["item1_id"],
            "serial_number": f"SN-BADSTATE-{ids['suffix']}",
            "state": "COMMITTED",
            "current_location_id": ids["location1_id"],
            "current_bin_id": ids["bin2_id"],
            "current_status_id": ids["status_id"],
            "ownership": "OWNED",
        },
    )
    await _insert(
        pg_conn,
        "traceability.serial_number_history",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "serial_id": bad_state_serial,
            "event": "RECEIVED",
            "to_location_id": ids["location1_id"],
            "to_bin_id": ids["bin2_id"],
            "to_status_id": ids["status_id"],
            "ownership": "OWNED",
            "occurred_at": datetime.now(UTC),
        },
    )
    await _insert(
        pg_conn,
        "inventory_ledger.inventory_balance",
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "item_id": ids["item1_id"],
            "location_id": ids["location1_id"],
            "inventory_status_id": ids["status_id"],
            "ownership": "OWNED",
            "qty_class": "ON_HAND",
            "lot_id": ids["lot_id"],
            "serial_id": bad_state_serial,
            "qty_on_hand": 1,
            "qty_committed": 0,
            "qty_backordered": 0,
        },
    )
    code, check = _run_single(phase3_db, tenant, "C-08")
    assert code == 1 and check["status"] == "FAIL"
    comp = _component(check, "serial_projection")
    assert comp["metrics"]["components"]["committed_without_active_allocation"] == 1
    assert comp["metrics"]["components"]["state_mismatch"] == 1
    assert comp["metrics"]["components"]["bin_mismatch"] == 1
    assert comp["violations"] >= 3


# --------------------------------------------------------------------------- review 14 B1 / M2 / M9
async def test_c06_policy_key_level_onhand_and_genuine_overcommit_negative(pg_conn: Any, phase3_db: str) -> None:
    """B1 + M3: over-commit is judged at the stock key against total ON_HAND (aggregate+lot+serial).

    Clean fixture: item2 aggregate ON_HAND 10 / committed 11 with a backordered commitment -> allowed.
    Negative: remove the backorder evidence while committed > key on-hand (no lot/serial stock at that
    key) -> `over_committed_without_backorder=1`, samples non-empty, C-06 FAIL with only the policy
    component failing (projection + bounds stay clean).
    """
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-06")
    assert code == 0 and clean["status"] == "PASS", clean["components"]
    policy = _component(clean, "policy_over_commitment")
    assert policy["gating"] is True and policy["violations"] == 0
    assert policy["metrics"]["over_committed_positions"] == 1
    assert policy["metrics"]["over_committed_with_backorder"] == 1
    assert policy["metrics"]["over_committed_without_backorder"] == 0
    assert policy["samples"] == []

    # Genuine over-commit WITHOUT a backordered commitment at the key (on-hand 10 < committed 11).
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_commitment SET qty_backordered = 0 WHERE tenant_id = $1", tenant
    )
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_balance SET qty_backordered = 0 WHERE tenant_id = $1", tenant
    )
    code, bad = _run_single(phase3_db, tenant, "C-06")
    assert code == 1 and bad["status"] == "FAIL"
    policy = _component(bad, "policy_over_commitment")
    assert policy["violations"] == 1
    assert policy["metrics"]["over_committed_positions"] == 1
    assert policy["metrics"]["over_committed_with_backorder"] == 0
    assert policy["metrics"]["over_committed_without_backorder"] == 1
    # M9: failure samples are non-empty and show the key-level comparison.
    assert len(policy["samples"]) == 1, policy["samples"]
    sample = policy["samples"][0]
    assert sample["backordered_commitments"] == 0
    assert str(sample["qty_committed"]) in {"11", "11.000000000000"}
    assert str(sample["key_qty_on_hand"]) in {"10", "10.000000000000"}
    # The violation is isolated to the policy component; projection/bounds remain consistent.
    assert _component(bad, "balance_commitment_projection")["violations"] == 0
    assert _component(bad, "commitment_bounds_and_status")["violations"] == 0


async def test_c10_balance_value_projection_detects_balance_value_corruption(pg_conn: Any, phase3_db: str) -> None:
    """M9: dedicated negative for C-10 `balance_value_projection` (W1 owned balance value)."""
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and clean["status"] == "PASS"
    comp = _component(clean, "balance_value_projection")
    assert comp["violations"] == 0

    balance_id = ids["balance_ids"][0]
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_balance SET value_base = value_base + 7 WHERE id = $1", balance_id
    )
    code, bad = _run_single(phase3_db, tenant, "C-10")
    assert code == 1 and bad["status"] == "FAIL"
    comp = _component(bad, "balance_value_projection")
    assert comp["violations"] >= 1
    assert comp["metrics"]["mismatched_value_rows"] >= 1
    assert comp["samples"], "C-10 balance value failure must include the offending balance sample"
    assert any(str(sample.get("balance_id")) == str(balance_id) for sample in comp["samples"])

    # Restoring the derived value makes the gate pass again.
    await pg_conn.execute(
        "UPDATE inventory_ledger.inventory_balance SET value_base = value_base - 7 WHERE id = $1", balance_id
    )
    code, again = _run_single(phase3_db, tenant, "C-10")
    assert code == 0 and again["status"] == "PASS"


async def test_c20_cost_variance_fiscal_period_gate(pg_conn: Any, phase3_db: str) -> None:
    """M2: the T-06 `cost_variance.fiscal_period_id` writer + C-20 `cost_variance_fiscal_period` gate."""
    ids = await seed_clean_fixture(pg_conn)
    tenant = ids["tenant_id"]
    code, clean = _run_single(phase3_db, tenant, "C-20")
    assert code == 0 and clean["status"] == "PASS"
    assert _component(clean, "cost_variance_fiscal_period")["violations"] == 0

    variance_id = uuid.uuid4()
    await _insert(
        pg_conn,
        "costing.cost_variance",
        {
            "id": variance_id,
            "tenant_id": tenant,
            "variance_type": "PURCHASE_PRICE",
            "item_id": ids["item1_id"],
            "amount_base": 5,
            "account_ref": "VARIANCE",
            "status": "OPEN",
        },
    )
    code, bad = _run_single(phase3_db, tenant, "C-20")
    assert code == 1 and bad["status"] == "FAIL"
    comp = _component(bad, "cost_variance_fiscal_period")
    assert comp["violations"] == 1
    assert comp["metrics"]["variance_total"] == 1
    assert comp["metrics"]["null_period"] == 1
    assert comp["samples"] and str(comp["samples"][0]["cost_variance_id"]) == str(variance_id)

    # A variance row carrying the posting period resolves the gate. (cost_variance rows are
    # immutable except OPEN -> CLOSED, so use a fresh fixture tenant with a correctly-written row
    # instead of editing the NULL-period row.)
    ids2 = await seed_clean_fixture(pg_conn)
    tenant2 = ids2["tenant_id"]
    variance2 = uuid.uuid4()
    await _insert(
        pg_conn,
        "costing.cost_variance",
        {
            "id": variance2,
            "tenant_id": tenant2,
            "variance_type": "PURCHASE_PRICE",
            "item_id": ids2["item1_id"],
            "amount_base": 5,
            "account_ref": "VARIANCE",
            "status": "OPEN",
            "fiscal_period_id": ids2["period_id"],
        },
    )
    code, fixed = _run_single(phase3_db, tenant2, "C-20")
    assert code == 0 and fixed["status"] == "PASS", fixed["components"]
    comp = _component(fixed, "cost_variance_fiscal_period")
    assert comp["violations"] == 0 and comp["metrics"]["variance_total"] == 1
    assert comp["metrics"]["null_period"] == 0
