"""F2/F7 pure tests: canonical posting-rule/account mapping + finance-intent row building."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.modules.inventory_ledger.errors import LedgerError
from app.modules.inventory_ledger.finance_intents import (
    UNSPECIFIED_SOURCE_DOC_TYPE,
    build_intent_rows,
    is_suppressed,
    resolve_gl_profile,
)


def _profile(posting_type: str, movement_type: str = "RECEIPT", **kwargs):
    return resolve_gl_profile(posting_type=posting_type, movement_type=movement_type, **kwargs)


@pytest.mark.parametrize(
    ("posting_type", "movement_type", "rule", "asset", "offset"),
    [
        ("T-01", "RECEIPT", "RCPT", "ASSET", "ACCRUED_PURCHASES"),
        ("T-02", "REVERSAL", "RCPT_REV", "ASSET", "ACCRUED_PURCHASES"),
        ("T-03", "VENDOR_RETURN", "VRET", "ASSET", "ACCRUED_PURCHASES"),
        ("T-07", "ADJUSTMENT", "ADJ", "ASSET", "INVENTORY_ADJUSTMENT"),
        ("T-08", "WORKSHEET", "ADJ", "ASSET", "INVENTORY_ADJUSTMENT"),
        ("T-09", "TRANSFER", "XFRMEMO", "ASSET", "ASSET"),
        ("T-10", "TO_FULFILLMENT", "XFROUT", "ASSET", "IN_TRANSIT"),
        ("T-11", "TO_RECEIPT", "XFRIN", "ASSET", "IN_TRANSIT"),
        ("T-12", "FULFILLMENT", "COGS", "ASSET", "COGS"),
        ("T-13", "RETURN", "RET", "ASSET", "COGS"),
        ("T-14", "KIT_FULFILLMENT", "COGS", "ASSET", "COGS"),
        ("T-15", "ASSEMBLY_BUILD", "BLD", "ASSET", "ASSET"),
        ("T-16", "ASSEMBLY_UNBUILD", "UNBLD", "ASSET", "ASSET"),
        ("T-20", "COUNT_VARIANCE", "CNTVAR", "ASSET", "COUNT_VARIANCE"),
        ("T-21", "CONSIGNED_RECEIPT", "CONSRCPT", "CONSIGNED_INVENTORY", "CONSIGNED_OFFSET"),
        ("T-23", "CONSIGNED_ADJUST", "CONSADJ", "CONSIGNED_INVENTORY", "CONSIGNED_ADJUSTMENT"),
        ("T-24", "REVALUATION", "STDREVAL", "ASSET", "INVENTORY_REVALUATION"),
        ("T-25", "COGS_ADJUST", "COGSADJ", "ASSET", "COGS_ADJUSTMENT"),
        ("T-26", "LANDED_COST", "LANDED", "ASSET", "ACCRUED_LANDED_COST"),
        ("T-27", "LANDED_COST", "LANDEDEST", "ASSET", "ACCRUED_LANDED_COST"),
    ],
)
def test_canonical_posting_rule_and_account_map(
    posting_type: str, movement_type: str, rule: str, asset: str, offset: str
) -> None:
    profile = _profile(posting_type, movement_type)
    assert profile is not None
    assert profile.posting_rule_id == rule
    assert profile.asset_account_ref == asset
    assert profile.offset_account_ref == offset
    assert profile.suppress is False


def test_t28_dropship_profile_uses_cogs_and_accrued_purchases() -> None:
    profile = _profile("T-28", "DROP_SHIP")
    assert profile is not None
    # T-28 is a value-only VARIANCE movement: the engine's variance account is the COGS debit side
    # and the offset account is the accrued-purchases credit side.
    assert profile.posting_rule_id == "DROPSHIP"
    assert profile.variance_account_ref == "COGS"
    assert profile.offset_account_ref == "ACCRUED_PURCHASES"


def test_t22_consigned_ownership_profile_depends_on_leg_ownership() -> None:
    owned = resolve_gl_profile(posting_type="T-22", movement_type="CONSIGNED_OWNERSHIP", ownership="OWNED")
    consigned = resolve_gl_profile(
        posting_type="T-22", movement_type="CONSIGNED_OWNERSHIP", ownership="CONSIGNED"
    )
    assert owned is not None and owned.posting_rule_id == "CONSOWN"
    assert (owned.asset_account_ref, owned.offset_account_ref) == ("ASSET", "ACCOUNTS_PAYABLE")
    assert consigned is not None and consigned.posting_rule_id == "CONSOWN"
    assert (consigned.asset_account_ref, consigned.offset_account_ref) == (
        "CONSIGNED_INVENTORY",
        "CONSIGNED_OFFSET",
    )


def test_f7_wip_rule_mapping_t17_t18_t19_and_backflush_component_lines() -> None:
    t17 = resolve_gl_profile(posting_type="T-17", movement_type="WIP_ISSUE")
    assert t17 is not None
    assert t17.posting_rule_id == "WIPISS"
    assert (t17.asset_account_ref, t17.offset_account_ref) == ("ASSET", "WIP_ASSET")

    # T-18 completion line.
    fg = resolve_gl_profile(posting_type="T-18", movement_type="WIP_COMPLETION")
    assert fg is not None
    assert fg.posting_rule_id == "WIPCMP"
    assert (fg.asset_account_ref, fg.offset_account_ref) == ("ASSET", "WIP_ASSET")

    # T-18 backflush component line keeps line-level movement_type=WIP_ISSUE (F7 design note) and
    # therefore maps to WIPISS, never generic RCPT/COGS.
    backflush = resolve_gl_profile(posting_type="T-18", movement_type="WIP_ISSUE")
    assert backflush is not None
    assert backflush.posting_rule_id == "WIPISS"
    assert (backflush.asset_account_ref, backflush.offset_account_ref) == ("ASSET", "WIP_ASSET")

    # T-19 value-only close.
    close = resolve_gl_profile(posting_type="T-19", movement_type="COST_ONLY")
    assert close is not None
    assert close.posting_rule_id == "WIPCLS"
    assert (close.asset_account_ref, close.offset_account_ref) == ("WIP_ASSET", "PRODUCTION_VARIANCE")

    # Reversal of a T-18 backflush component line recovers the original WIP_ISSUE movement type.
    reverted_component = resolve_gl_profile(
        posting_type="T-18", movement_type="REVERSAL", reversal_of_movement_type="WIP_ISSUE"
    )
    assert reverted_component is not None and reverted_component.posting_rule_id == "WIPISS"
    reverted_fg = resolve_gl_profile(
        posting_type="T-18", movement_type="REVERSAL", reversal_of_movement_type="WIP_COMPLETION"
    )
    assert reverted_fg is not None and reverted_fg.posting_rule_id == "WIPCMP"


def test_t29_t30_are_suppressed_and_unknown_posting_type_has_no_override() -> None:
    for posting_type in ("T-29", "T-30"):
        profile = _profile(posting_type, "BIN_TRANSFER")
        assert profile is not None and is_suppressed(profile)
        assert profile.posting_rule_id is None
    # Direct adapter/engine callers without a posting type get no override (engine defaults).
    assert resolve_gl_profile(posting_type=None, movement_type="RECEIPT") is None


def test_t10_t11_in_transit_leg_is_suppressed_and_on_hand_leg_keeps_rule() -> None:
    """P1-P2-01: only the ON_HAND leg of T-10/T-11 emits XFROUT/XFRIN.

    The paired IN_TRANSIT leg is still valued by costing but suppressed at the GL boundary, so
    T-10 nets Dr IN_TRANSIT / Cr ASSET and T-11 nets Dr ASSET / Cr IN_TRANSIT once (FS-04 §5.18).
    """
    for posting_type, movement_type, rule in (
        ("T-10", "TO_FULFILLMENT", "XFROUT"),
        ("T-11", "TO_RECEIPT", "XFRIN"),
    ):
        on_hand = resolve_gl_profile(
            posting_type=posting_type, movement_type=movement_type, qty_class="ON_HAND"
        )
        assert on_hand is not None and not is_suppressed(on_hand)
        assert on_hand.posting_rule_id == rule
        assert (on_hand.asset_account_ref, on_hand.offset_account_ref) == ("ASSET", "IN_TRANSIT")
        transit = resolve_gl_profile(
            posting_type=posting_type, movement_type=movement_type, qty_class="IN_TRANSIT"
        )
        assert transit is not None and is_suppressed(transit)
        assert transit.posting_rule_id is None
        # Reversal lines keep their original qty_class: the reversed IN_TRANSIT leg is suppressed
        # and the ON_HAND leg keeps the same rule (direction comes from the signed value).
        reversed_transit = resolve_gl_profile(
            posting_type=posting_type, movement_type="REVERSAL", qty_class="IN_TRANSIT"
        )
        assert reversed_transit is not None and is_suppressed(reversed_transit)
        reversed_on_hand = resolve_gl_profile(
            posting_type=posting_type, movement_type="REVERSAL", qty_class="ON_HAND"
        )
        assert reversed_on_hand is not None and not is_suppressed(reversed_on_hand)
        assert reversed_on_hand.posting_rule_id == rule
    # Other posting types unaffected by qty_class (T-09 transfer is still XFRMEMO on every leg).
    t09 = resolve_gl_profile(posting_type="T-09", movement_type="TRANSFER", qty_class="IN_TRANSIT")
    assert t09 is not None and not is_suppressed(t09) and t09.posting_rule_id == "XFRMEMO"


def _movement(**overrides):
    base = {
        "_line_id": uuid.uuid4(),
        "line_number": 1,
        "item_id": uuid.uuid4(),
        "location_id": uuid.uuid4(),
        "inventory_status_id": uuid.uuid4(),
        "ownership": "OWNED",
        "qty_class": "ON_HAND",
        "uom_id": None,
        "qty_uom": Decimal("2"),
        "qty_base": Decimal("2"),
        "value_base": Decimal("20"),
        "unit_cost": Decimal("10"),
        "movement_type": "RECEIPT",
        "movement_direction": "IN",
        "class_ref": "CLASS-A",
        "department_ref": "DEPT-1",
        "subsidiary_ref": "SUB-1",
        "cost_estimated": False,
    }
    base.update(overrides)
    return base


def _entries(*movements_and_intents):
    return [{"movement": movement, "intents": intents} for movement, intents in movements_and_intents]


def _row_kwargs(**overrides):
    base = {
        "tenant_id": uuid.uuid4(),
        "transaction_id": uuid.uuid4(),
        "ledger_sequence": 7,
        "idempotency_key": "posting-key-1",
        "posting_type": "T-01",
        "transaction_date": date(2026, 1, 15),
        "currency_code": "USD",
        "exchange_rate": Decimal("1"),
        "source_doc_type": "ITEM_RECEIPT",
        "source_doc_id": uuid.uuid4(),
    }
    base.update(overrides)
    return base


def test_build_intent_rows_populates_all_fields_deterministically() -> None:
    movement = _movement()
    entries = _entries(
        (
            movement,
            [
                {"posting_rule_id": "RCPT", "account_ref": "ASSET", "debit": Decimal("20"), "credit": Decimal("0"), "dimensions": {"project": "P1"}},
                {"posting_rule_id": "RCPT", "account_ref": "ACCRUED_PURCHASES", "debit": Decimal("0"), "credit": Decimal("20")},
            ],
        )
    )
    rows = build_intent_rows(**_row_kwargs(), entries=entries)
    assert [row["intent_line_no"] for row in rows] == [1, 2]
    first, second = rows
    assert first["inventory_transaction_id"] == second["inventory_transaction_id"]
    assert first["ledger_sequence"] == 7
    assert first["idempotency_key"] == "posting-key-1"
    assert first["source_doc_type"] == "ITEM_RECEIPT"
    assert first["currency_code"] == "USD"
    assert first["exchange_rate"] == Decimal("1")
    assert first["debit_amount_base"] == Decimal("20")
    assert first["credit_amount_base"] == Decimal("0")
    assert first["amount_txn"] == Decimal("20")
    assert first["qty"] == Decimal("2")
    assert first["uom_id"] is None
    assert first["status"] == "RECORDED"
    assert first["segments"] == {
        "class_ref": "CLASS-A",
        "department_ref": "DEPT-1",
        "subsidiary_ref": "SUB-1",
        "project": "P1",
    }
    assert second["segments"] == {
        "class_ref": "CLASS-A",
        "department_ref": "DEPT-1",
        "subsidiary_ref": "SUB-1",
    }
    assert first["intent_payload"]["transaction_type"] == "T-01"
    assert first["intent_payload"]["movement_type"] == "RECEIPT"
    assert first["intent_payload"]["posting_rule_id"] == "RCPT"
    assert first["intent_payload"]["account_ref"] == "ASSET"
    assert first["intent_payload"]["value_base"] == "20"
    # Same inputs -> identical deterministic line numbers / ordering.
    again = build_intent_rows(**_row_kwargs(), entries=entries)
    assert [row["intent_line_no"] for row in again] == [1, 2]


def test_build_intent_rows_falls_back_source_doc_type_and_converts_amount_txn() -> None:
    movement = _movement(uom_id=uuid.uuid4(), qty_uom=Decimal("3"), qty_base=Decimal("3"))
    entries = _entries(
        (
            movement,
            [
                {"posting_rule_id": "RCPT", "account_ref": "ASSET", "debit": Decimal("30"), "credit": Decimal("0")},
                {"posting_rule_id": "RCPT", "account_ref": "ACCRUED_PURCHASES", "debit": Decimal("0"), "credit": Decimal("30")},
            ],
        )
    )
    rows = build_intent_rows(
        **_row_kwargs(
            source_doc_type=None,
            currency_code="EUR",
            exchange_rate=Decimal("1.25"),
        ),
        entries=entries,
    )
    assert rows[0]["source_doc_type"] == UNSPECIFIED_SOURCE_DOC_TYPE
    assert rows[0]["currency_code"] == "EUR"
    assert rows[0]["amount_txn"] == Decimal("24")  # 30 base / 1.25
    assert rows[0]["qty"] == Decimal("3")
    assert rows[0]["uom_id"] == movement["uom_id"]


def test_build_intent_rows_rejects_unbalanced_set_before_insert() -> None:
    movement = _movement()
    entries = _entries(
        (
            movement,
            [
                {"posting_rule_id": "RCPT", "account_ref": "ASSET", "debit": Decimal("40"), "credit": Decimal("0")},
                {"posting_rule_id": "RCPT", "account_ref": "ACCRUED_PURCHASES", "debit": Decimal("0"), "credit": Decimal("40")},
                {"posting_rule_id": "BILLVAR", "account_ref": "VARIANCE", "debit": Decimal("10"), "credit": Decimal("0")},
            ],
        )
    )
    with pytest.raises(LedgerError) as excinfo:
        build_intent_rows(**_row_kwargs(), entries=entries)
    error = excinfo.value
    assert error.code == "UNBALANCED_JOURNAL_INTENT"
    assert error.http_status == 422
    assert error.details["total_debit_base"] == "50.000000000000"
    assert error.details["total_credit_base"] == "40.000000000000"
    assert error.details["intent_line_count"] == 3


def test_build_intent_rows_rejects_invalid_instruction_side() -> None:
    movement = _movement()
    entries = _entries(
        (
            movement,
            [
                {"posting_rule_id": "RCPT", "account_ref": "ASSET", "debit": Decimal("20"), "credit": Decimal("20")},
            ],
        )
    )
    with pytest.raises(LedgerError) as excinfo:
        build_intent_rows(**_row_kwargs(), entries=entries)
    assert excinfo.value.code == "JOURNAL_INTENT_INVALID"
    assert excinfo.value.http_status == 422


def test_build_intent_rows_empty_entries_returns_no_rows() -> None:
    assert build_intent_rows(**_row_kwargs(), entries=[]) == []


def test_intent_line_no_is_posting_wide_unique_across_rules_and_lines() -> None:
    m1 = _movement(line_number=1)
    m2 = _movement(line_number=2, movement_type="WIP_ISSUE")
    entries = _entries(
        (
            m1,
            [
                {"posting_rule_id": "RCPT", "account_ref": "ASSET", "debit": Decimal("40"), "credit": Decimal("0")},
                {"posting_rule_id": "RCPT", "account_ref": "ACCRUED_PURCHASES", "debit": Decimal("0"), "credit": Decimal("40")},
                {"posting_rule_id": "BILLVAR", "account_ref": "VARIANCE", "debit": Decimal("10"), "credit": Decimal("0")},
            ],
        ),
        (
            m2,
            [
                {"posting_rule_id": "WIPISS", "account_ref": "WIP_ASSET", "debit": Decimal("5"), "credit": Decimal("0")},
                {"posting_rule_id": "WIPISS", "account_ref": "ASSET", "debit": Decimal("0"), "credit": Decimal("5")},
            ],
        ),
    )
    # Balance the set: m1 Dr 50 / Cr 40 + m2 Dr 5 / Cr 5 -> add 10 credit on m2? Keep simple by
    # balancing m1 with an extra ACCRUED credit line.
    entries[0]["intents"].append(
        {"posting_rule_id": "RCPT", "account_ref": "ACCRUED_PURCHASES", "debit": Decimal("0"), "credit": Decimal("10")}
    )
    rows = build_intent_rows(**_row_kwargs(), entries=entries)
    assert [row["intent_line_no"] for row in rows] == [1, 2, 3, 4, 5, 6]
    keys = {(row["inventory_transaction_id"], row["posting_rule_id"], row["intent_line_no"]) for row in rows}
    assert len(keys) == len(rows)
    assert sorted({row["posting_rule_id"] for row in rows}) == ["BILLVAR", "RCPT", "WIPISS"]
    assert sum(row["debit_amount_base"] for row in rows) == sum(row["credit_amount_base"] for row in rows)
