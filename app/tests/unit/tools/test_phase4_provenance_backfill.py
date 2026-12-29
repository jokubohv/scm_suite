"""No-DB unit tests for tools/provenance_backfill.py (Phase 4 P4-3b residual backfill/repair).

Covers the pure classification rules (registered/active header source, reversal, legacy
``QUALITY_HOLD`` handling, ambiguity/no-auto-match skips), the read-only/write SQL guards, report
semantics (dry-run vs apply, truncation, human format), CLI defaults, and DSN redaction.
Real-Postgres dry-run/apply/idempotency/gate coverage lives in
``app/tests/integration/phase4/test_phase4_provenance_backfill.py``. Keep this module importable
without Postgres.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "provenance_backfill.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("provenance_backfill_under_test", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pb = _load_tool()

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
TXN = uuid.UUID("22222222-2222-2222-2222-222222222222")
DOC = uuid.UUID("33333333-3333-3333-3333-333333333333")
ORIG = uuid.UUID("44444444-4444-4444-4444-444444444444")
OTHER_DOC = uuid.UUID("55555555-5555-5555-5555-555555555555")
AT = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
CUTOVER = "2026-12-27T00:00:00+00:00"


def _txn(
    *,
    txn_id: uuid.UUID = TXN,
    source_doc_type: str | None = "ITEM_RECEIPT",
    source_doc_id: uuid.UUID | None = DOC,
    reversal_of_transaction_id: uuid.UUID | None = None,
    total_qty_base: object = Decimal("-5"),
    total_value_base: object = Decimal("-20"),
    original_exists: bool = False,
    transaction_type: str = "T-07",
) -> object:
    return pb.TransactionRow(
        tenant_id=TENANT,
        id=txn_id,
        transaction_type=transaction_type,
        source_doc_type=source_doc_type,
        source_doc_id=source_doc_id,
        reversal_of_transaction_id=reversal_of_transaction_id,
        total_qty_base=total_qty_base,
        total_value_base=total_value_base,
        created_at=AT,
        original_exists=original_exists,
    )


def _edge(
    *,
    link_type: str = "LEDGER_SOURCE",
    from_type: str = "ITEM_RECEIPT",
    from_id: uuid.UUID = DOC,
    to_type: str = "INVENTORY_TRANSACTION",
    to_id: uuid.UUID = TXN,
    qty: object = Decimal("5"),
    amount_base: object = Decimal("20"),
) -> object:
    return pb.ExistingEdge(
        link_type=link_type,
        from_type=from_type,
        from_id=from_id,
        to_type=to_type,
        to_id=to_id,
        qty=Decimal(str(qty)) if qty is not None else None,
        amount_base=Decimal(str(amount_base)) if amount_base is not None else None,
    )


def _hold(
    *,
    link_id: uuid.UUID | None = None,
    link_type: str = "QUALITY_HOLD:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    from_type: str = "quality.inspection",
    from_id: uuid.UUID = DOC,
    to_type: str = "inventory.transaction",
    to_id: uuid.UUID = TXN,
    qty: object = Decimal("3"),
) -> object:
    return pb.LegacyHoldLink(
        link_id=link_id or uuid.uuid4(),
        tenant_id=TENANT,
        link_type=link_type,
        from_type=from_type,
        from_id=from_id,
        to_type=to_type,
        to_id=to_id,
        qty=Decimal(str(qty)) if qty is not None else None,
    )


# --------------------------------------------------------------------------- CLI / config
def test_cli_defaults_to_read_only_dry_run_and_rejects_conflicting_modes() -> None:
    parser = pb.build_parser()
    default_args = parser.parse_args([])
    assert default_args.apply is False
    assert default_args.dry_run is False
    assert default_args.legacy_before == CUTOVER == pb.DEFAULT_LEGACY_BEFORE
    assert default_args.sample_limit == 20

    apply_args = parser.parse_args(["--apply", "--json"])
    assert apply_args.apply is True and apply_args.dry_run is False

    dry_args = parser.parse_args(["--dry-run"])
    assert dry_args.apply is False and dry_args.dry_run is True

    with pytest.raises(SystemExit):
        parser.parse_args(["--apply", "--dry-run"])


def test_legacy_before_parsing_and_default_cutover_matches_gate() -> None:
    assert pb._parse_legacy_before(None) == datetime(2026, 12, 27, tzinfo=UTC)
    assert pb._parse_legacy_before("2026-12-27T00:00:00Z") == datetime(2026, 12, 27, tzinfo=UTC)
    assert pb._parse_legacy_before("2026-12-27T05:00:00+05:00") == datetime(2026, 12, 27, tzinfo=UTC)
    naive = pb._parse_legacy_before("2026-12-27T00:00:00")
    assert naive == datetime(2026, 12, 27, tzinfo=UTC)
    with pytest.raises(pb.ToolError):
        pb._parse_legacy_before("not-a-timestamp")
    assert pb.DEFAULT_LEGACY_BEFORE == "2026-12-27T00:00:00+00:00"


def test_dsn_normalisation_and_redaction() -> None:
    raw = "postgresql+asyncpg://inventory:secret@127.0.0.1:55487/inventory_test"
    assert pb.normalise_dsn(raw) == "postgresql://inventory:secret@127.0.0.1:55487/inventory_test"
    assert pb.normalise_dsn("postgres://inventory:secret@127.0.0.1:55487/inventory_test") == (
        "postgresql://inventory:secret@127.0.0.1:55487/inventory_test"
    )
    redacted = pb.redact_dsn(raw)
    assert "secret" not in redacted
    assert redacted == "postgresql://inventory:***@127.0.0.1:55487/inventory_test"
    assert pb.redact_dsn("") == ""


def test_cli_usage_errors_exit_2_without_a_database() -> None:
    for args in (
        ["--apply", "--dry-run"],
        ["--dsn", "postgresql://inventory:inventory@127.0.0.1:1/none", "--legacy-before", "not-a-timestamp"],
        ["--dsn", "postgresql://inventory:inventory@127.0.0.1:1/none", "--tenant", "not-a-uuid"],
        ["--dsn", "postgresql://inventory:inventory@127.0.0.1:1/none", "--sample-limit", "101"],
    ):
        result = subprocess.run(
            [sys.executable, str(TOOL), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 2, (args, result.stdout, result.stderr)


# --------------------------------------------------------------------------- SQL guards
def test_read_only_sql_guard_allows_select_with_and_rejects_writes() -> None:
    assert pb.assert_read_only_sql("SELECT 1") == "SELECT 1"
    assert pb.assert_read_only_sql("  WITH x AS (SELECT 1 AS a) SELECT a FROM x; ") == (
        "WITH x AS (SELECT 1 AS a) SELECT a FROM x"
    )
    assert pb.assert_read_only_sql("SELECT 'UPDATE platform.document_link SET x = 1' AS text") == (
        "SELECT 'UPDATE platform.document_link SET x = 1' AS text"
    )
    for bad in (
        "UPDATE platform.document_link SET qty = 1",
        "INSERT INTO platform.document_link VALUES (1)",
        "DELETE FROM platform.document_link",
        "ALTER TABLE platform.document_link DROP COLUMN x",
        "SELECT 1; DELETE FROM platform.document_link",
        "SELECT 1; SELECT 2",
        "SET default_transaction_read_only = off",
        "BEGIN; SELECT 1",
        "",
    ):
        with pytest.raises(ValueError):
            pb.assert_read_only_sql(bad)


def test_write_guard_allows_only_the_single_backfill_insert() -> None:
    expected = pb.INSERT_LINK_SQL.strip()
    assert pb.assert_backfill_insert_sql(pb.INSERT_LINK_SQL) == expected
    assert pb.assert_backfill_insert_sql(pb.INSERT_LINK_SQL.strip() + ";") == expected
    assert pb.assert_backfill_insert_sql(pb.INSERT_LINK_SQL).endswith("RETURNING id")
    for bad in (
        "",
        "DELETE FROM platform.document_link",
        "UPDATE platform.document_link SET qty = 0",
        "INSERT INTO platform.document_link (id) VALUES ($1)",
        pb.INSERT_LINK_SQL.replace("ON CONFLICT (tenant_id, link_type, from_type, from_id, to_type, to_id) DO NOTHING", ""),
        pb.INSERT_LINK_SQL + "; DELETE FROM platform.document_link",
    ):
        with pytest.raises(ValueError):
            pb.assert_backfill_insert_sql(bad)
    # The single allowed write is idempotent by natural key and touches only platform.document_link.
    assert "platform.document_link" in pb.INSERT_LINK_SQL
    assert "ON CONFLICT" in pb.INSERT_LINK_SQL and "DO NOTHING" in pb.INSERT_LINK_SQL
    assert "DELETE" not in pb.INSERT_LINK_SQL and "UPDATE" not in pb.INSERT_LINK_SQL


# --------------------------------------------------------------------------- source classification
def test_active_registered_header_source_is_a_deterministic_candidate_with_abs_totals() -> None:
    result = pb.classify_source_transaction(_txn(), registry={"ITEM_RECEIPT": True}, edges=[])
    assert result.status == "candidate"
    assert result.candidate is not None
    candidate = result.candidate
    assert candidate.kind == "LEDGER_SOURCE"
    assert candidate.origin == "header"
    assert candidate.from_type == "ITEM_RECEIPT"
    assert candidate.from_id == DOC
    assert candidate.to_type == "INVENTORY_TRANSACTION"
    assert candidate.to_id == TXN
    # Header totals are negative; the edge carries non-negative absolute values (P-04 semantics).
    assert candidate.qty == Decimal("5")
    assert candidate.amount_base == Decimal("20")
    assert candidate.legacy_quality_hold_links == 0


def test_existing_matching_edge_is_already_linked_and_no_candidate_is_planned() -> None:
    result = pb.classify_source_transaction(
        _txn(), registry={"ITEM_RECEIPT": True}, edges=[_edge()]
    )
    assert result.status == "already_linked"
    assert result.candidate is None
    assert result.info_reason == "existing_ledger_source_edge"


def test_source_classification_reports_instead_of_inventing_links() -> None:
    # Inactive registered code -> reported, never backfilled.
    result = pb.classify_source_transaction(_txn(source_doc_type="SALES_ORDER"), registry={"SALES_ORDER": False}, edges=[])
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "inactive_source_doc_type"
    assert result.candidate is None

    # Unregistered free-text label -> reported; no registry row is fabricated.
    result = pb.classify_source_transaction(_txn(source_doc_type="LEGACY_FREE_TEXT"), registry={"ITEM_RECEIPT": True}, edges=[])
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "unregistered_source_doc_type"
    assert result.skip.details is None

    # source_doc_id without a source_doc_type -> reported, never typed by guessing.
    result = pb.classify_source_transaction(_txn(source_doc_type=None), registry={"ITEM_RECEIPT": True}, edges=[])
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "untyped_source_doc_id"

    # Type-only legacy labels require no edge and are informational only.
    registered = pb.classify_source_transaction(_txn(source_doc_id=None), registry={"ITEM_RECEIPT": True}, edges=[])
    assert registered.status == "informational"
    assert registered.info_reason == "type_only_label"
    assert registered.candidate is None and registered.skip is None
    unregistered = pb.classify_source_transaction(
        _txn(source_doc_type="LEGACY_FREE_TEXT", source_doc_id=None), registry={"ITEM_RECEIPT": True}, edges=[]
    )
    assert unregistered.status == "informational"
    assert unregistered.info_reason == "type_only_unregistered_label"


def test_source_ambiguity_and_edge_conflicts_are_reported_never_auto_resolved() -> None:
    # Existing matching edge with stale qty/amount -> append-only rows are never rewritten.
    mismatch = pb.classify_source_transaction(
        _txn(), registry={"ITEM_RECEIPT": True}, edges=[_edge(qty=Decimal("999"), amount_base=Decimal("999"))]
    )
    assert mismatch.status == "skipped" and mismatch.skip is not None
    assert mismatch.skip.reason == "existing_edge_value_mismatch"
    assert mismatch.skip.details is not None
    assert mismatch.skip.details["edge_qty"] == Decimal("999")
    assert mismatch.skip.details["header_qty"] == Decimal("5")

    # Existing LEDGER_SOURCE edge from a different source -> ambiguous conflict, not a second edge.
    conflict = pb.classify_source_transaction(
        _txn(),
        registry={"ITEM_RECEIPT": True, "CONSIGNMENT_TRANSFER": True},
        edges=[_edge(from_type="CONSIGNMENT_TRANSFER", from_id=OTHER_DOC)],
    )
    assert conflict.status == "skipped" and conflict.skip is not None
    assert conflict.skip.reason == "ambiguous_conflicting_source_edge"
    assert conflict.skip.details == {"existing_source_edges": 1}

    # Wrong to_type on the existing edge is also a conflict (not silently ignored).
    wrong_target = pb.classify_source_transaction(
        _txn(), registry={"ITEM_RECEIPT": True}, edges=[_edge(to_type="inventory.transaction")]
    )
    assert wrong_target.status == "skipped" and wrong_target.skip is not None
    assert wrong_target.skip.reason == "ambiguous_conflicting_source_edge"

    # More than one matching edge (natural key corrupted) -> ambiguous, never duplicate.
    multiple = pb.classify_source_transaction(
        _txn(), registry={"ITEM_RECEIPT": True}, edges=[_edge(), _edge()]
    )
    assert multiple.status == "skipped" and multiple.skip is not None
    assert multiple.skip.reason == "ambiguous_multiple_source_edges"


# --------------------------------------------------------------------------- QUALITY_HOLD handling
def test_quality_hold_header_with_agreeing_legacy_hold_link_is_deterministic() -> None:
    txn = _txn(
        transaction_type="T-30",
        source_doc_type="quality.inspection",
        source_doc_id=DOC,
        total_qty_base=Decimal("-3"),
        total_value_base=Decimal("-15"),
    )
    hold = _hold(from_id=DOC, to_id=TXN)
    result = pb.classify_source_transaction(
        txn,
        registry={"quality.inspection": True},
        edges=[],
        hold_links=[hold, _hold(from_id=DOC, to_id=TXN, link_type="QUALITY_HOLD:hold-status-2")],
    )
    assert result.status == "candidate"
    assert result.candidate is not None
    assert result.candidate.origin == "quality_hold_header"
    assert result.candidate.from_type == "quality.inspection"
    assert result.candidate.from_id == DOC
    assert result.candidate.legacy_quality_hold_links == 2
    assert result.candidate.qty == Decimal("3") and result.candidate.amount_base == Decimal("15")
    assert "retained unchanged" in (result.candidate.note or "")


def test_quality_hold_header_conflicts_are_not_auto_linked() -> None:
    txn = _txn(transaction_type="T-30", source_doc_type="quality.inspection", source_doc_id=DOC)
    different_inspection = _hold(from_id=OTHER_DOC)
    result = pb.classify_source_transaction(
        txn,
        registry={"quality.inspection": True, "ITEM_RECEIPT": True},
        edges=[],
        hold_links=[different_inspection],
    )
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "ambiguous_quality_hold_header_conflict"
    assert result.skip.details is not None
    assert result.skip.details["header_source_doc_id"] == DOC

    non_quality_header = pb.classify_source_transaction(
        _txn(source_doc_type="ITEM_RECEIPT", source_doc_id=DOC),
        registry={"quality.inspection": True, "ITEM_RECEIPT": True},
        edges=[],
        hold_links=[_hold(from_id=DOC)],
    )
    assert non_quality_header.status == "skipped" and non_quality_header.skip is not None
    assert non_quality_header.skip.reason == "ambiguous_quality_hold_header_conflict"


def test_quality_hold_link_only_without_header_source_is_reported_not_inferred() -> None:
    txn = _txn(transaction_type="T-30", source_doc_type=None, source_doc_id=None)
    hold = _hold(from_id=DOC, to_id=TXN)
    result = pb.classify_quality_hold_link_only(txn, hold_links=[hold], edges=[])
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "quality_hold_link_without_source_header"
    assert result.skip.details is not None
    assert result.skip.details["inspection_id"] == str(DOC)
    assert result.candidate is None

    # Multiple distinct inspection sources -> ambiguous, not guessed.
    ambiguous = pb.classify_quality_hold_link_only(
        txn, hold_links=[hold, _hold(from_id=OTHER_DOC, to_id=TXN)], edges=[]
    )
    assert ambiguous.status == "skipped" and ambiguous.skip is not None
    assert ambiguous.skip.reason == "ambiguous_quality_hold_link"
    assert ambiguous.skip.details is not None and ambiguous.skip.details["hold_from_id_count"] == 2

    # Unexpected endpoint type -> ambiguous, not guessed.
    unexpected = pb.classify_quality_hold_link_only(
        txn, hold_links=[_hold(from_type="SOMETHING_ELSE", to_id=TXN)], edges=[]
    )
    assert unexpected.status == "skipped" and unexpected.skip is not None
    assert unexpected.skip.reason == "ambiguous_quality_hold_link"

    # A link-only row that already has the matching LEDGER_SOURCE edge is already linked (no write).
    already = pb.classify_quality_hold_link_only(
        txn,
        hold_links=[hold],
        edges=[_edge(from_type="quality.inspection", from_id=DOC, to_id=TXN)],
    )
    assert already.status == "already_linked"
    assert already.candidate is None
    assert pb.classify_quality_hold_link_only(txn, hold_links=[], edges=[]).info_reason == (
        "no_legacy_quality_hold_link"
    )


# --------------------------------------------------------------------------- reversal classification
def test_reversal_candidate_has_original_to_reversal_endpoints_and_abs_totals() -> None:
    txn = _txn(
        source_doc_type=None,
        source_doc_id=None,
        reversal_of_transaction_id=ORIG,
        original_exists=True,
        total_qty_base=Decimal("5"),
        total_value_base=Decimal("20"),
    )
    result = pb.classify_reversal_transaction(txn, edges=[])
    assert result.status == "candidate" and result.candidate is not None
    candidate = result.candidate
    assert candidate.kind == "LEDGER_REVERSAL"
    assert candidate.from_type == "INVENTORY_TRANSACTION" and candidate.from_id == ORIG
    assert candidate.to_type == "INVENTORY_TRANSACTION" and candidate.to_id == TXN
    assert candidate.qty == Decimal("5") and candidate.amount_base == Decimal("20")
    assert candidate.origin == "header"


def test_reversal_missing_original_and_self_reference_are_reported() -> None:
    missing = pb.classify_reversal_transaction(
        _txn(source_doc_type=None, source_doc_id=None, reversal_of_transaction_id=ORIG, original_exists=False),
        edges=[],
    )
    assert missing.status == "skipped" and missing.skip is not None
    assert missing.skip.reason == "reversal_original_missing"

    self_ref = pb.classify_reversal_transaction(
        _txn(
            source_doc_type=None,
            source_doc_id=None,
            reversal_of_transaction_id=TXN,
            original_exists=True,
        ),
        edges=[],
    )
    assert self_ref.status == "skipped" and self_ref.skip is not None
    assert self_ref.skip.reason == "reversal_self_reference"

    no_reversal = pb.classify_reversal_transaction(_txn(source_doc_type=None, source_doc_id=None), edges=[])
    assert no_reversal.status == "informational"
    assert no_reversal.info_reason == "no_reversal_link"


def test_reversal_existing_edge_and_ambiguity_rules() -> None:
    txn = _txn(source_doc_type=None, source_doc_id=None, reversal_of_transaction_id=ORIG, original_exists=True)
    existing = _edge(
        link_type="LEDGER_REVERSAL",
        from_type="INVENTORY_TRANSACTION",
        from_id=ORIG,
        to_type="INVENTORY_TRANSACTION",
        to_id=TXN,
    )
    assert pb.classify_reversal_transaction(txn, edges=[existing]).status == "already_linked"

    mismatch = _edge(
        link_type="LEDGER_REVERSAL",
        from_type="INVENTORY_TRANSACTION",
        from_id=ORIG,
        to_type="INVENTORY_TRANSACTION",
        to_id=TXN,
        qty=Decimal("1"),
        amount_base=Decimal("1"),
    )
    result = pb.classify_reversal_transaction(txn, edges=[mismatch])
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "existing_edge_value_mismatch"

    conflict = _edge(
        link_type="LEDGER_REVERSAL",
        from_type="INVENTORY_TRANSACTION",
        from_id=OTHER_DOC,
        to_type="INVENTORY_TRANSACTION",
        to_id=TXN,
    )
    result = pb.classify_reversal_transaction(txn, edges=[conflict])
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "ambiguous_conflicting_reversal_edge"

    result = pb.classify_reversal_transaction(txn, edges=[existing, existing])
    assert result.status == "skipped" and result.skip is not None
    assert result.skip.reason == "ambiguous_multiple_reversal_edges"


# --------------------------------------------------------------------------- report semantics
def _plan(
    *,
    source: bool = True,
    reversal: bool = True,
    skips: list[object] | None = None,
    already_linked: list[dict] | None = None,
    informational: dict | None = None,
) -> object:
    candidates = []
    if source:
        candidates.append(
            pb.EdgeCandidate(
                kind="LEDGER_SOURCE",
                origin="header",
                tenant_id=TENANT,
                transaction_id=TXN,
                transaction_type="T-07",
                created_at=AT,
                source_doc_type="ITEM_RECEIPT",
                source_doc_id=DOC,
                reversal_of_transaction_id=None,
                link_type="LEDGER_SOURCE",
                from_type="ITEM_RECEIPT",
                from_id=DOC,
                to_type="INVENTORY_TRANSACTION",
                to_id=TXN,
                qty=Decimal("5"),
                amount_base=Decimal("20"),
            )
        )
    if reversal:
        candidates.append(
            pb.EdgeCandidate(
                kind="LEDGER_REVERSAL",
                origin="header",
                tenant_id=TENANT,
                transaction_id=TXN,
                transaction_type="T-07",
                created_at=AT,
                source_doc_type=None,
                source_doc_id=None,
                reversal_of_transaction_id=ORIG,
                link_type="LEDGER_REVERSAL",
                from_type="INVENTORY_TRANSACTION",
                from_id=ORIG,
                to_type="INVENTORY_TRANSACTION",
                to_id=TXN,
                qty=Decimal("5"),
                amount_base=Decimal("20"),
            )
        )
    return pb.BackfillPlan(
        scope={
            "transactions_before_cutover": 3,
            "transactions_at_or_after_cutover": 0,
            "source_labeled_before_cutover": 2,
            "reversals_before_cutover": 1,
        },
        candidates=candidates,
        skipped=list(skips or []),
        already_linked=list(already_linked or []),
        informational=dict(informational or {"type_only_label": 1}),
        legacy_quality_hold={
            "links_total": 1,
            "target_transactions": 1,
            "targets_with_header_source": 1,
            "targets_without_header_source": 0,
            "consistent_with_header": 1,
            "conflicts_with_header": 0,
            "link_only_skipped": 0,
            "links_with_unexpected_endpoint": 0,
            "retained_unchanged": True,
            "note": "note",
        },
        registry={"codes_present": 35, "active": 35, "inactive": []},
    )


def _skip(reason: str = "unregistered_source_doc_type") -> object:
    return pb.SkipRecord(
        kind="LEDGER_SOURCE",
        reason=reason,
        tenant_id=TENANT,
        transaction_id=TXN,
        transaction_type="T-07",
        source_doc_type="LEGACY_FREE_TEXT",
        source_doc_id=DOC,
        detail="reported only",
        details={"example": Decimal("1")} if reason == "existing_edge_value_mismatch" else None,
    )


def _report(plan: object, *, mode: str = "dry-run", apply_results: list | None = None, sample_limit: int = 20) -> dict:
    return pb.build_report(
        plan,
        mode=mode,
        label="unit",
        dsn_redacted="postgresql://inventory:***@127.0.0.1:55487/inventory_test",
        database={"database": "inventory_test", "server_version": "16"},
        read_only={"enforced": True, "observed_transaction_read_only": "on", "writes_issued": False}
        if mode == "dry-run"
        else {"enforced": False, "mode": "apply", "committed": True, "writes_issued": True},
        filters={"legacy_before": CUTOVER, "tenant": None, "sample_limit": sample_limit, "mode": mode},
        apply_results=apply_results,
        sample_limit=sample_limit,
    )


def test_dry_run_report_is_read_only_and_never_claims_writes() -> None:
    report = _report(_plan(skips=[_skip()], already_linked=[{"kind": "LEDGER_SOURCE"}]))
    assert report["schema"] == "inventory-provenance-backfill/1"
    assert report["mode"] == "dry-run"
    assert report["ok"] is True
    assert pb.report_exit_code(report) == 0
    assert report["read_only"]["enforced"] is True
    assert report["read_only"]["writes_issued"] is False
    summary = report["summary"]
    assert summary["candidates_total"] == 2
    assert summary["ledger_source_candidates"] == 1
    assert summary["ledger_reversal_candidates"] == 1
    assert summary["would_insert"] == 2
    assert summary["inserted"] == 0
    assert summary["already_present"] == 0
    assert summary["writes_attempted"] == 0
    assert summary["writes_committed"] == 0
    assert summary["already_linked"] == 1
    assert summary["skipped_total"] == 1
    assert summary["skipped_by_reason"] == {"unregistered_source_doc_type": 1}
    assert summary["needs_review"] is True
    assert [action["status"] for action in report["actions"]] == ["planned", "planned"]
    assert report["actions"][0]["from_type"] == "ITEM_RECEIPT"
    assert report["skipped"][0]["reason"] == "unregistered_source_doc_type"
    # Decimal/UUID/datetime values are JSON-safe.
    encoded = json.loads(json.dumps(report, sort_keys=True))
    assert encoded["actions"][0]["qty"] == "5"
    assert encoded["actions"][0]["transaction_id"] == str(TXN)

    human = pb.format_human(report)
    assert "mode=dry-run" in human
    assert "dry-run: would_insert=2" in human
    assert "legacy QUALITY_HOLD links: total=1" in human
    assert "retained_unchanged=True" in human
    assert "[planned] LEDGER_SOURCE" in human
    assert "[skipped:unregistered_source_doc_type]" in human
    assert "Summary: mode=dry-run candidates=2 inserted=0 would_insert=2 skipped=1" in human


def test_apply_report_counts_inserted_and_already_present() -> None:
    plan = _plan(skips=[_skip()])
    results = [
        {"candidate": plan.candidates[0], "link_id": uuid.uuid4(), "status": "inserted"},
        {"candidate": plan.candidates[1], "link_id": None, "status": "already_present"},
    ]
    report = _report(plan, mode="apply", apply_results=results)
    assert report["mode"] == "apply"
    assert report["read_only"]["enforced"] is False
    summary = report["summary"]
    assert summary["inserted"] == 1
    assert summary["already_present"] == 1
    assert summary["would_insert"] == 0
    assert summary["writes_attempted"] == 2
    assert summary["writes_committed"] == 1
    assert [action["status"] for action in report["actions"]] == ["inserted", "already_present"]
    assert report["actions"][0]["link_id"] is not None
    assert report["actions"][1]["link_id"] is None
    human = pb.format_human(report)
    assert "mode=apply" in human
    assert "apply: inserted=1 already_present=1 writes_committed=1" in human
    assert "[inserted] LEDGER_SOURCE" in human
    assert "[already_present] LEDGER_REVERSAL" in human

    with pytest.raises(ValueError):
        pb.build_report(
            plan,
            mode="dry-run",
            label="bad",
            dsn_redacted="",
            database={},
            read_only={},
            filters={},
            apply_results=results,
        )


def test_report_truncates_samples_and_handles_fresh_rebuild_noop() -> None:
    plan = _plan(skips=[_skip("unregistered_source_doc_type"), _skip("existing_edge_value_mismatch")])
    truncated = _report(plan, sample_limit=1)
    assert truncated["actions_total"] == 2
    assert len(truncated["actions"]) == 1
    assert truncated["actions_truncated"] is True
    assert truncated["skipped_total"] == 2
    assert len(truncated["skipped"]) == 1
    assert truncated["skipped_truncated"] is True
    assert truncated["summary"]["skipped_by_reason"] == {
        "existing_edge_value_mismatch": 1,
        "unregistered_source_doc_type": 1,
    }

    fresh = _report(_plan(source=False, reversal=False, informational={}))
    assert fresh["summary"]["candidates_total"] == 0
    assert fresh["summary"]["would_insert"] == 0
    assert fresh["summary"]["writes_committed"] == 0
    assert fresh["summary"]["skipped_total"] == 0
    assert fresh["summary"]["needs_review"] is False
    assert fresh["actions"] == [] and fresh["skipped"] == []
    assert fresh["ok"] is True
    assert "Summary: mode=dry-run candidates=0 inserted=0 would_insert=0 skipped=0" in pb.format_human(fresh)


def test_skip_payload_is_json_safe() -> None:
    report = _report(_plan(skips=[_skip("existing_edge_value_mismatch")]))
    skip = report["skipped"][0]
    assert skip["details"] == {"example": "1"}
    assert skip["detail"] == "reported only"
    encoded = json.loads(json.dumps(report, sort_keys=True))
    assert encoded["skipped"][0]["transaction_id"] == str(TXN)
