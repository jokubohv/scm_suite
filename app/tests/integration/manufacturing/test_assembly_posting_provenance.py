"""P4-3b: real-ledger assembly build/unbuild provenance (ASSEMBLY_BUILD / ASSEMBLY_UNBUILD).

Uses the real ``PostingPort`` (same ``_live`` helper as the WIP real-ledger suite) and asserts the
``LEDGER_SOURCE`` / ``LEDGER_REVERSAL`` edges written by ``LedgerService.post`` for T-15/T-16 and
the unbuild reversal. No recording-port calls are used for the provenance assertions.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from app.tests.integration.manufacturing.test_wip_close_real_ledger import (
    _live,
    _seed_component_stock,
)

pytestmark = pytest.mark.integration


async def _activate_bom(live: Any) -> None:
    world, service = live.world, live.service
    bom = await service.create_bom(
        {"assembly_item_id": str(world["assembly_item_id"]), "bom_code": "PROV-BOM", "name": "Provenance BOM"}
    )
    await service.activate_bom(bom["id"])
    revision = await service.create_bom_revision(bom["id"], {"revision_code": "R1", "effective_from": "2020-01-01"})
    await service.add_bom_component(
        revision["id"],
        {
            "line_number": 1,
            "component_item_id": str(world["component_item_id"]),
            "qty_per": "1",
            "uom_id": str(world["uom_id"]),
        },
    )
    await service.activate_bom_revision(revision["id"])


async def _edges(db_session: Any, tenant_id: Any, *, link_type: str, to_id: Any) -> list[dict[str, Any]]:
    rows = (
        await db_session.execute(
            text(
                "SELECT l.link_type, l.from_type, l.from_id, l.to_type, l.to_id, l.qty, l.amount_base "
                "FROM platform.document_link l WHERE l.tenant_id = :t AND l.link_type = :lt AND l.to_id = :to "
                "ORDER BY l.created_at, l.id"
            ),
            {"t": tenant_id, "lt": link_type, "to": to_id},
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def _assert_source_edge(
    db_session: Any, tenant_id: Any, *, source_type: str, source_id: Any, txn_id: Any
) -> dict[str, Any]:
    rows = (
        await db_session.execute(
            text(
                "SELECT link_type, from_type, from_id, to_type, to_id, qty, amount_base "
                "FROM platform.document_link WHERE tenant_id = :t AND link_type = 'LEDGER_SOURCE' "
                "AND from_type = :st AND from_id = :sid AND to_id = :tid"
            ),
            {"t": tenant_id, "st": source_type, "sid": source_id, "tid": txn_id},
        )
    ).mappings().all()
    assert len(rows) == 1, rows
    edge = dict(rows[0])
    assert edge["to_type"] == "INVENTORY_TRANSACTION"
    header = (
        await db_session.execute(
            text(
                "SELECT total_qty_base, total_value_base FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": tenant_id, "id": txn_id},
        )
    ).mappings().one()
    assert Decimal(str(edge["qty"])) == abs(Decimal(str(header["total_qty_base"])))
    assert Decimal(str(edge["amount_base"])) == abs(Decimal(str(header["total_value_base"])))
    return edge


async def test_assembly_build_unbuild_and_reversal_write_ledger_edges(db_session: Any) -> None:
    async with await _live(db_session) as live:
        world = live.world
        tenant = world["tenant_id"]
        await _seed_component_stock(live)
        await _activate_bom(live)

        build = await live.service.create_build(
            {
                "assembly_item_id": str(world["assembly_item_id"]),
                "qty_built": "2",
                "location_id": str(world["location_id"]),
            }
        )
        posted = await live.client.post(f"/api/v1/assembly-builds/{build['id']}/post", headers=live.headers)
        assert posted.status_code == 200, posted.text
        build_body = posted.json()["build"]
        assert build_body["status"] == "POSTED"
        build_txn = build_body["posting"]["transaction_id"]
        assert build_txn
        build_edge = await _assert_source_edge(
            db_session,
            tenant,
            source_type="ASSEMBLY_BUILD",
            source_id=build["id"],
            txn_id=build_txn,
        )
        assert build_edge["from_type"] == "ASSEMBLY_BUILD"
        t15 = (
            await db_session.execute(
                text(
                    "SELECT transaction_type, source_doc_type, source_doc_id FROM inventory_ledger.inventory_transaction "
                    "WHERE tenant_id = :t AND id = :id"
                ),
                {"t": tenant, "id": build_txn},
            )
        ).mappings().one()
        assert t15["transaction_type"] == "T-15"
        assert t15["source_doc_type"] == "ASSEMBLY_BUILD" and str(t15["source_doc_id"]) == str(build["id"])

        unbuild = await live.service.create_unbuild(
            {
                "assembly_item_id": str(world["assembly_item_id"]),
                "qty_unbuilt": "1",
                "location_id": str(world["location_id"]),
                "lines": [{"component_item_id": str(world["component_item_id"]), "disposition": "RETURN_TO_STOCK"}],
            }
        )
        unposted = await live.client.post(
            f"/api/v1/assembly-unbuilds/{unbuild['id']}/post", headers=live.headers
        )
        assert unposted.status_code == 200, unposted.text
        unbuild_body = unposted.json()["unbuild"]
        assert unbuild_body["status"] == "POSTED"
        unbuild_txn = unbuild_body["posting"]["transaction_id"]
        assert unbuild_txn
        unbuild_edge = await _assert_source_edge(
            db_session,
            tenant,
            source_type="ASSEMBLY_UNBUILD",
            source_id=unbuild["id"],
            txn_id=unbuild_txn,
        )
        assert unbuild_edge["from_type"] == "ASSEMBLY_UNBUILD"
        t16 = (
            await db_session.execute(
                text(
                    "SELECT transaction_type, source_doc_type, source_doc_id FROM inventory_ledger.inventory_transaction "
                    "WHERE tenant_id = :t AND id = :id"
                ),
                {"t": tenant, "id": unbuild_txn},
            )
        ).mappings().one()
        assert t16["transaction_type"] == "T-16"
        assert t16["source_doc_type"] == "ASSEMBLY_UNBUILD" and str(t16["source_doc_id"]) == str(unbuild["id"])

        reversed_resp = await live.client.post(
            f"/api/v1/assembly-unbuilds/{unbuild['id']}/reverse", json={"reason": "prov test"}, headers=live.headers
        )
        assert reversed_resp.status_code == 200, reversed_resp.text
        reversal_rows = (
            await db_session.execute(
                text(
                    "SELECT id, transaction_type, source_doc_type, source_doc_id, reversal_of_transaction_id "
                    "FROM inventory_ledger.inventory_transaction "
                    "WHERE tenant_id = :t AND reversal_of_transaction_id = :orig"
                ),
                {"t": tenant, "orig": unbuild_txn},
            )
        ).mappings().all()
        assert len(reversal_rows) == 1
        reversal = dict(reversal_rows[0])
        assert reversal["source_doc_type"] == "ASSEMBLY_UNBUILD"
        assert str(reversal["source_doc_id"]) == str(unbuild["id"])
        # Reversal inherits the source (LEDGER_SOURCE) and adds original -> reversal LEDGER_REVERSAL.
        rev_source = await _assert_source_edge(
            db_session,
            tenant,
            source_type="ASSEMBLY_UNBUILD",
            source_id=unbuild["id"],
            txn_id=reversal["id"],
        )
        assert str(rev_source["from_id"]) == str(unbuild["id"])
        rev_links = await _edges(db_session, tenant, link_type="LEDGER_REVERSAL", to_id=reversal["id"])
        assert len(rev_links) == 1
        assert rev_links[0]["from_type"] == "INVENTORY_TRANSACTION"
        assert str(rev_links[0]["from_id"]) == str(unbuild_txn)
        assert rev_links[0]["to_type"] == "INVENTORY_TRANSACTION"
