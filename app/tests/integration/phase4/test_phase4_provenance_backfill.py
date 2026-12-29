"""P4-3b residual: offline provenance backfill/repair (``tools/provenance_backfill.py``) on real Postgres.

Runs the tool as a separate process against throwaway databases on the test Postgres server
(``PROVENANCE_TEST_DSN`` / ``TEST_DATABASE_URL`` / ``DATABASE_URL``), migrated to the repo head:

1. **Legacy repair lifecycle:** pre-cutover transactions with deterministic header sources, a
   reversal, a legacy ``QUALITY_HOLD:<status>`` quality hold (consistent header), plus ambiguous /
   unregistered / untyped / inactive / conflicting-edge / missing-original / link-only cases.
   * the read-only dry-run plans the deterministic edges and writes nothing;
   * ``--apply`` appends exactly the planned ``LEDGER_SOURCE`` / ``LEDGER_REVERSAL`` edges;
   * a second ``--apply`` is idempotent (0 inserted, candidates 0, same edges);
   * ambiguous/skipped rows are never auto-linked or rewritten; legacy hold link rows are retained
     verbatim; ``--tenant`` scopes the repair;
   * ``tools/provenance_checks.py`` passes P-00..P-07 before and after, while R-01 legacy gaps
     drop (unlinked registered sources 5 -> 1, unlinked reversals 2 -> 1) and the remaining
     ambiguous legacy rows stay reported.
2. **Fresh rebuild is a no-op:** empty fresh head DB -> dry-run and apply both insert nothing and
   the gate is clean.
3. **Post-cutover rows are never touched:** rows created at/after the cutover are ignored by the
   default cutover (``2026-12-27T00:00:00+00:00``); an explicit ``--legacy-before`` override
   includes earlier-by-that-cutover rows.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from app.tests.integration.provenance._helpers import (
    create_temp_db,
    drop_temp_db,
    resolve_test_dsn,
    run_alembic,
    run_provenance_tool,
)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[4]
BACKFILL_TOOL = ROOT / "tools" / "provenance_backfill.py"
LEGACY_AT = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
POST_CUTOVER_AT = datetime(2026, 12, 27, 0, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- process helpers
def _run_backfill(dsn: str, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BACKFILL_TOOL), "--dsn", dsn, *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _backfill_json(dsn: str, *args: str, timeout: int = 180) -> dict[str, Any]:
    proc = _run_backfill(dsn, "--json", *args, timeout=timeout)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout.strip()
    assert out, proc.stderr
    report = json.loads(out)
    assert report["schema"] == "inventory-provenance-backfill/1"
    assert report["ok"] is True
    return report


def _gate_report(dsn: str, *args: str) -> dict[str, Any]:
    proc = run_provenance_tool(dsn, "--json", *args)
    assert proc.returncode in (0, 1), proc.stderr + proc.stdout
    out = proc.stdout.strip()
    assert out, proc.stderr
    return json.loads(out)


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(row for row in report["checks"] if row["id"] == check_id)


# --------------------------------------------------------------------------- DB helpers
async def _insert_tenant(conn: Any, *, code: str) -> uuid.UUID:
    tenant_id = uuid.uuid4()
    await conn.execute(
        """
        INSERT INTO platform.tenant (id, tenant_id, code, name, base_currency_code, timezone, status)
        VALUES ($1, $1, $2, $3, 'USD', 'UTC', 'ACTIVE')
        """,
        tenant_id,
        code,
        f"{code} Inc",
    )
    return tenant_id


async def _insert_txn(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    sequence: int,
    source_doc_type: str | None = None,
    source_doc_id: uuid.UUID | None = None,
    reversal_of_transaction_id: uuid.UUID | None = None,
    total_qty_base: Any = "0",
    total_value_base: Any = "0",
    transaction_type: str = "T-07",
    created_at: datetime | None = None,
) -> uuid.UUID:
    txn_id = uuid.uuid4()
    created = created_at or LEGACY_AT
    await conn.execute(
        """
        INSERT INTO inventory_ledger.inventory_transaction
            (id, tenant_id, transaction_type, transaction_date, posting_at, ledger_sequence,
             source_doc_type, source_doc_id, reversal_of_transaction_id, currency_code, exchange_rate,
             total_qty_base, total_value_base, created_at, updated_at, version)
        VALUES ($1, $2, $3, DATE '2026-12-26', now(), $4, $5, $6, $7, 'USD', 1, $8, $9, $10, $10, 1)
        """,
        txn_id,
        tenant_id,
        transaction_type,
        sequence,
        source_doc_type,
        source_doc_id,
        reversal_of_transaction_id,
        Decimal(str(total_qty_base)),
        Decimal(str(total_value_base)),
        created,
    )
    return txn_id


async def _insert_link(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    link_type: str,
    from_type: str,
    from_id: uuid.UUID,
    to_type: str,
    to_id: uuid.UUID,
    qty: Any = None,
    amount_base: Any = None,
    created_at: datetime | None = None,
) -> uuid.UUID:
    link_id = uuid.uuid4()
    created = created_at or LEGACY_AT
    await conn.execute(
        """
        INSERT INTO platform.document_link
            (id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base,
             created_at, updated_at, version)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $10, 1)
        """,
        link_id,
        tenant_id,
        link_type,
        from_type,
        from_id,
        to_type,
        to_id,
        Decimal(str(qty)) if qty is not None else None,
        Decimal(str(amount_base)) if amount_base is not None else None,
        created,
    )
    return link_id


async def _links(conn: Any, *, tenant_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    where = "" if tenant_id is None else " WHERE tenant_id = $1"
    rows = await conn.fetch(
        "SELECT id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base, created_at "
        f"FROM platform.document_link{where} ORDER BY created_at, id",
        *([] if tenant_id is None else [tenant_id]),
    )
    return [dict(row) for row in rows]


async def _hold_rows(conn: Any) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        "SELECT id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, created_at "
        "FROM platform.document_link WHERE left(link_type, 13) = 'QUALITY_HOLD:' ORDER BY id"
    )
    return [dict(row) for row in rows]


async def _new_edges(conn: Any, *, after: datetime) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        "SELECT tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base "
        "FROM platform.document_link WHERE created_at > $1 ORDER BY created_at, id",
        after,
    )
    return [dict(row) for row in rows]


def _edge_key(row: dict[str, Any]) -> tuple[str, str, str, str, str, str, str]:
    def _str(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, Decimal):
            return format(value.normalize(), "f") if value != 0 else "0"
        return str(value)

    return (
        row["link_type"],
        row["from_type"],
        _str(row["from_id"]),
        row["to_type"],
        _str(row["to_id"]),
        _str(row["qty"]),
        _str(row["amount_base"]),
    )


# --------------------------------------------------------------------------- tests
async def test_backfill_dry_run_apply_idempotent_ambiguous_quality_hold_and_gate_clean() -> None:
    base_dsn = resolve_test_dsn()
    assert base_dsn, "PROVENANCE_TEST_DSN / TEST_DATABASE_URL required"
    db_name, url = await create_temp_db(base_dsn, prefix="inv_p4_prov_bfill")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)

        # Retire one registered code so the inactive-source rule is exercised (P-00 allows retired rows).
        await conn.execute("UPDATE platform.source_document_type SET is_active = false WHERE code = 'INVENTORY_DISTRIBUTION'")
        tenant_a = await _insert_tenant(conn, code="BFT-A")
        tenant_b = await _insert_tenant(conn, code="BFT-B")

        doc = {name: uuid.uuid4() for name in ("s1", "s2", "s3", "s4", "s5", "inactive", "b1", "cons")}
        insp = {name: uuid.uuid4() for name in ("q1", "q2", "q3", "q4")}
        status = {name: uuid.uuid4() for name in ("q1", "q2", "q3")}

        # --- tenant A: deterministic candidates + reported skips/ambiguities (all pre-cutover) ---
        s1 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1001, source_doc_type="ITEM_RECEIPT", source_doc_id=doc["s1"], total_qty_base="-5", total_value_base="-20")
        r1 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1002, source_doc_type="ITEM_RECEIPT", source_doc_id=doc["s1"], reversal_of_transaction_id=s1, total_qty_base="5", total_value_base="20")
        s2 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1003, source_doc_type="LEGACY_FREE_TEXT", source_doc_id=doc["s2"], total_qty_base="1", total_value_base="4")
        s3 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1004, source_doc_type=None, source_doc_id=doc["s3"], total_qty_base="1", total_value_base="4")
        s4 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1005, source_doc_type="ITEM_RECEIPT", source_doc_id=doc["s4"], total_qty_base="2", total_value_base="8")
        s5 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1006, source_doc_type="ITEM_RECEIPT", source_doc_id=doc["s5"], total_qty_base="2", total_value_base="8")
        q1 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1007, transaction_type="T-30", source_doc_type="quality.inspection", source_doc_id=insp["q1"], total_qty_base="-3", total_value_base="-15")
        q2 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1008, transaction_type="T-30", source_doc_type=None, source_doc_id=None, total_qty_base="-2", total_value_base="-10")
        q3 = await _insert_txn(conn, tenant_id=tenant_a, sequence=1009, transaction_type="T-30", source_doc_type="quality.inspection", source_doc_id=insp["q3"], total_qty_base="-1", total_value_base="-5")
        inactive = await _insert_txn(conn, tenant_id=tenant_a, sequence=1010, source_doc_type="INVENTORY_DISTRIBUTION", source_doc_id=doc["inactive"], total_qty_base="1", total_value_base="4")
        rev_missing = await _insert_txn(conn, tenant_id=tenant_a, sequence=1011, reversal_of_transaction_id=uuid.uuid4(), total_qty_base="0", total_value_base="0")
        type_only = await _insert_txn(conn, tenant_id=tenant_a, sequence=1012, source_doc_type="ITEM_RECEIPT", source_doc_id=None, total_qty_base="0", total_value_base="0")

        # Existing pre-cutover ledger edges: stale-value match (s4) and conflicting-source (s5).
        stale_edge = await _insert_link(conn, tenant_id=tenant_a, link_type="LEDGER_SOURCE", from_type="ITEM_RECEIPT", from_id=doc["s4"], to_type="INVENTORY_TRANSACTION", to_id=s4, qty="999", amount_base="999")
        conflict_edge = await _insert_link(conn, tenant_id=tenant_a, link_type="LEDGER_SOURCE", from_type="CONSIGNMENT_TRANSFER", from_id=doc["cons"], to_type="INVENTORY_TRANSACTION", to_id=s5, qty="1", amount_base="1")

        # Legacy QUALITY_HOLD links: q1 agrees with the header; q2 has no header source; q3 conflicts.
        await _insert_link(conn, tenant_id=tenant_a, link_type=f"QUALITY_HOLD:{status['q1']}", from_type="quality.inspection", from_id=insp["q1"], to_type="inventory.transaction", to_id=q1, qty="3")
        await _insert_link(conn, tenant_id=tenant_a, link_type=f"QUALITY_HOLD:{status['q2']}", from_type="quality.inspection", from_id=insp["q2"], to_type="inventory.transaction", to_id=q2, qty="2")
        await _insert_link(conn, tenant_id=tenant_a, link_type=f"QUALITY_HOLD:{status['q3']}", from_type="quality.inspection", from_id=insp["q4"], to_type="inventory.transaction", to_id=q3, qty="1")

        # --- tenant B: one deterministic candidate, to prove --tenant scoping ---
        b1 = await _insert_txn(conn, tenant_id=tenant_b, sequence=1001, source_doc_type="ITEM_RECEIPT", source_doc_id=doc["b1"], total_qty_base="2", total_value_base="8")

        hold_before = await _hold_rows(conn)
        assert len(hold_before) == 3
        links_before = await _links(conn)
        assert len(links_before) == 5  # 2 pre-cutover ledger edges + 3 legacy hold links

        # ------------------------------------------------------------ gate before repair
        before = _gate_report(url, "--label", "before-backfill")
        assert before["summary"]["overall"] == "PASS"
        assert before["summary"]["gates_failed"] == 0
        r01_before = _check(before, "R-01")["metrics"]
        assert r01_before["legacy_unlinked_registered_source_txns"] == 6  # s1, r1, q1, q3, s5, b1
        assert r01_before["legacy_unlinked_reversal_txns"] == 2  # r1, rev_missing
        assert r01_before["legacy_unregistered_label_txns"] == 2  # s2 + untyped s3 (both unregistered)
        assert r01_before["legacy_unregistered_label_txns_with_source_id"] == 2
        assert r01_before["post_cutover_legacy_passthrough_reversals"] == 0
        r02_before = _check(before, "R-02")["metrics"]
        assert r02_before["inactive_codes"] == ["INVENTORY_DISTRIBUTION"]
        assert r02_before["inactive_code_transactions"] == 1
        r03_before = _check(before, "R-03")["metrics"]
        assert r03_before["pre_cutover_links"] == 5
        assert r03_before["unknown_link_family_links"] == 0  # QUALITY_HOLD:<status> is a known legacy family
        assert r03_before["bad_endpoint_links"] == 0
        assert r03_before["orphan_links"] == 3  # legacy hold links to non-existent inspection rows (report-only)

        # ------------------------------------------------------------ dry-run (default, read-only)
        dry = _backfill_json(url, "--tenant", str(tenant_a), "--label", "pre-repair")
        assert dry["mode"] == "dry-run"
        assert dry["read_only"]["enforced"] is True
        assert dry["read_only"]["observed_transaction_read_only"] == "on"
        assert dry["read_only"]["observed_default_transaction_read_only"] == "on"
        assert dry["read_only"]["writes_issued"] is False
        assert dry["filters"]["tenant"] == str(tenant_a)
        assert dry["filters"]["legacy_before"] == "2026-12-27T00:00:00+00:00"
        summary = dry["summary"]
        assert summary["transactions_before_cutover"] == 12
        assert summary["transactions_at_or_after_cutover"] == 0
        assert summary["source_labeled_transactions"] == 10  # s1..s5, r1 (inherited), q1, q3, inactive, type_only
        assert summary["reversal_transactions"] == 2  # r1, rev_missing
        assert summary["ledger_source_candidates"] == 3  # s1, r1, q1
        assert summary["ledger_reversal_candidates"] == 1  # r1
        assert summary["candidates_total"] == 4
        assert summary["would_insert"] == 4
        assert summary["inserted"] == 0
        assert summary["writes_attempted"] == 0
        assert summary["writes_committed"] == 0
        assert summary["already_linked"] == 0
        assert summary["skipped_total"] == 8
        assert summary["skipped_by_reason"] == {
            "ambiguous_conflicting_source_edge": 1,
            "ambiguous_quality_hold_header_conflict": 1,
            "existing_edge_value_mismatch": 1,
            "inactive_source_doc_type": 1,
            "quality_hold_link_without_source_header": 1,
            "reversal_original_missing": 1,
            "unregistered_source_doc_type": 1,
            "untyped_source_doc_id": 1,
        }
        assert summary["informational"] == {"type_only_label": 1}
        assert summary["needs_review"] is True
        assert summary["legacy_quality_hold_links"] == 3
        assert summary["legacy_quality_hold_targets"] == 3
        assert summary["legacy_quality_hold_consistent_with_header"] == 1
        assert summary["legacy_quality_hold_link_only_skipped"] == 1
        assert summary["legacy_quality_hold_retained_unchanged"] is True
        hold_metrics = dry["legacy_quality_hold"]
        assert hold_metrics["targets_with_header_source"] == 2
        assert hold_metrics["targets_without_header_source"] == 1
        assert hold_metrics["conflicts_with_header"] == 1
        assert hold_metrics["links_with_unexpected_endpoint"] == 0

        actions = {(a["kind"], a["transaction_id"]): a for a in dry["actions"]}
        assert set(actions) == {
            ("LEDGER_SOURCE", str(s1)),
            ("LEDGER_SOURCE", str(r1)),
            ("LEDGER_REVERSAL", str(r1)),
            ("LEDGER_SOURCE", str(q1)),
        }
        assert all(a["status"] == "planned" for a in actions.values())
        s1_action = actions[("LEDGER_SOURCE", str(s1))]
        assert s1_action["origin"] == "header"
        assert s1_action["from_type"] == "ITEM_RECEIPT" and s1_action["from_id"] == str(doc["s1"])
        assert s1_action["to_type"] == "INVENTORY_TRANSACTION" and s1_action["to_id"] == str(s1)
        assert s1_action["qty"] == "5" and s1_action["amount_base"] == "20"  # abs of -5/-20
        rev_action = actions[("LEDGER_REVERSAL", str(r1))]
        assert rev_action["from_type"] == "INVENTORY_TRANSACTION"
        assert rev_action["from_id"] == str(s1) and rev_action["to_id"] == str(r1)
        assert rev_action["qty"] == "5" and rev_action["amount_base"] == "20"
        q1_action = actions[("LEDGER_SOURCE", str(q1))]
        assert q1_action["origin"] == "quality_hold_header"
        assert q1_action["from_type"] == "quality.inspection" and q1_action["from_id"] == str(insp["q1"])
        assert q1_action["legacy_quality_hold_links"] == 1
        assert q1_action["qty"] == "3" and q1_action["amount_base"] == "15"

        skipped = {(s["kind"], s["transaction_id"]): s for s in dry["skipped"]}
        assert skipped[("LEDGER_SOURCE", str(s2))]["reason"] == "unregistered_source_doc_type"
        assert skipped[("LEDGER_SOURCE", str(s3))]["reason"] == "untyped_source_doc_id"
        assert skipped[("LEDGER_SOURCE", str(s4))]["reason"] == "existing_edge_value_mismatch"
        assert skipped[("LEDGER_SOURCE", str(s5))]["reason"] == "ambiguous_conflicting_source_edge"
        assert skipped[("LEDGER_SOURCE", str(q2))]["reason"] == "quality_hold_link_without_source_header"
        assert skipped[("LEDGER_SOURCE", str(q2))]["details"]["inspection_id"] == str(insp["q2"])
        assert skipped[("LEDGER_SOURCE", str(q3))]["reason"] == "ambiguous_quality_hold_header_conflict"
        assert skipped[("LEDGER_SOURCE", str(inactive))]["reason"] == "inactive_source_doc_type"
        assert skipped[("LEDGER_REVERSAL", str(rev_missing))]["reason"] == "reversal_original_missing"
        assert str(type_only) not in {s["transaction_id"] for s in dry["skipped"]}

        # Dry-run wrote nothing at all.
        assert await _links(conn) == links_before
        assert await _hold_rows(conn) == hold_before
        assert await _new_edges(conn, after=LEGACY_AT) == []

        # Tenant B dry-run sees only its own candidate; tenant A filter isolated the scopes above.
        dry_b = _backfill_json(url, "--tenant", str(tenant_b), "--label", "b")
        assert dry_b["summary"]["candidates_total"] == 1
        assert dry_b["summary"]["skipped_total"] == 0

        # ------------------------------------------------------------ apply (tenant A)
        applied = _backfill_json(url, "--tenant", str(tenant_a), "--apply", "--label", "repair-a")
        assert applied["mode"] == "apply"
        assert applied["read_only"]["enforced"] is False
        assert applied["read_only"]["committed"] is True
        assert applied["read_only"]["writes_issued"] is True
        a_summary = applied["summary"]
        assert a_summary["candidates_total"] == 4
        assert a_summary["inserted"] == 4
        assert a_summary["already_present"] == 0
        assert a_summary["writes_attempted"] == 4
        assert a_summary["writes_committed"] == 4
        assert a_summary["skipped_total"] == 8
        assert [a["status"] for a in applied["actions"]] == ["inserted", "inserted", "inserted", "inserted"]
        assert all(a["link_id"] for a in applied["actions"])

        new_edges = await _new_edges(conn, after=LEGACY_AT)
        assert len(new_edges) == 4
        assert {_edge_key(e) for e in new_edges} == {
            ("LEDGER_SOURCE", "ITEM_RECEIPT", str(doc["s1"]), "INVENTORY_TRANSACTION", str(s1), "5", "20"),
            ("LEDGER_SOURCE", "ITEM_RECEIPT", str(doc["s1"]), "INVENTORY_TRANSACTION", str(r1), "5", "20"),
            ("LEDGER_REVERSAL", "INVENTORY_TRANSACTION", str(s1), "INVENTORY_TRANSACTION", str(r1), "5", "20"),
            ("LEDGER_SOURCE", "quality.inspection", str(insp["q1"]), "INVENTORY_TRANSACTION", str(q1), "3", "15"),
        }
        assert {e["tenant_id"] for e in new_edges} == {tenant_a}
        # Ambiguous/skipped rows were not linked, and pre-existing edges were not rewritten.
        all_links = await _links(conn)
        assert len(all_links) == 9  # 5 legacy + 4 new
        for never_linked in (s2, s3, q2, q3, inactive, rev_missing, type_only, b1):
            assert str(never_linked) not in {str(e["to_id"]) for e in new_edges}, never_linked
        assert {str(e["id"]) for e in all_links} >= {str(stale_edge), str(conflict_edge)}
        # Legacy QUALITY_HOLD rows are retained verbatim (same ids, endpoints, qty, timestamps).
        assert await _hold_rows(conn) == hold_before

        # ------------------------------------------------------------ idempotency: second apply is a no-op
        second = _backfill_json(url, "--tenant", str(tenant_a), "--apply", "--label", "repair-a-again")
        s_summary = second["summary"]
        assert s_summary["candidates_total"] == 0
        assert s_summary["inserted"] == 0
        assert s_summary["already_present"] == 0
        assert s_summary["writes_attempted"] == 0
        assert s_summary["writes_committed"] == 0
        assert s_summary["already_linked"] == 4  # s1 source, r1 source, r1 reversal, q1 source
        assert s_summary["skipped_total"] == 8  # ambiguous/skipped rows remain reported, untouched
        assert second["actions"] == []
        assert len(await _links(conn)) == 9
        assert await _hold_rows(conn) == hold_before

        # ------------------------------------------------------------ tenant B apply (global scope now)
        global_dry = _backfill_json(url, "--label", "global-dry")
        assert global_dry["summary"]["candidates_total"] == 1
        assert global_dry["summary"]["already_linked"] == 4
        applied_b = _backfill_json(url, "--apply", "--label", "repair-b")
        assert applied_b["summary"]["inserted"] == 1
        assert applied_b["summary"]["already_linked"] == 4
        assert applied_b["summary"]["skipped_total"] == 8
        after_edges = await _links(conn)
        assert len(after_edges) == 10
        b_edges = [e for e in after_edges if e["tenant_id"] == tenant_b]
        assert len(b_edges) == 1
        assert _edge_key(b_edges[0]) == (
            "LEDGER_SOURCE",
            "ITEM_RECEIPT",
            str(doc["b1"]),
            "INVENTORY_TRANSACTION",
            str(b1),
            "2",
            "8",
        )

        # ------------------------------------------------------------ gate after repair
        after_gate = _gate_report(url, "--label", "after-backfill")
        assert after_gate["summary"]["overall"] == "PASS"
        assert after_gate["summary"]["gates"] == 8
        assert after_gate["summary"]["gates_passed"] == 8
        assert after_gate["summary"]["gate_failures"] == []
        assert after_gate["summary"]["gate_violations"] == 0
        p04 = _check(after_gate, "P-04")
        assert p04["status"] == "PASS" and p04["metrics"]["violations"] == 0
        assert p04["metrics"]["ledger_edges_checked"] == 5  # 4 tenant A + 1 tenant B backfilled edges
        p05 = _check(after_gate, "P-05")
        assert p05["status"] == "PASS" and p05["metrics"]["links_checked"] == 5
        assert p05["metrics"]["unknown_links"] == 0
        p07 = _check(after_gate, "P-07")
        assert p07["status"] == "PASS" and p07["metrics"]["links_checked"] == 5
        assert p07["metrics"]["violations"] == 0
        r01_after = _check(after_gate, "R-01")["metrics"]
        assert r01_after["legacy_unlinked_registered_source_txns"] == 2  # remaining ambiguous s5 + q3
        assert r01_after["legacy_unlinked_reversal_txns"] == 1  # only missing-original rev_missing remains
        assert r01_after["legacy_unregistered_label_txns"] == 2  # never fabricated/backfilled
        assert r01_after["legacy_unregistered_label_txns_with_source_id"] == 2
        assert r01_after["post_cutover_legacy_passthrough_reversals"] == 0
        r03_after = _check(after_gate, "R-03")["metrics"]
        assert r03_after["pre_cutover_links"] == 5  # legacy link rows unchanged; backfilled edges are post-cutover
        assert r03_after["orphan_links"] == 3
        assert _check(after_gate, "R-02")["metrics"]["inactive_codes"] == ["INVENTORY_DISTRIBUTION"]
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(base_dsn, db_name)


async def test_backfill_fresh_rebuild_is_a_noop_and_gate_is_clean() -> None:
    base_dsn = resolve_test_dsn()
    assert base_dsn, "PROVENANCE_TEST_DSN / TEST_DATABASE_URL required"
    db_name, url = await create_temp_db(base_dsn, prefix="inv_p4_prov_bfresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)

        dry = _backfill_json(url, "--label", "fresh-dry")
        assert dry["mode"] == "dry-run"
        assert dry["read_only"]["enforced"] is True
        assert dry["read_only"]["writes_issued"] is False
        assert dry["summary"]["transactions_before_cutover"] == 0
        assert dry["summary"]["candidates_total"] == 0
        assert dry["summary"]["would_insert"] == 0
        assert dry["summary"]["skipped_total"] == 0
        assert dry["summary"]["legacy_quality_hold_links"] == 0
        assert dry["summary"]["needs_review"] is False
        assert dry["actions"] == [] and dry["skipped"] == []

        applied = _backfill_json(url, "--apply", "--label", "fresh-apply")
        assert applied["mode"] == "apply"
        assert applied["summary"]["candidates_total"] == 0
        assert applied["summary"]["inserted"] == 0
        assert applied["summary"]["writes_attempted"] == 0
        assert applied["summary"]["writes_committed"] == 0
        assert await _links(conn) == []

        gate = _gate_report(url, "--label", "fresh-gate")
        assert gate["summary"]["overall"] == "PASS"
        assert gate["summary"]["gates"] == 8 and gate["summary"]["gates_passed"] == 8
        assert gate["summary"]["gate_violations"] == 0
        assert _check(gate, "P-01")["metrics"]["scope_transactions"] == 0
        assert _check(gate, "P-04")["metrics"]["ledger_edges_checked"] == 0
        r01 = _check(gate, "R-01")["metrics"]
        assert all(value == 0 for value in r01.values())
        assert _check(gate, "R-03")["metrics"]["pre_cutover_links"] == 0
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(base_dsn, db_name)


async def test_backfill_ignores_post_cutover_rows_unless_cutover_override() -> None:
    base_dsn = resolve_test_dsn()
    assert base_dsn, "PROVENANCE_TEST_DSN / TEST_DATABASE_URL required"
    db_name, url = await create_temp_db(base_dsn, prefix="inv_p4_prov_bcut")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        tenant = await _insert_tenant(conn, code="BFT-CUT")
        doc_id = uuid.uuid4()
        post_txn = await _insert_txn(
            conn,
            tenant_id=tenant,
            sequence=2001,
            source_doc_type="ITEM_RECEIPT",
            source_doc_id=doc_id,
            total_qty_base="4",
            total_value_base="16",
            created_at=POST_CUTOVER_AT,
        )

        # Default cutover (2026-12-27): the post-cutover row is not eligible for backfill at all.
        dry = _backfill_json(url, "--label", "cutover-default")
        assert dry["summary"]["transactions_before_cutover"] == 0
        assert dry["summary"]["transactions_at_or_after_cutover"] == 1
        assert dry["summary"]["candidates_total"] == 0
        assert dry["summary"]["skipped_total"] == 0
        applied = _backfill_json(url, "--apply", "--label", "cutover-default-apply")
        assert applied["summary"]["inserted"] == 0
        assert await _links(conn) == []

        # An explicit cutover override that puts the row before the cutover enables the repair.
        override = _backfill_json(
            url,
            "--legacy-before",
            "2026-12-28T00:00:00Z",
            "--label",
            "cutover-override",
        )
        assert override["filters"]["legacy_before"] == "2026-12-28T00:00:00+00:00"
        assert override["summary"]["transactions_before_cutover"] == 1
        assert override["summary"]["candidates_total"] == 1
        assert override["summary"]["ledger_source_candidates"] == 1
        applied_override = _backfill_json(
            url,
            "--legacy-before",
            "2026-12-28T00:00:00Z",
            "--apply",
            "--label",
            "cutover-override-apply",
        )
        assert applied_override["summary"]["inserted"] == 1
        edges = await _links(conn)
        assert len(edges) == 1
        assert _edge_key(edges[0]) == (
            "LEDGER_SOURCE",
            "ITEM_RECEIPT",
            str(doc_id),
            "INVENTORY_TRANSACTION",
            str(post_txn),
            "4",
            "16",
        )
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(base_dsn, db_name)
