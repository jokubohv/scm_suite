"""Pure (no-DB) tests for the Phase 4 P4-3 / D-09 provenance helper + registry vocabulary.

DB behaviour (registry rows, ledger edges, RLS, migration round-trip) is covered by
``app/tests/migrations/test_0042_source_document_registry.py`` and
``app/tests/integration/inventory_ledger/test_provenance_links.py``; these tests lock the static
contract: link/entity type shapes match the public document-link API, the 35 seeded codes are
complete and well-formed, and helper validation rejects malformed input before any DB access.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
import uuid
from pathlib import Path
from types import ModuleType

import pytest

from app.core import document_links
from app.core.repositories.artifacts import (
    ENTITY_TYPE_PATTERN,
    LINK_TYPE_PATTERN,
    ArtifactsValidation,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0042_source_document_registry.py"

#: Independent expected vocabulary (exhaustive scan of source_doc_type literals in app code at 0041).
EXPECTED_CODES = frozenset(
    {
        # inventory ledger documents
        "INVENTORY_ADJUSTMENT", "INVENTORY_WORKSHEET", "INVENTORY_TRANSFER", "INVENTORY_DISTRIBUTION",
        "INVENTORY_COUNT", "TRANSFER_ORDER", "ORDER_FULFILLMENT", "ORDER_RETURN",
        # procurement
        "ITEM_RECEIPT", "VENDOR_BILL", "VENDOR_BILL_VARIANCE", "VENDOR_BILL_LANDED_COST_VARIANCE",
        "VENDOR_CREDIT", "VENDOR_RETURN", "SPECIAL_ORDER_LINK", "PURCHASE_ORDER", "STANDALONE",
        # costing
        "COST_REVALUATION", "COST_REVALUATION_REVERSAL", "COGS_ADJUSTMENT", "COGS_ADJUSTMENT_REVERSAL",
        "LANDED_COST", "LANDED_COST_REVERSAL",
        # manufacturing
        "ASSEMBLY_BUILD", "ASSEMBLY_UNBUILD", "WIP_TRANSACTION",
        # WMS
        "WMS_INVENTORY_CREATE", "WMS_PUTAWAY_TASK", "WMS_PICK_TASK", "WMS_SHIPMENT",
        "WMS_REPLENISHMENT_TASK", "WMS_STATUS_CHANGE_TASK",
        # quality (legacy dotted lower-case code), consigned, sales order boundary
        "quality.inspection", "CONSIGNMENT_TRANSFER", "SALES_ORDER",
    }
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0042_for_unit", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_link_type_and_entity_constants_match_the_public_document_link_api() -> None:
    assert LINK_TYPE_PATTERN.match(document_links.LEDGER_SOURCE_LINK_TYPE)
    assert LINK_TYPE_PATTERN.match(document_links.LEDGER_REVERSAL_LINK_TYPE)
    assert document_links.LEDGER_SOURCE_LINK_TYPE == "LEDGER_SOURCE"
    assert document_links.LEDGER_REVERSAL_LINK_TYPE == "LEDGER_REVERSAL"
    assert ENTITY_TYPE_PATTERN.match(document_links.INVENTORY_TRANSACTION_ENTITY_TYPE)
    assert document_links.INVENTORY_TRANSACTION_ENTITY_TYPE == "INVENTORY_TRANSACTION"
    # INVENTORY_TRANSACTION is a target entity type, not a source-document registry code.
    assert "INVENTORY_TRANSACTION" not in _load_migration().SOURCE_DOCUMENT_TYPE_CODES


def test_seed_covers_exactly_the_35_source_document_codes() -> None:
    migration = _load_migration()
    rows = migration.SOURCE_DOCUMENT_TYPES
    codes = [row[0] for row in rows]
    assert len(rows) == 35
    assert len(codes) == len(set(codes)) == 35
    assert set(codes) == EXPECTED_CODES
    assert migration.SOURCE_DOCUMENT_TYPE_CODES == EXPECTED_CODES
    for code, label, domain, description in rows:
        assert document_links.SOURCE_DOCUMENT_CODE_PATTERN.match(code), code
        assert label.strip() and description.strip(), code
        assert domain in document_links.SOURCE_DOCUMENT_TYPE_DOMAINS, code
    # Legacy exact forms are retained (no upper-casing of quality.inspection; no IMPORT pseudo-type).
    assert "quality.inspection" in codes and "QUALITY.INSPECTION" not in codes
    assert "IMPORT" not in codes  # imports post as INVENTORY_ADJUSTMENT (adjustment_source=IMPORT)
    assert "STANDARD" not in codes  # WO/assembly type + costing method, not a source document type


def test_every_source_doc_type_literal_in_app_code_is_registered() -> None:
    """Scan non-test app code for literal source_doc_type assignments/keys and require registration."""
    migration = _load_migration()
    pattern = re.compile(r"""source_doc_type["']?\s*[=:]\s*["']([A-Za-z][A-Za-z0-9_.:-]*)["']""")
    found: dict[str, set[str]] = {}
    for path in sorted((REPO_ROOT / "app").rglob("*.py")):
        parts = set(path.parts)
        if "__pycache__" in parts or "tests" in parts or "migrations" in parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in pattern.finditer(text):
            value = match.group(1)
            found.setdefault(value, set()).add(str(path.relative_to(REPO_ROOT)))
    # Literal regex also catches SQL predicates (e.g. = 'quality.inspection' / 'TRANSFER_ORDER'), which
    # are registered codes too; it never catches a variable value, so the scan is a lower bound.
    # The reporting catalogue maps the column name/type ("source_doc_type" -> "text"), not a code.
    found.pop("source_doc_type", None)
    found.pop("text", None)
    assert "ITEM_RECEIPT" in found and "quality.inspection" in found and "WMS_PICK_TASK" in found
    unregistered = sorted(code for code in found if code not in migration.SOURCE_DOCUMENT_TYPE_CODES)
    assert unregistered == [], {code: sorted(found[code]) for code in unregistered}


def test_source_document_code_pattern_rejects_malformed_codes() -> None:
    pattern = document_links.SOURCE_DOCUMENT_CODE_PATTERN
    for good in ("ITEM_RECEIPT", "quality.inspection", "WMS_PICK_TASK", "A", "A.b:c-d_e"):
        assert pattern.match(good), good
    for bad in ("", "_LEADING", "9START", "has space", "UPPER/lower", "x" * 65, "dollar$"):
        assert not pattern.match(bad), bad


def test_registry_errors_are_raised_before_any_db_access_for_malformed_input() -> None:
    with pytest.raises(document_links.SourceDocumentTypeNotFound) as excinfo:
        asyncio.run(document_links.require_source_document_type(None, "not a valid code"))  # type: ignore[arg-type]
    assert excinfo.value.code == "UNKNOWN_SOURCE_DOCUMENT_TYPE"
    assert excinfo.value.source_doc_type == "not a valid code"

    with pytest.raises(document_links.SourceDocumentTypeError) as missing:
        asyncio.run(
            document_links.record_ledger_provenance(
                None,  # type: ignore[arg-type]
                tenant_id=uuid.uuid4(),
                source_doc_type=None,
                source_doc_id=uuid.uuid4(),
                transaction_id=uuid.uuid4(),
                total_qty_base=1,
                total_value_base=1,
            )
        )
    assert "requires a registered source_doc_type" in str(missing.value)

    # A reversal with no source document is valid (LEDGER_REVERSAL only); record_ledger_provenance
    # must not touch the registry/session when there is neither a source edge nor a reversal.
    assert asyncio.run(
        document_links.record_ledger_provenance(
            None,  # type: ignore[arg-type]
            tenant_id=uuid.uuid4(),
            source_doc_type=None,
            source_doc_id=None,
            transaction_id=uuid.uuid4(),
            total_qty_base=0,
            total_value_base=0,
        )
    ) == {"ledger_source": None, "ledger_reversal": None}


def test_create_document_link_validates_like_the_public_api_before_db_access() -> None:
    common = dict(
        tenant_id=uuid.uuid4(),
        link_type=document_links.LEDGER_SOURCE_LINK_TYPE,
        from_type="ITEM_RECEIPT",
        from_id=uuid.uuid4(),
        to_type=document_links.INVENTORY_TRANSACTION_ENTITY_TYPE,
        to_id=uuid.uuid4(),
    )
    # Negative qty/amount (reversals store absolute values) and bad link types are refused.
    for bad in (
        {**common, "qty": "-1"},
        {**common, "amount_base": "-0.01"},
        {**common, "link_type": "lower_case"},
        {**common, "from_type": "has space"},
        {**common, "from_type": "ITEM_RECEIPT", "to_type": "ITEM_RECEIPT", "to_id": common["from_id"]},
    ):
        with pytest.raises(ArtifactsValidation):
            asyncio.run(document_links.create_document_link(None, **bad))  # type: ignore[arg-type]

    # Zero qty/amount is valid (balanced movements and value-only postings).
    from app.core.repositories.artifacts import normalize_document_link_payload

    values = normalize_document_link_payload(
        {
            "link_type": document_links.LEDGER_SOURCE_LINK_TYPE,
            "from_type": "ITEM_RECEIPT",
            "from_id": common["from_id"],
            "to_type": document_links.INVENTORY_TRANSACTION_ENTITY_TYPE,
            "to_id": common["to_id"],
            "qty": 0,
            "amount_base": "0",
        }
    )
    assert values["qty"] == 0 and values["amount_base"] == 0
