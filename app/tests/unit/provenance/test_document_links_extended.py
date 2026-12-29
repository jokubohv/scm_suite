"""P4-3b pure tests for the shared provenance helper extensions (no database).

Covers the known document-link family vocabulary used by the provenance completeness gate and the
narrow signed-amount compatibility option used by the legacy ``LANDED_COST_ESTIMATE_REVERSAL``
boundary edge (original writer recorded the negated estimated amount).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest

from app.core.document_links import (
    KNOWN_DOCUMENT_LINK_TYPES,
    KNOWN_PLATFORM_ENTITY_TYPES,
    QUALITY_HOLD_LINK_TYPE_PREFIX,
    create_document_link,
    is_known_document_link_type,
)
from app.core.repositories.artifacts import ArtifactsValidation


class _FakeResult:
    def first(self) -> tuple[str]:
        return ("row",)


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _FakeResult:
        self.calls.append((str(stmt), dict(params)))
        return _FakeResult()


def test_known_document_link_families_match_repo_writers() -> None:
    expected = {
        "LEDGER_SOURCE",
        "LEDGER_REVERSAL",
        "QUALITY_RELEASE",
        "QUALITY_IMAGE",
        "INVENTORY_COUNT_VARIANCE",
        "INVENTORY_COUNT_CONSIGNED_ADJUSTMENT",
        "COUNT_APPROVAL_REQUEST",
        "WORKSHEET_APPROVAL_REQUEST",
        "LANDED_COST_ESTIMATE",
        "LANDED_COST_ACTUAL",
        "LANDED_COST_ESTIMATE_REVERSAL",
        "LANDED_COST_ACTUAL_REVERSAL",
        "LANDED_COST_VARIANCE_REVERSAL",
        "VENDOR_BILL_REVERSAL",
        "APPLIED_TO",
        "SUPERSEDED_BY",
        "TYPE_MIGRATION",
    }
    assert KNOWN_DOCUMENT_LINK_TYPES == expected
    assert QUALITY_HOLD_LINK_TYPE_PREFIX == "QUALITY_HOLD:"


def test_is_known_document_link_type_accepts_exact_and_legacy_quality_hold_only() -> None:
    for link_type in KNOWN_DOCUMENT_LINK_TYPES:
        assert is_known_document_link_type(link_type) is True
    assert is_known_document_link_type("QUALITY_HOLD:4a7c1d2e-0000-7000-8000-000000000001") is True
    for bad in ("QUALITY_HOLD", "QUALITY_HOLD:", "FREE_TEXT", "lower_case", "CONVERTED_FROM", "LEDGER_OTHER", ""):
        assert is_known_document_link_type(bad) is False
    assert is_known_document_link_type(None) is False  # type: ignore[arg-type]


def test_known_platform_entity_types_cover_link_families() -> None:
    expected = {
        "INVENTORY_TRANSACTION",
        "inventory.transaction",
        "platform.attachment",
        "APPROVAL_REQUEST",
        "ITEM",
        "COUPON",
        "PRICE_UPDATE",
        "ITEM_PRICE",
        "COSTING_LANDED_COST",
        "COST_VARIANCE",
    }
    assert KNOWN_PLATFORM_ENTITY_TYPES == expected
    # Registry codes are the other allowed class; these are not registry codes.
    assert "INVENTORY_TRANSACTION" in KNOWN_PLATFORM_ENTITY_TYPES


async def test_create_document_link_rejects_negative_amount_by_default() -> None:
    session = _FakeSession()
    with pytest.raises(ArtifactsValidation):
        await create_document_link(
            session,
            tenant_id=uuid.uuid4(),
            link_type="LANDED_COST_ESTIMATE_REVERSAL",
            from_type="ITEM_RECEIPT",
            from_id=uuid.uuid4(),
            to_type="COSTING_LANDED_COST",
            to_id=uuid.uuid4(),
            amount_base=Decimal("-25"),
        )
    assert session.calls == []


async def test_create_document_link_signed_amount_option_preserves_legacy_negative_edge() -> None:
    session = _FakeSession()
    tenant_id, from_id, to_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    link_id = await create_document_link(
        session,
        tenant_id=tenant_id,
        link_type="LANDED_COST_ESTIMATE_REVERSAL",
        from_type="ITEM_RECEIPT",
        from_id=from_id,
        to_type="COSTING_LANDED_COST",
        to_id=to_id,
        amount_base=Decimal("-25"),
        allow_signed_amount=True,
    )
    assert isinstance(link_id, uuid.UUID)
    assert len(session.calls) == 1
    sql, params = session.calls[0]
    assert "ON CONFLICT (tenant_id, link_type, from_type, from_id, to_type, to_id) DO NOTHING" in sql
    assert params["tenant_id"] == tenant_id and params["from_id"] == from_id and params["to_id"] == to_id
    assert params["amount_base"] == Decimal("-25")
    assert params["qty"] is None


async def test_create_document_link_signed_option_still_rejects_non_finite_and_negative_qty() -> None:
    session = _FakeSession()
    kwargs = {
        "tenant_id": uuid.uuid4(),
        "link_type": "LANDED_COST_ESTIMATE_REVERSAL",
        "from_type": "ITEM_RECEIPT",
        "from_id": uuid.uuid4(),
        "to_type": "COSTING_LANDED_COST",
        "to_id": uuid.uuid4(),
    }
    with pytest.raises(ValueError):
        await create_document_link(session, amount_base=Decimal("NaN"), allow_signed_amount=True, **kwargs)
    with pytest.raises(ArtifactsValidation):
        await create_document_link(session, amount_base=Decimal("-25"), qty=Decimal("-1"), allow_signed_amount=True, **kwargs)
    with pytest.raises(ArtifactsValidation):
        await create_document_link(
            session,
            link_type="TYPE_MIGRATION",
            from_type="ITEM",
            from_id=kwargs["from_id"],
            to_type="ITEM",
            to_id=kwargs["from_id"],  # self-link is still rejected
            tenant_id=kwargs["tenant_id"],
        )
    assert session.calls == []


async def test_create_document_link_positive_amount_unchanged() -> None:
    session = _FakeSession()
    await create_document_link(
        session,
        tenant_id=uuid.uuid4(),
        link_type="LANDED_COST_ESTIMATE",
        from_type="ITEM_RECEIPT",
        from_id=uuid.uuid4(),
        to_type="COSTING_LANDED_COST",
        to_id=uuid.uuid4(),
        amount_base=Decimal("25.5"),
    )
    assert session.calls[0][1]["amount_base"] == Decimal("25.5")
