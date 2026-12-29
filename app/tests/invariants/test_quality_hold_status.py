"""FS-12 quality-hold invariant (DM-QA-02 + DM-TRACE-03): holds are ledger T-30 postings only.

Quality tables never carry quantities; applying/releasing a hold must produce exactly one T-30
status-change posting each, move quantity into a non-committable status, preserve total quantity/value,
and be linked back to the inspection via platform.document_link.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import insert, text

from app.core.models import platform as platform_models
from app.modules.inventory_ledger import tables as ledger
from app.modules.quality.service import QualityService
from app.tests.integration.quality.conftest import (
    AVAILABLE_STATUS,
    HOLD_STATUS,
    ITEM_ID,
    LOCATION_ID,
    seed_tenant,
)

pytestmark = pytest.mark.integration


async def _seed_balance(db_session, tenant_id, qty: str = "5") -> None:
    await db_session.execute(
        insert(ledger.inventory_balance).values(
            id=uuid4(),
            tenant_id=tenant_id,
            item_id=ITEM_ID,
            location_id=LOCATION_ID,
            inventory_status_id=AVAILABLE_STATUS,
            lot_id=None,
            serial_id=None,
            ownership="OWNED",
            qty_on_hand=Decimal(qty),
            qty_committed=Decimal("0"),
            qty_on_order=Decimal("0"),
            value_base=Decimal("0"),
        )
    )


async def _disable_hold_approval(db_session, tenant_id) -> None:
    """These invariants exercise the T-30 posting mechanics directly; disable the FS-00 gate.

    Approval enforcement for holds (BUG-024) is covered by the quality API/integration suite.
    """

    await db_session.execute(
        text(
            "UPDATE platform.tenant_setting SET value = 'false'::jsonb "
            "WHERE tenant_id = :t AND namespace = 'inventory' AND key = 'quality.hold_requires_approval'"
        ),
        {"t": tenant_id},
    )


async def _failed_inspection(db_session, service: QualityService, tenant_id):
    spec = await service.create_spec(
        tenant_id=tenant_id,
        values={
            "code": "SPEC-H1",
            "name": "Hold spec",
            "item_id": str(ITEM_ID),
            "lines": [{"characteristic": "length", "result_type": "NUMERIC", "min_value": 1, "max_value": 2}],
        },
    )
    await service.activate_spec(tenant_id=tenant_id, spec_id=spec["id"])
    plan = await service.create_plan(
        tenant_id=tenant_id,
        values={"code": "PLAN-H1", "name": "Hold plan", "item_id": str(ITEM_ID), "quality_spec_id": spec["id"]},
    )
    inspection = await service.create_inspection_on_demand(
        tenant_id=tenant_id,
        values={
            "inspection_plan_id": plan["id"],
            "item_id": str(ITEM_ID),
            "location_id": str(LOCATION_ID),
            "source_entity_type": "ITEM_RECEIPT",
        },
    )
    await service.start_inspection(tenant_id=tenant_id, inspection_id=inspection["id"], inspector_id=None)
    await service.record_results(
        tenant_id=tenant_id,
        inspection_id=inspection["id"],
        results=[
            {
                "quality_spec_line_id": plan["lines"][0]["quality_spec_line_id"],
                "sequence": 1,
                "result_type": "NUMERIC",
                "measured_value_number": "9",
            }
        ],
    )
    return await service.complete_inspection(tenant_id=tenant_id, inspection_id=inspection["id"], disposition="HOLD")


async def _balances(db_session, tenant_id) -> dict:
    rows = (
        (
            await db_session.execute(
                ledger.inventory_balance.select().where(ledger.inventory_balance.c.tenant_id == tenant_id)
            )
        )
        .mappings()
        .all()
    )
    return {row["inventory_status_id"]: Decimal(row["qty_on_hand"]) for row in rows}


async def test_hold_moves_quantity_to_non_committable_status_via_t30(db_session) -> None:
    tenant_id = uuid4()
    service = QualityService(db_session)
    await seed_tenant(db_session, tenant_id, tenant_id.hex[:6].upper())
    await _disable_hold_approval(db_session, tenant_id)
    await _seed_balance(db_session, tenant_id)
    inspection = await _failed_inspection(db_session, service, tenant_id)
    assert inspection["status"] == "FAILED"
    assert inspection["disposition"] == "HOLD"

    state_before = await db_session.scalar(
        text(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND transaction_type = 'T-30'"
        ),
        {"t": tenant_id},
    )
    result = await service.apply_hold(
        tenant_id=tenant_id,
        inspection_id=inspection["id"],
        positions=[
            {
                "item_id": str(ITEM_ID),
                "location_id": str(LOCATION_ID),
                "inventory_status_id": str(AVAILABLE_STATUS),
                "qty": "2",
            }
        ],
    )
    assert result["inventory_transaction_id"]
    after = await _balances(db_session, tenant_id)
    assert after[AVAILABLE_STATUS] == Decimal("3")
    assert after[HOLD_STATUS] == Decimal("2")
    assert after[AVAILABLE_STATUS] + after[HOLD_STATUS] == Decimal("5")  # quantity conservation

    t30 = await db_session.scalar(
        text(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :t AND transaction_type = 'T-30' AND source_doc_type = 'quality.inspection' "
            "AND source_doc_id = :i"
        ),
        {"t": tenant_id, "i": inspection["id"]},
    )
    assert t30 == 1
    assert int(state_before or 0) == 0

    links = await db_session.scalar(
        text(
            "SELECT count(*) FROM platform.document_link WHERE tenant_id = :t AND from_type = 'quality.inspection' "
            "AND from_id = :i AND link_type LIKE 'QUALITY_HOLD%'"
        ),
        {"t": tenant_id, "i": inspection["id"]},
    )
    assert links == 1

    # D-09/P4-3: the T-30 posting also carries the ledger provenance edge from the registered legacy
    # dotted code `quality.inspection` to the posted transaction (balanced status move: abs qty 0/0).
    t30_row = (
        await db_session.execute(
            text(
                "SELECT id, total_qty_base, total_value_base FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND transaction_type = 'T-30' AND source_doc_id = :i"
            ),
            {"t": tenant_id, "i": inspection["id"]},
        )
    ).mappings().one()
    ledger_links = (
        await db_session.execute(
            text(
                "SELECT link_type, from_type, from_id, to_type, to_id, qty, amount_base "
                "FROM platform.document_link WHERE tenant_id = :t AND from_type = 'quality.inspection' "
                "AND from_id = :i AND link_type = 'LEDGER_SOURCE' AND to_type = 'INVENTORY_TRANSACTION'"
            ),
            {"t": tenant_id, "i": inspection["id"]},
        )
    ).mappings().all()
    assert len(ledger_links) == 1
    source_edge = ledger_links[0]
    assert str(source_edge["to_id"]) == str(t30_row["id"]) and str(source_edge["from_id"]) == str(inspection["id"])
    assert Decimal(str(source_edge["qty"])) == abs(Decimal(str(t30_row["total_qty_base"])))
    assert Decimal(str(source_edge["amount_base"])) == abs(Decimal(str(t30_row["total_value_base"])))

    # Quality tables carry no quantities: the only movement record is the ledger transaction.
    quantity_columns = await db_session.scalar(
        text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'quality' "
            "AND column_name IN ('qty_on_hand','qty_base','qty_committed')"
        )
    )
    assert quantity_columns == 0


async def test_hold_release_restores_available_status(db_session) -> None:
    tenant_id = uuid4()
    service = QualityService(db_session)
    await seed_tenant(db_session, tenant_id, tenant_id.hex[:6].upper())
    await _disable_hold_approval(db_session, tenant_id)
    await _seed_balance(db_session, tenant_id)
    inspection = await _failed_inspection(db_session, service, tenant_id)
    positions = [
        {
            "item_id": str(ITEM_ID),
            "location_id": str(LOCATION_ID),
            "inventory_status_id": str(AVAILABLE_STATUS),
            "qty": "2",
        }
    ]
    await service.apply_hold(tenant_id=tenant_id, inspection_id=inspection["id"], positions=positions)
    waived = await service.waive_inspection(
        tenant_id=tenant_id, inspection_id=inspection["id"], reason="concession", approval_ref="APP-1"
    )
    assert waived["status"] == "WAIVED"
    released = await service.release_hold(
        tenant_id=tenant_id,
        inspection_id=inspection["id"],
        positions=[
            {
                "item_id": str(ITEM_ID),
                "location_id": str(LOCATION_ID),
                "inventory_status_id": str(HOLD_STATUS),
                "qty": "2",
            }
        ],
    )
    assert released["inventory_transaction_id"]
    after = await _balances(db_session, tenant_id)
    assert after[AVAILABLE_STATUS] == Decimal("5")
    t30 = await db_session.scalar(
        text(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND transaction_type = 'T-30'"
        ),
        {"t": tenant_id},
    )
    assert t30 == 2

    # P4-3b: QUALITY_RELEASE uses the shared document-link helper/registry validation while
    # retaining the legacy ``inventory.transaction`` target type; the release T-30 also carries
    # its own LEDGER_SOURCE edge.
    release_links = (
        await db_session.execute(
            text(
                "SELECT link_type, from_type, from_id, to_type, to_id, qty FROM platform.document_link "
                "WHERE tenant_id = :t AND from_type = 'quality.inspection' AND from_id = :i "
                "AND link_type IN ('QUALITY_RELEASE', 'LEDGER_SOURCE') ORDER BY link_type"
            ),
            {"t": tenant_id, "i": inspection["id"]},
        )
    ).mappings().all()
    release = next(row for row in release_links if row["link_type"] == "QUALITY_RELEASE")
    assert release["from_type"] == "quality.inspection" and release["to_type"] == "inventory.transaction"
    assert str(release["to_id"]) == released["inventory_transaction_id"]
    assert Decimal(str(release["qty"])) == Decimal("2")
    assert any(
        row["link_type"] == "LEDGER_SOURCE"
        and str(row["to_id"]) == released["inventory_transaction_id"]
        and row["to_type"] == "INVENTORY_TRANSACTION"
        for row in release_links
    )


async def test_quality_image_link_uses_shared_helper_and_is_idempotent(db_session) -> None:
    tenant_id = uuid4()
    service = QualityService(db_session)
    await seed_tenant(db_session, tenant_id, tenant_id.hex[:6].upper())
    inspection = await _failed_inspection(db_session, service, tenant_id)
    attachment_id = uuid4()
    await db_session.execute(
        insert(platform_models.attachment_metadata).values(
            id=attachment_id,
            tenant_id=tenant_id,
            entity_type="quality.inspection",
            entity_id=inspection["id"],
            filename="defect.jpg",
            content_type="image/jpeg",
            size_bytes=10,
            storage_key=f"tenant/{tenant_id}/defect.jpg",
            is_quality_image=True,
        )
    )
    first = await service.attach_image(
        tenant_id=tenant_id, inspection_id=inspection["id"], attachment_id=attachment_id
    )
    second = await service.attach_image(
        tenant_id=tenant_id, inspection_id=inspection["id"], attachment_id=attachment_id
    )
    assert first["is_quality_image"] is True and second["is_quality_image"] is True
    rows = (
        await db_session.execute(
            text(
                "SELECT link_type, from_type, from_id, to_type, to_id FROM platform.document_link "
                "WHERE tenant_id = :t AND link_type = 'QUALITY_IMAGE'"
            ),
            {"t": tenant_id},
        )
    ).mappings().all()
    assert len(rows) == 1  # helper idempotency: replay does not append a duplicate edge
    link = rows[0]
    assert link["from_type"] == "quality.inspection" and str(link["from_id"]) == str(inspection["id"])
    assert link["to_type"] == "platform.attachment" and str(link["to_id"]) == str(attachment_id)
