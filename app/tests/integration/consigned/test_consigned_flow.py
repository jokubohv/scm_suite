"""FS-13 integration: agreement → T-21 receipt → T-22 consume+bill → T-23 adjust → return → balances."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text

from app.modules.inventory_ledger.facade import PostingPort

pytestmark = pytest.mark.integration


async def _agreement_with_item(client, world: dict[str, Any]) -> dict[str, Any]:
    agreement = await client.post(
        "/api/v1/consignment-agreements",
        json={
            "vendor_id": str(world["vendor_id"]),
            "start_date": "2026-01-01",
            "payment_trigger": "ON_SALE",
            "currency_code": "USD",
        },
        headers=world["headers"],
    )
    assert agreement.status_code == 201, agreement.text
    agreement_id = agreement.json()["id"]
    covered = await client.post(
        f"/api/v1/consignment-agreements/{agreement_id}/items",
        json={
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "consigned_status_id": str(world["consigned_status_id"]),
            "owned_status_id": str(world["owned_status_id"]),
            "unit_cost": "5",
            "min_qty": 0,
            "max_qty": 100,
        },
        headers=world["headers"],
    )
    assert covered.status_code == 201, covered.text
    activated = await client.post(
        f"/api/v1/consignment-agreements/{agreement_id}/activate", json={}, headers=world["headers"]
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["status"] == "ACTIVE"
    return activated.json()


def _line(world: dict[str, Any], qty: int = 5) -> dict[str, Any]:
    return {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "qty": qty,
        "uom_id": None,
        "lot_id": None,
        "serial_ids": [],
        "unit_cost": "5",
    }


async def test_agreement_receipt_consume_bill_adjust_and_return(client, world, db_session) -> None:
    agreement = await _agreement_with_item(client, world)
    agreement_id = agreement["id"]

    receipt = await client.post(
        "/api/v1/consignment-transfers",
        json={
            "transfer_type": "RECEIPT_TO_CONSIGNED",
            "consignment_agreement_id": agreement_id,
            "transaction_date": "2026-10-23",
            "lines": [_line(world, 5)],
        },
        headers=world["headers"],
    )
    assert receipt.status_code == 201, receipt.text
    receipt_id = receipt.json()["id"]
    posted = await client.post(f"/api/v1/consignment-transfers/{receipt_id}/post", json={}, headers=world["headers"])
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED"

    balances = await client.get(
        "/api/v1/consigned/balances", params={"item_id": str(world["item_id"])}, headers=world["headers"]
    )
    assert balances.status_code == 200, balances.text
    consigned_qty = sum(float(row["qty_on_hand"]) for row in balances.json()["consigned"])
    assert consigned_qty == 5.0

    consume = await client.post(
        "/api/v1/consignment-consumption",
        json={
            "consignment_agreement_id": agreement_id,
            "transaction_date": "2026-10-24",
            "external_ref": "SO-1",
            "lines": [_line(world, 2)],
        },
        headers=world["headers"],
    )
    assert consume.status_code == 200, consume.text
    consumed = consume.json()
    assert consumed["status"] == "POSTED"
    assert consumed["vendor_bill_id"], "T-22 must create the vendor bill in the same transaction (CONS-RULE-02)"
    assert len(consumed["consumption"]) == 1

    balances = await client.get(
        "/api/v1/consigned/balances", params={"item_id": str(world["item_id"])}, headers=world["headers"]
    )
    consigned_qty = sum(float(row["qty_on_hand"]) for row in balances.json()["consigned"])
    owned_qty = sum(float(row["qty_on_hand"]) for row in balances.json()["owned"])
    assert consigned_qty == 3.0 and owned_qty == 2.0

    adjust = await client.post(
        "/api/v1/consignment-transfers",
        json={
            "transfer_type": "ADJUST",
            "consignment_agreement_id": agreement_id,
            "transaction_date": "2026-10-25",
            "lines": [{**_line(world, 1), "ownership": "CONSIGNED"}],
        },
        headers=world["headers"],
    )
    assert adjust.status_code == 201, adjust.text
    adjusted = await client.post(
        f"/api/v1/consignment-transfers/{adjust.json()['id']}/post", json={}, headers=world["headers"]
    )
    assert adjusted.status_code == 200, adjusted.text

    return_doc = await client.post(
        "/api/v1/consignment-transfers",
        json={
            "transfer_type": "RETURN_TO_VENDOR",
            "consignment_agreement_id": agreement_id,
            "transaction_date": "2026-10-26",
            "lines": [_line(world, 1)],
        },
        headers=world["headers"],
    )
    assert return_doc.status_code == 201, return_doc.text
    returned = await client.post(
        f"/api/v1/consignment-transfers/{return_doc.json()['id']}/post", json={}, headers=world["headers"]
    )
    assert returned.status_code == 200, returned.text
    balances = await client.get(
        "/api/v1/consigned/balances", params={"item_id": str(world["item_id"])}, headers=world["headers"]
    )
    final_consigned = sum(float(row["qty_on_hand"]) for row in balances.json()["consigned"])
    assert final_consigned == 3.0  # 5 - 2 consumed - 1 returned + 1 adjusted = 3

    # P4-3b: every consignment-transfer posting carries LEDGER_SOURCE from its
    # CONSIGNMENT_TRANSFER transfer id to the posted transaction (abs header qty/amount).
    consignment_edges = (
        await db_session.execute(
            text(
                "SELECT l.from_type, l.from_id, l.to_type, l.to_id, l.qty, l.amount_base, "
                "t.id AS transaction_id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
                "t.total_qty_base, t.total_value_base "
                "FROM platform.document_link l "
                "JOIN inventory_ledger.inventory_transaction t "
                "  ON t.tenant_id = l.tenant_id AND t.id = l.to_id "
                "WHERE l.tenant_id = :t AND l.link_type = 'LEDGER_SOURCE' "
                "  AND l.from_type = 'CONSIGNMENT_TRANSFER' ORDER BY t.ledger_sequence"
            ),
            {"t": world["tenant_id"]},
        )
    ).mappings().all()
    assert len(consignment_edges) >= 4, consignment_edges
    assert {str(row["from_id"]) for row in consignment_edges} >= {
        receipt_id,
        adjust.json()["id"],
        return_doc.json()["id"],
    }
    for edge in consignment_edges:
        assert edge["to_type"] == "INVENTORY_TRANSACTION"
        assert edge["source_doc_type"] == "CONSIGNMENT_TRANSFER"
        assert str(edge["source_doc_id"]) == str(edge["from_id"])
        assert str(edge["to_id"]) == str(edge["transaction_id"])
        assert Decimal(str(edge["qty"])) == abs(Decimal(str(edge["total_qty_base"])))
        assert Decimal(str(edge["amount_base"])) == abs(Decimal(str(edge["total_value_base"])))

    consumption = await client.get(
        "/api/v1/consignment-consumption", params={"agreement_id": agreement_id}, headers=world["headers"]
    )
    assert consumption.status_code == 200 and len(consumption.json()["items"]) == 1
    # F2/DM-PLAT-11/INV-29: finance intents for CONSRCPT / CONSOWN / CONSADJ are persisted by the
    # ledger posting transaction (single writer; the former document-level consigned writer was
    # removed).  Exact counts: T-21 receipt 2 + T-22 consume 4 + T-23 adjust 2 + T-23 return 2 = 10.
    intent_rows = (
        await db_session.execute(
            text(
                "SELECT intent_line_no, posting_rule_id, account_ref, debit_amount_base, "
                "       credit_amount_base, inventory_transaction_id, source_doc_id, source_doc_type, status "
                "  FROM platform.finance_journal_intent "
                " WHERE tenant_id = :t AND source_doc_type = 'CONSIGNMENT_TRANSFER' "
                " ORDER BY recorded_at, intent_line_no"
            ),
            {"t": world["tenant_id"]},
        )
    ).mappings().all()
    assert len(intent_rows) == 10, intent_rows
    assert all(row["inventory_transaction_id"] is not None for row in intent_rows)
    assert all(row["status"] == "RECORDED" for row in intent_rows)
    assert all(row["source_doc_type"] == "CONSIGNMENT_TRANSFER" for row in intent_rows)
    null_txn = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.finance_journal_intent "
                " WHERE tenant_id = :t AND source_doc_type = 'CONSIGNMENT_TRANSFER' "
                "   AND inventory_transaction_id IS NULL"
            ),
            {"t": world["tenant_id"]},
        )
    ).scalar_one()
    assert int(null_txn) == 0

    # Every intent ties to the transfer's posted ledger transaction (source_doc_id -> txn).
    posted_map = {
        UUID(str(row["id"])): UUID(str(row["posted_transaction_id"]))
        for row in (
            await db_session.execute(
                text(
                    "SELECT id, posted_transaction_id FROM consigned.consignment_ownership_transfer "
                    " WHERE tenant_id = :t AND posted_transaction_id IS NOT NULL"
                ),
                {"t": world["tenant_id"]},
            )
        ).mappings().all()
    }
    assert len(posted_map) == 4
    for row in intent_rows:
        assert row["inventory_transaction_id"] == posted_map[row["source_doc_id"]]

    def _lines(rule: str) -> list[tuple[str, str, Decimal, Decimal]]:
        return sorted(
            (
                row["posting_rule_id"],
                row["account_ref"],
                Decimal(str(row["debit_amount_base"])),
                Decimal(str(row["credit_amount_base"])),
            )
            for row in intent_rows
            if row["posting_rule_id"] == rule
        )

    # T-21 receipt 5 @ 5 = 25: Dr CONSIGNED_INVENTORY / Cr CONSIGNED_OFFSET.
    assert _lines("CONSRCPT") == [
        ("CONSRCPT", "CONSIGNED_INVENTORY", Decimal("25"), Decimal("0")),
        ("CONSRCPT", "CONSIGNED_OFFSET", Decimal("0"), Decimal("25")),
    ]
    # T-22 consume 2 @ 5 = 10: owned leg Dr ASSET / Cr ACCOUNTS_PAYABLE and consigned leg
    # Dr CONSIGNED_OFFSET / Cr CONSIGNED_INVENTORY (FS-04 §5.18 CONSOWN).
    assert _lines("CONSOWN") == [
        ("CONSOWN", "ACCOUNTS_PAYABLE", Decimal("0"), Decimal("10")),
        ("CONSOWN", "ASSET", Decimal("10"), Decimal("0")),
        ("CONSOWN", "CONSIGNED_INVENTORY", Decimal("0"), Decimal("10")),
        ("CONSOWN", "CONSIGNED_OFFSET", Decimal("10"), Decimal("0")),
    ]
    # T-23 adjust +1 @ 5 and return -1 @ 5: CONSIGNED_INVENTORY <-> CONSIGNED_ADJUSTMENT.
    assert _lines("CONSADJ") == [
        ("CONSADJ", "CONSIGNED_ADJUSTMENT", Decimal("0"), Decimal("5")),
        ("CONSADJ", "CONSIGNED_ADJUSTMENT", Decimal("5"), Decimal("0")),
        ("CONSADJ", "CONSIGNED_INVENTORY", Decimal("0"), Decimal("5")),
        ("CONSADJ", "CONSIGNED_INVENTORY", Decimal("5"), Decimal("0")),
    ]
    total_debit = sum((Decimal(str(row["debit_amount_base"])) for row in intent_rows), Decimal("0"))
    total_credit = sum((Decimal(str(row["credit_amount_base"])) for row in intent_rows), Decimal("0"))
    assert total_debit == total_credit == Decimal("55")

    # Replay of the T-21 receipt posting (same idempotency key) returns the existing transaction
    # and adds no intent rows.
    receipt_txn = posted_map[UUID(receipt_id)]
    receipt_key = (
        await db_session.execute(
            text(
                "SELECT idempotency_key FROM inventory_ledger.inventory_transaction "
                " WHERE tenant_id = :t AND id = :id"
            ),
            {"t": world["tenant_id"], "id": receipt_txn},
        )
    ).scalar_one()
    replay = await PostingPort(db_session, world["tenant_id"]).post_consigned_receipt(
        transaction_date="2026-10-23",
        source_doc_type="CONSIGNMENT_TRANSFER",
        source_doc_id=receipt_id,
        idempotency_key=receipt_key,
        movements=[
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["consigned_status_id"]),
                "ownership": "CONSIGNED",
                "qty": "5",
                "unit_cost": "5",
                "value_base": "25",
                "movement_type": "CONSIGNED_RECEIPT",
                "source_line_ref": "1",
                "details": [
                    {
                        "qty": "5",
                        "inventory_status_id": str(world["consigned_status_id"]),
                        "ownership": "CONSIGNED",
                    }
                ],
            }
        ],
    )
    assert replay["transaction_id"] == str(receipt_txn)
    assert replay.get("replayed") is True
    replayed_count = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.finance_journal_intent "
                " WHERE tenant_id = :t AND source_doc_type = 'CONSIGNMENT_TRANSFER'"
            ),
            {"t": world["tenant_id"]},
        )
    ).scalar_one()
    assert int(replayed_count) == 10


async def test_eligibility_and_guards(client, world) -> None:
    eligible = await client.get(
        "/api/v1/consignment/eligibility",
        params={
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "vendor_id": str(world["vendor_id"]),
        },
        headers=world["headers"],
    )
    assert eligible.status_code == 200 and eligible.json()["eligible"] is True, eligible.text
    assembly = await client.post(
        "/api/v1/consignment-agreements",
        json={"vendor_id": str(world["vendor_id"]), "start_date": "2026-01-01"},
        headers=world["headers"],
    )
    guard = await client.post("/api/v1/consignment/guards/validate", headers=world["headers"])
    assert guard.status_code == 200 and "ok" in guard.json()

    settings = await client.get("/api/v1/consignment/settings", headers=world["headers"])
    assert settings.status_code == 200 and settings.json()["items"]
    patched = await client.patch(
        "/api/v1/consignment/settings", json={"payment_trigger_default": "ON_CONSUMPTION"}, headers=world["headers"]
    )
    assert patched.status_code == 200

    terminate = await client.post(
        f"/api/v1/consignment-agreements/{assembly.json()['id']}/terminate",
        json={"reason": "test"},
        headers=world["headers"],
    )
    assert terminate.status_code in {200, 409}
