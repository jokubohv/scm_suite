"""Phase 4 P4-3 / D-09 provenance slice — ledger postings write ``platform.document_link`` edges.

Real-writer evidence on a disposable Postgres (``ledger_client`` / ``world`` / ``db_session``):

* receipt (T-01, ITEM_RECEIPT): ``LEDGER_SOURCE`` edge with the source document id, transaction id and
  abs header qty/amount; legacy ``inventory_transaction.source_doc_type/source_doc_id`` retained;
  idempotent replay (same key) writes neither a second transaction nor a second edge; the existing
  ``GET /api/v1/document-links`` read API returns the edge with filters.
* adjustment document (T-07, INVENTORY_ADJUSTMENT) and one-step transfer (T-09, INVENTORY_TRANSFER):
  edges point from the real document id to the posted transaction (balanced T-09 qty/amount is 0 —
  the ledger lines remain the signed truth).
* transfer order (T-10/T-11, TRANSFER_ORDER): one ``LEDGER_SOURCE`` edge per stage transaction from
  the order id; stage links remain the TO provenance authority and no edge links receipt/fulfilment
  to each other.
* import batch rows (INVENTORY_ADJUSTMENT): each imported row's T-07 transaction gets a
  ``LEDGER_SOURCE`` edge from its adjustment id (plus the existing batch/row links).
* reversal: original -> reversal ``LEDGER_REVERSAL`` edge + ``LEDGER_SOURCE`` on the reversal; a
  sourceless transaction reversal writes only ``LEDGER_REVERSAL``; reverse replay is idempotent.
* validation: unknown / inactive source types and a ``source_doc_id`` without a type are rejected
  422 with clear codes and write nothing; a registered type without an id stays a valid legacy label
  (no edge); a pre-0042 row with an unregistered free-text label still replays by idempotency key.
* global registry + tenant isolation: the registry is readable across tenants (no RLS); ledger
  edges are tenant-isolated by the existing ``platform.document_link`` RLS policy.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.api.deps import get_db, token_service
from app.core.repositories.artifacts import ArtifactsRepository
from app.modules.inventory_ledger.errors import LedgerError
from app.modules.inventory_ledger.service import LedgerService
from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world

pytestmark = pytest.mark.integration

DOCUMENT_LINK_READ_SCOPE = "platform.documentlink.read"


def _movement(world: dict[str, Any], *, qty: str = "5", unit_cost: str = "4", **extra: Any) -> dict[str, Any]:
    return {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": qty,
        "unit_cost": unit_cost,
        "movement_type": "RECEIPT",
        "source_line_ref": "1",
        **extra,
    }


def _idem(world: dict[str, Any], key: str) -> dict[str, str]:
    return world["headers"] | {"Idempotency-Key": key}


async def _link_rows(
    db_session: Any,
    tenant_id: Any,
    *,
    to_id: Any | None = None,
    from_id: Any | None = None,
    link_type: str | None = None,
) -> list[dict[str, Any]]:
    clauses = ["tenant_id = :tenant"]
    params: dict[str, Any] = {"tenant": tenant_id}
    if to_id is not None:
        clauses.append("to_id = :to_id")
        params["to_id"] = uuid.UUID(str(to_id))
    if from_id is not None:
        clauses.append("from_id = :from_id")
        params["from_id"] = uuid.UUID(str(from_id))
    if link_type is not None:
        clauses.append("link_type = :link_type")
        params["link_type"] = link_type
    rows = (
        await db_session.execute(
            text(
                "SELECT id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base "
                "FROM platform.document_link WHERE " + " AND ".join(clauses)
                + " ORDER BY link_type, from_type, created_at, id"
            ),
            params,
        )
    ).mappings().all()
    return [dict(row) for row in rows]


def _assert_source_link(row: dict[str, Any], *, tenant_id: Any, source_type: str, source_id: Any, txn_id: Any,
                        qty: str, amount: str) -> None:
    assert row["link_type"] == "LEDGER_SOURCE"
    assert row["tenant_id"] == tenant_id
    assert row["from_type"] == source_type
    assert row["from_id"] == uuid.UUID(str(source_id))
    assert row["to_type"] == "INVENTORY_TRANSACTION"
    assert row["to_id"] == uuid.UUID(str(txn_id))
    assert Decimal(str(row["qty"])) == Decimal(qty)
    assert Decimal(str(row["amount_base"])) == Decimal(amount)


async def _artifact_read_client(db_session: Any, world: dict[str, Any]) -> httpx.AsyncClient:
    """Existing platform artifacts app over the same session, with a document-link read token."""
    from app.api.main import create_app

    app = create_app()
    app.dependency_overrides[get_db] = _override_db(db_session)
    token, _claims = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=frozenset({DOCUMENT_LINK_READ_SCOPE}),
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    )


def _override_db(db_session: Any):
    async def _override():
        yield db_session

    return _override


# --------------------------------------------------------------------------- receipt + API read


async def test_receipt_posting_writes_ledger_source_link_with_qty_amount_and_replays(ledger_client, world, db_session) -> None:
    source_id = uuid.uuid4()
    payload = {
        "posting_type": "T-01",
        "transaction_date": "2026-10-23",
        "source_doc_type": "ITEM_RECEIPT",
        "source_doc_id": str(source_id),
        "external_ref": "prov-receipt-ext",
        "movements": [_movement(world, qty="5", unit_cost="4", value_base="20")],
    }
    first = await ledger_client.post(
        "/api/v1/inventory-transactions", json=payload, headers=_idem(world, "prov-receipt-key")
    )
    assert first.status_code == 201, first.text
    body = first.json()
    txn_id = body["transaction_id"]
    assert body["source_doc_type"] == "ITEM_RECEIPT" and body["source_doc_id"] == str(source_id)

    # Legacy header columns are retained (compatibility window) and match the edge's qty/amount basis.
    header = (
        await db_session.execute(
            text(
                "SELECT source_doc_type, source_doc_id, total_qty_base, total_value_base "
                "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND id = :id"
            ),
            {"t": world["tenant_id"], "id": uuid.UUID(txn_id)},
        )
    ).mappings().one()
    assert header["source_doc_type"] == "ITEM_RECEIPT" and header["source_doc_id"] == source_id
    assert Decimal(str(header["total_qty_base"])) == Decimal("5")
    assert Decimal(str(header["total_value_base"])) == Decimal("20")

    rows = await _link_rows(db_session, world["tenant_id"], to_id=txn_id)
    assert len(rows) == 1, rows
    _assert_source_link(
        rows[0], tenant_id=world["tenant_id"], source_type="ITEM_RECEIPT", source_id=source_id,
        txn_id=txn_id, qty="5", amount="20",
    )

    # Idempotent replay: same transaction/edge, no duplicate.
    replay = await ledger_client.post(
        "/api/v1/inventory-transactions", json=payload, headers=_idem(world, "prov-receipt-key")
    )
    assert replay.status_code in (200, 201), replay.text
    assert replay.json()["transaction_id"] == txn_id and replay.json().get("replayed") is True
    assert await _link_rows(db_session, world["tenant_id"], to_id=txn_id) == rows
    txn_count = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND source_doc_type = 'ITEM_RECEIPT' AND source_doc_id = :source"
            ),
            {"t": world["tenant_id"], "source": source_id},
        )
    ).scalar_one()
    assert int(txn_count) == 1

    # Existing /platform/document-links API read path returns the ledger edge (filters + detail).
    async with await _artifact_read_client(db_session, world) as api:
        listed = await api.get(
            "/api/v1/document-links",
            params={"link_type": "LEDGER_SOURCE", "to_type": "INVENTORY_TRANSACTION", "to_id": txn_id},
        )
        assert listed.status_code == 200, listed.text
        data = listed.json()
        assert data["count"] == 1
        item = data["items"][0]
        assert item["id"] == str(rows[0]["id"])
        assert item["link_type"] == "LEDGER_SOURCE" and item["from_type"] == "ITEM_RECEIPT"
        assert item["from_id"] == str(source_id) and item["to_id"] == txn_id
        assert Decimal(str(item["qty"])) == Decimal("5")
        assert Decimal(str(item["amount_base"])) == Decimal("20")
        detail = await api.get(f"/api/v1/document-links/{rows[0]['id']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["link"]["id"] == str(rows[0]["id"])
        # Filtering by a non-matching source type does not return it.
        other = await api.get("/api/v1/document-links", params={"from_type": "VENDOR_BILL"})
        assert other.status_code == 200 and other.json()["count"] == 0


# --------------------------------------------------------------------------- real documents: adj/transfer


async def test_adjustment_and_transfer_documents_write_source_links(ledger_client, world, db_session) -> None:
    # --- adjustment document: +6 @ 4 => edge qty 6 / amount 24 from the adjustment id.
    created_adj = await ledger_client.post(
        "/api/v1/inventory-adjustments",
        json={
            "transaction_date": "2026-10-23",
            "memo": "provenance adjustment",
            "lines": [{
                "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]), "qty_delta": "6", "unit_cost": "4",
            }],
        },
        headers=_idem(world, "prov-adj-create"),
    )
    assert created_adj.status_code == 201, created_adj.text
    adjustment = created_adj.json()
    posted_adj = await ledger_client.post(
        f"/api/v1/inventory-adjustments/{adjustment['id']}/post", headers=_idem(world, "prov-adj-post")
    )
    assert posted_adj.status_code == 200, posted_adj.text
    adj_txn_id = posted_adj.json()["transaction_id"]
    adj_rows = await _link_rows(db_session, world["tenant_id"], to_id=adj_txn_id)
    assert len(adj_rows) == 1, adj_rows
    _assert_source_link(
        adj_rows[0], tenant_id=world["tenant_id"], source_type="INVENTORY_ADJUSTMENT",
        source_id=adjustment["id"], txn_id=adj_txn_id, qty="6", amount="24",
    )
    adj_header = (
        await db_session.execute(
            text(
                "SELECT source_doc_type, source_doc_id FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": world["tenant_id"], "id": uuid.UUID(adj_txn_id)},
        )
    ).mappings().one()
    assert adj_header["source_doc_type"] == "INVENTORY_ADJUSTMENT"
    assert adj_header["source_doc_id"] == uuid.UUID(adjustment["id"])

    # --- one-step transfer document: 2 units to a second location => balanced T-09, link qty/amount 0.
    dest = await _insert_location(db_session, world["tenant_id"], code="PROV-DEST")
    created_tr = await ledger_client.post(
        "/api/v1/inventory-transfers",
        json={
            "transaction_date": "2026-10-23",
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(dest),
            "lines": [{"item_id": str(world["item_id"]), "qty": "2", "inventory_status_id": str(world["status_id"])}],
        },
        headers=_idem(world, "prov-tr-create"),
    )
    assert created_tr.status_code == 201, created_tr.text
    transfer = created_tr.json()
    posted_tr = await ledger_client.post(
        f"/api/v1/inventory-transfers/{transfer['id']}/post", headers=_idem(world, "prov-tr-post")
    )
    assert posted_tr.status_code == 200, posted_tr.text
    tr_txn_id = posted_tr.json()["transaction_id"]
    tr_header = (
        await db_session.execute(
            text(
                "SELECT transaction_type, source_doc_type, source_doc_id, total_qty_base, total_value_base "
                "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND id = :id"
            ),
            {"t": world["tenant_id"], "id": uuid.UUID(tr_txn_id)},
        )
    ).mappings().one()
    assert tr_header["transaction_type"] == "T-09"
    assert tr_header["source_doc_type"] == "INVENTORY_TRANSFER"
    assert tr_header["source_doc_id"] == uuid.UUID(transfer["id"])
    # Balanced header totals net to zero; the signed lines are the quantity/value truth.
    assert Decimal(str(tr_header["total_qty_base"])) == Decimal("0")
    tr_rows = await _link_rows(db_session, world["tenant_id"], to_id=tr_txn_id)
    assert len(tr_rows) == 1, tr_rows
    _assert_source_link(
        tr_rows[0], tenant_id=world["tenant_id"], source_type="INVENTORY_TRANSFER",
        source_id=transfer["id"], txn_id=tr_txn_id, qty="0", amount="0",
    )
    # And the movement is real: on-hand moved 6 -> 4 at source, 2 at destination.
    balances = (
        await db_session.execute(
            text(
                "SELECT location_id, sum(qty_on_hand) AS qty FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :t AND item_id = :item AND qty_class = 'ON_HAND' "
                "GROUP BY location_id"
            ),
            {"t": world["tenant_id"], "item": world["item_id"]},
        )
    ).mappings().all()
    assert {row["location_id"]: Decimal(str(row["qty"])) for row in balances} == {
        world["location_id"]: Decimal("4"), dest: Decimal("2"),
    }


# --------------------------------------------------------------------------- transfer order stages


async def test_transfer_order_stage_postings_write_ledger_source_links(ledger_client, world, db_session) -> None:
    # Stock at source for the whole-line TO.
    stock = await ledger_client.post(
        "/api/v1/inventory-transactions",
        json={
            "posting_type": "T-01", "transaction_date": "2026-10-23",
            "source_doc_type": "ITEM_RECEIPT", "source_doc_id": str(uuid.uuid4()),
            "movements": [_movement(world, qty="10", unit_cost="4", value_base="40")],
        },
        headers=_idem(world, "prov-to-stock"),
    )
    assert stock.status_code == 201, stock.text
    dest = await _insert_location(db_session, world["tenant_id"], code="PROV-TO-DEST")

    created = await ledger_client.post(
        "/api/v1/transfer-orders",
        json={
            "transaction_date": "2026-10-23", "from_location_id": str(world["location_id"]),
            "to_location_id": str(dest), "in_transit_ownership": "DAP",
            "lines": [{"item_id": str(world["item_id"]), "qty_requested": "6"}],
        },
        headers=_idem(world, "prov-to-create"),
    )
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    for action, key in (("submit", "prov-to-submit"), ("approve", "prov-to-approve")):
        response = await ledger_client.post(f"/api/v1/transfer-orders/{order_id}/{action}", headers=_idem(world, key))
        assert response.status_code == 200, response.text

    fulfilled = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/fulfil", json={"lines": [{"line_number": 1}]},
        headers=_idem(world, "prov-to-fulfil"),
    )
    assert fulfilled.status_code == 200, fulfilled.text
    t10_id = fulfilled.json()["transaction_id"]
    received = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/receive", json={"lines": [{"line_number": 1}]},
        headers=_idem(world, "prov-to-receive"),
    )
    assert received.status_code == 200, received.text
    t11_id = received.json()["transaction_id"]
    assert t10_id and t11_id and t10_id != t11_id

    stage_links = await ledger_client.get(f"/api/v1/transfer-orders/{order_id}/stage-links", headers=world["headers"])
    assert stage_links.status_code == 200, stage_links.text
    stages = stage_links.json()["items"]
    assert sorted(link["role"] for link in stages) == ["FULFILL", "RECEIPT"]
    assert {str(link["inventory_transaction_id"]) for link in stages} == {t10_id, t11_id}

    # One LEDGER_SOURCE edge per stage transaction, both from the transfer order doc id; the T-10 /
    # T-11 headers are balanced (qty/amount 0) as documented for internal movements.
    for txn_id, txn_type in ((t10_id, "T-10"), (t11_id, "T-11")):
        header = (
            await db_session.execute(
                text(
                    "SELECT transaction_type, source_doc_type, source_doc_id, total_qty_base, total_value_base "
                    "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND id = :id"
                ),
                {"t": world["tenant_id"], "id": uuid.UUID(txn_id)},
            )
        ).mappings().one()
        assert header["transaction_type"] == txn_type
        assert header["source_doc_type"] == "TRANSFER_ORDER" and header["source_doc_id"] == uuid.UUID(order_id)
        rows = await _link_rows(db_session, world["tenant_id"], to_id=txn_id)
        assert len(rows) == 1, rows
        _assert_source_link(
            rows[0], tenant_id=world["tenant_id"], source_type="TRANSFER_ORDER", source_id=order_id,
            txn_id=txn_id, qty=str(abs(Decimal(str(header["total_qty_base"])))),
            amount=str(abs(Decimal(str(header["total_value_base"])))),
        )
    # Stage links remain the TO provenance authority: one per role, never a txn->txn reversal edge.
    assert await _link_rows(db_session, world["tenant_id"], link_type="LEDGER_REVERSAL") == []


# --------------------------------------------------------------------------- imports


async def test_import_rows_write_ledger_source_links_from_their_adjustments(ledger_client, world, db_session) -> None:
    rows_payload = [
        {"item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
         "inventory_status_id": str(world["status_id"]), "qty": "7", "unit_cost": "3"},
        {"item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
         "inventory_status_id": str(world["status_id"]), "qty": "5", "unit_cost": "2"},
    ]
    created = await ledger_client.post(
        "/api/v1/imports",
        json={"import_type": "OPENING_BALANCE", "rows": rows_payload, "options": {"transaction_date": "2026-10-23"}},
        headers=_idem(world, "prov-imp-create"),
    )
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]
    validated = await ledger_client.post(f"/api/v1/imports/{batch_id}/validate", headers=_idem(world, "prov-imp-validate"))
    assert validated.status_code == 200, validated.text
    posted = await ledger_client.post(f"/api/v1/imports/{batch_id}/post", headers=_idem(world, "prov-imp-post"))
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED" and posted.json()["posted_count"] == 2

    rows_resp = await ledger_client.get(f"/api/v1/imports/{batch_id}/rows", headers=world["headers"])
    assert rows_resp.status_code == 200, rows_resp.text
    import_rows = rows_resp.json()["items"]
    assert len(import_rows) == 2
    for row in import_rows:
        assert row["status"] == "POSTED" and row["entity_type"] == "INVENTORY_ADJUSTMENT"
        adjustment_id = row["entity_id"]
        txn_id = row["inventory_transaction_id"]
        header = (
            await db_session.execute(
                text(
                    "SELECT transaction_type, source_doc_type, source_doc_id, total_qty_base, total_value_base, "
                    "import_batch_id FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND id = :id"
                ),
                {"t": world["tenant_id"], "id": uuid.UUID(txn_id)},
            )
        ).mappings().one()
        assert header["transaction_type"] == "T-07" and header["import_batch_id"] == uuid.UUID(batch_id)
        assert header["source_doc_type"] == "INVENTORY_ADJUSTMENT" and str(header["source_doc_id"]) == adjustment_id
        links = await _link_rows(db_session, world["tenant_id"], to_id=txn_id)
        assert len(links) == 1, links
        _assert_source_link(
            links[0], tenant_id=world["tenant_id"], source_type="INVENTORY_ADJUSTMENT",
            source_id=adjustment_id, txn_id=txn_id,
            qty=str(abs(Decimal(str(header["total_qty_base"])))),
            amount=str(abs(Decimal(str(header["total_value_base"])))),
        )
        # The import row -> adjustment -> transaction chain still resolves (import identity intact).
        chain = (
            await db_session.execute(
                text(
                    "SELECT a.status, a.adjustment_source, a.posted_transaction_id FROM inventory_ledger.inventory_adjustment a "
                    "WHERE a.tenant_id = :t AND a.id = :id"
                ),
                {"t": world["tenant_id"], "id": uuid.UUID(adjustment_id)},
            )
        ).mappings().one()
        assert chain["status"] == "POSTED" and chain["adjustment_source"] == "IMPORT"
        assert str(chain["posted_transaction_id"]) == txn_id


# --------------------------------------------------------------------------- reversals


async def test_reversal_writes_ledger_reversal_and_source_edges_idempotently(db_session) -> None:
    world = await seed_world(db_session, code_prefix="PROVREV")
    service = LedgerService(db_session, world["tenant_id"])
    source_id = uuid.uuid4()
    original = await service.post(
        {
            "posting_type": "T-01", "transaction_date": "2026-10-23",
            "source_doc_type": "ITEM_RECEIPT", "source_doc_id": source_id,
            "idempotency_key": "prov-rev-original",
            "movements": [_movement(world, qty="5", unit_cost="4", value_base="20")],
        }
    )
    original_id = original["transaction_id"]
    original_links = await _link_rows(db_session, world["tenant_id"], to_id=original_id)
    assert len(original_links) == 1
    _assert_source_link(
        original_links[0], tenant_id=world["tenant_id"], source_type="ITEM_RECEIPT", source_id=source_id,
        txn_id=original_id, qty="5", amount="20",
    )

    reversal = await service.reverse(original_id, reason="provenance reversal", idempotency_key="prov-rev-reverse")
    reversal_id = reversal["transaction_id"]
    assert reversal["reversal_of_transaction_id"] == original_id
    reversal_header = (
        await db_session.execute(
            text(
                "SELECT transaction_type, reversal_of_transaction_id, source_doc_type, source_doc_id, "
                "total_qty_base, total_value_base FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": world["tenant_id"], "id": uuid.UUID(reversal_id)},
        )
    ).mappings().one()
    assert reversal_header["transaction_type"] == "T-02"
    assert str(reversal_header["reversal_of_transaction_id"]) == original_id
    assert reversal_header["source_doc_type"] == "ITEM_RECEIPT" and reversal_header["source_doc_id"] == source_id
    assert Decimal(str(reversal_header["total_qty_base"])) == Decimal("-5")
    assert Decimal(str(reversal_header["total_value_base"])) == Decimal("-20")

    reversal_links = await _link_rows(db_session, world["tenant_id"], to_id=reversal_id)
    assert len(reversal_links) == 2, reversal_links
    by_type = {row["link_type"]: row for row in reversal_links}
    assert set(by_type) == {"LEDGER_SOURCE", "LEDGER_REVERSAL"}
    # source -> reversal (abs header qty/amount) AND original txn -> reversal txn.
    _assert_source_link(
        by_type["LEDGER_SOURCE"], tenant_id=world["tenant_id"], source_type="ITEM_RECEIPT",
        source_id=source_id, txn_id=reversal_id, qty="5", amount="20",
    )
    rev = by_type["LEDGER_REVERSAL"]
    assert rev["from_type"] == "INVENTORY_TRANSACTION" and rev["from_id"] == uuid.UUID(original_id)
    assert rev["to_type"] == "INVENTORY_TRANSACTION" and rev["to_id"] == uuid.UUID(reversal_id)
    assert Decimal(str(rev["qty"])) == Decimal("5") and Decimal(str(rev["amount_base"])) == Decimal("20")
    # Original keeps its single LEDGER_SOURCE edge; no extra reverse-direction duplicate.
    assert await _link_rows(db_session, world["tenant_id"], to_id=original_id) == original_links

    # Replay of reverse(): returns the existing reversal, no new txn/edge.
    replay = await service.reverse(original_id, reason="again", idempotency_key="prov-rev-reverse-2")
    assert replay["transaction_id"] == reversal_id
    assert await _link_rows(db_session, world["tenant_id"], to_id=reversal_id) == reversal_links

    # A sourceless transaction still gets the original -> reversal edge (and no LEDGER_SOURCE).
    sourceless = await service.post(
        {
            "posting_type": "T-07", "transaction_date": "2026-10-23",
            "idempotency_key": "prov-rev-sourceless",
            "movements": [{
                "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]), "qty": "2", "unit_cost": "4",
                "value_base": "8", "movement_type": "ADJUSTMENT", "source_line_ref": "1",
            }],
        }
    )
    assert await _link_rows(db_session, world["tenant_id"], to_id=sourceless["transaction_id"]) == []
    sourceless_rev = await service.reverse(
        sourceless["transaction_id"], reason="sourceless reversal", idempotency_key="prov-rev-sourceless-rev"
    )
    links = await _link_rows(db_session, world["tenant_id"], to_id=sourceless_rev["transaction_id"])
    assert len(links) == 1 and links[0]["link_type"] == "LEDGER_REVERSAL"
    assert links[0]["from_id"] == uuid.UUID(sourceless["transaction_id"])
    assert links[0]["to_id"] == uuid.UUID(sourceless_rev["transaction_id"])
    assert Decimal(str(links[0]["qty"])) == Decimal("2") and Decimal(str(links[0]["amount_base"])) == Decimal("8")


# --------------------------------------------------------------------------- validation / compatibility


async def test_unknown_inactive_untyped_and_legacy_source_semantics(db_session) -> None:
    world = await seed_world(db_session, code_prefix="PROVVAL")
    service = LedgerService(db_session, world["tenant_id"])
    base = {
        "posting_type": "T-01", "transaction_date": "2026-10-23",
        "movements": [_movement(world, qty="3", unit_cost="4", value_base="12")],
    }

    # 1. Unknown source type + id: clear 422, nothing written.
    with pytest.raises(LedgerError) as unknown:
        await service.post(
            base | {"source_doc_type": "NOT_A_REGISTERED_TYPE", "source_doc_id": str(uuid.uuid4()),
                    "idempotency_key": "prov-val-unknown"}
        )
    assert unknown.value.code == "UNKNOWN_SOURCE_DOCUMENT_TYPE" and unknown.value.http_status == 422
    assert "platform.source_document_type" in str(unknown.value)
    assert await _count_where(db_session, "inventory_ledger.inventory_transaction", {"tenant_id": world["tenant_id"]}) == 0
    assert await _count_where(db_session, "platform.document_link", {"tenant_id": world["tenant_id"]}) == 0

    # 2. A source_doc_id without a source type cannot write a typed edge -> 422.
    with pytest.raises(LedgerError) as untyped:
        await service.post(base | {"source_doc_id": str(uuid.uuid4()), "idempotency_key": "prov-val-untyped"})
    assert untyped.value.code == "SOURCE_DOCUMENT_TYPE_REQUIRED"
    assert await _count_where(db_session, "inventory_ledger.inventory_transaction", {"tenant_id": world["tenant_id"]}) == 0

    # 3. Inactive (retired) code: clear 422; re-activating makes the same posting valid.
    await db_session.execute(
        text("UPDATE platform.source_document_type SET is_active = false WHERE code = 'SPECIAL_ORDER_LINK'")
    )
    with pytest.raises(LedgerError) as inactive:
        await service.post(
            base | {"source_doc_type": "SPECIAL_ORDER_LINK", "source_doc_id": str(uuid.uuid4()),
                    "idempotency_key": "prov-val-inactive"}
        )
    assert inactive.value.code == "SOURCE_DOCUMENT_TYPE_INACTIVE"
    assert await _count_where(db_session, "inventory_ledger.inventory_transaction", {"tenant_id": world["tenant_id"]}) == 0
    await db_session.execute(
        text("UPDATE platform.source_document_type SET is_active = true WHERE code = 'SPECIAL_ORDER_LINK'")
    )

    # 4. A registered type with no id stays a valid legacy label: txn written, no edge.
    label_only = await service.post(
        base | {"source_doc_type": "ITEM_RECEIPT", "idempotency_key": "prov-val-label-only"}
    )
    assert label_only["source_doc_type"] == "ITEM_RECEIPT" and label_only["source_doc_id"] is None
    assert await _link_rows(db_session, world["tenant_id"], to_id=label_only["transaction_id"]) == []

    # 5. Legacy row compatibility: a pre-0042 row with an unregistered free-text label replays by
    #    idempotency key without re-validation and without a backfilled edge.
    legacy_txn_id, legacy_source_id = uuid.uuid4(), uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, source_doc_type, "
            " source_doc_id, total_qty_base, total_value_base, idempotency_key) "
            "VALUES (:id, :t, 'T-01', DATE '2026-10-23', 100, 'LEGACY_CUSTOM', :source, 3, 12, 'prov-val-legacy-replay')"
        ),
        {"id": legacy_txn_id, "t": world["tenant_id"], "source": legacy_source_id},
    )
    replay = await service.post(
        base | {"source_doc_type": "LEGACY_CUSTOM", "source_doc_id": str(legacy_source_id),
                "idempotency_key": "prov-val-legacy-replay"}
    )
    assert replay["transaction_id"] == str(legacy_txn_id) and replay.get("replayed") is True
    assert replay["source_doc_type"] == "LEGACY_CUSTOM"
    assert await _link_rows(db_session, world["tenant_id"], to_id=legacy_txn_id) == []


async def test_reversal_of_legacy_unknown_source_passes_through_without_ledger_source_edge(db_session) -> None:
    """Compatibility: a pre-0042 row with an unregistered label stays reversible (LEDGER_REVERSAL only)."""
    world = await seed_world(db_session, code_prefix="PROVLEG")
    service = LedgerService(db_session, world["tenant_id"])
    base = await service.post(
        {
            "posting_type": "T-01", "transaction_date": "2026-10-23",
            "source_doc_type": "ITEM_RECEIPT", "source_doc_id": str(uuid.uuid4()),
            "idempotency_key": "prov-legacy-base",
            "movements": [_movement(world, qty="5", unit_cost="4", value_base="20")],
        }
    )
    # Reproduce a pre-0042 header/line with an unregistered free-text source label (clone of the
    # real posted row, new ids/sequence/key; the shared balance/cost state supplies the position).
    legacy_txn_id, legacy_source_id = uuid.uuid4(), uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, source_doc_type, "
            " source_doc_id, currency_code, exchange_rate, total_qty_base, total_value_base, idempotency_key) "
            "SELECT :new_id, tenant_id, transaction_type, transaction_date, 2, ' LEGACY_CUSTOM ', :source, "
            " currency_code, exchange_rate, total_qty_base, total_value_base, 'prov-legacy-original' "
            "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND id = :base"
        ),
        {"new_id": legacy_txn_id, "source": legacy_source_id, "t": world["tenant_id"], "base": uuid.UUID(base["transaction_id"])},
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction_line "
            "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, inventory_status_id, "
            " ownership, qty_class, lot_id, serial_id, uom_id, qty_uom, conversion_factor, qty_base, value_base, "
            " value_txn, unit_cost, movement_type, movement_direction, reason_code_id, source_line_ref, class_ref, "
            " department_ref, subsidiary_ref, cost_object_id, cost_estimated, transaction_date, created_at, updated_at, version) "
            "SELECT gen_random_uuid(), tenant_id, :new_id, line_number, item_id, location_id, inventory_status_id, "
            " ownership, qty_class, lot_id, serial_id, uom_id, qty_uom, conversion_factor, qty_base, value_base, "
            " value_txn, unit_cost, movement_type, movement_direction, reason_code_id, source_line_ref, class_ref, "
            " department_ref, subsidiary_ref, cost_object_id, cost_estimated, transaction_date, now(), now(), 1 "
            "FROM inventory_ledger.inventory_transaction_line WHERE tenant_id = :t AND inventory_transaction_id = :base"
        ),
        {"new_id": legacy_txn_id, "t": world["tenant_id"], "base": uuid.UUID(base["transaction_id"])},
    )
    assert await _link_rows(db_session, world["tenant_id"], to_id=legacy_txn_id) == []

    # Reversal inherits the legacy label/id on the header (compatibility), writes ONLY the
    # original -> reversal LEDGER_REVERSAL edge (no LEDGER_SOURCE from an unregistered code).
    reversal = await service.reverse(legacy_txn_id, reason="legacy reversal", idempotency_key="prov-legacy-reverse")
    reversal_id = reversal["transaction_id"]
    header = (
        await db_session.execute(
            text(
                "SELECT transaction_type, reversal_of_transaction_id, source_doc_type, source_doc_id "
                "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND id = :id"
            ),
            {"t": world["tenant_id"], "id": uuid.UUID(reversal_id)},
        )
    ).mappings().one()
    assert header["transaction_type"] == "T-02"
    assert header["reversal_of_transaction_id"] == legacy_txn_id
    assert header["source_doc_type"] == "LEGACY_CUSTOM" and header["source_doc_id"] == legacy_source_id
    links = await _link_rows(db_session, world["tenant_id"], to_id=reversal_id)
    assert [row["link_type"] for row in links] == ["LEDGER_REVERSAL"]
    assert links[0]["from_id"] == legacy_txn_id and links[0]["to_id"] == uuid.UUID(reversal_id)
    assert Decimal(str(links[0]["qty"])) == Decimal("5") and Decimal(str(links[0]["amount_base"])) == Decimal("20")
    assert await _link_rows(db_session, world["tenant_id"], to_id=legacy_txn_id) == []

    # An arbitrary NEW posting with that legacy label is still rejected (no general pass-through).
    with pytest.raises(LedgerError) as unknown:
        await service.post(
            {
                "posting_type": "T-01", "transaction_date": "2026-10-23",
                "source_doc_type": "LEGACY_CUSTOM", "source_doc_id": str(uuid.uuid4()),
                "idempotency_key": "prov-legacy-new",
                "movements": [_movement(world, qty="1", unit_cost="4", value_base="4")],
            }
        )
    assert unknown.value.code == "UNKNOWN_SOURCE_DOCUMENT_TYPE"


async def test_reversal_of_row_on_retired_code_passes_through_while_new_postings_are_refused(db_session) -> None:
    """A code retired after posting: new provenance refused, but the existing row remains reversible."""
    world = await seed_world(db_session, code_prefix="PROVRET")
    service = LedgerService(db_session, world["tenant_id"])
    source_id = uuid.uuid4()
    original = await service.post(
        {
            "posting_type": "T-01", "transaction_date": "2026-10-23",
            "source_doc_type": "SPECIAL_ORDER_LINK", "source_doc_id": str(source_id),
            "idempotency_key": "prov-retired-original",
            "movements": [_movement(world, qty="4", unit_cost="5", value_base="20")],
        }
    )
    original_links = await _link_rows(db_session, world["tenant_id"], to_id=original["transaction_id"])
    assert len(original_links) == 1 and original_links[0]["link_type"] == "LEDGER_SOURCE"

    await db_session.execute(
        text("UPDATE platform.source_document_type SET is_active = false WHERE code = 'SPECIAL_ORDER_LINK'")
    )
    with pytest.raises(LedgerError) as refused:
        await service.post(
            {
                "posting_type": "T-07", "transaction_date": "2026-10-23",
                "source_doc_type": "SPECIAL_ORDER_LINK", "source_doc_id": str(uuid.uuid4()),
                "idempotency_key": "prov-retired-new",
                "movements": [{
                    "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]), "qty": "1", "unit_cost": "5",
                    "value_base": "5", "movement_type": "ADJUSTMENT", "source_line_ref": "1",
                }],
            }
        )
    assert refused.value.code == "SOURCE_DOCUMENT_TYPE_INACTIVE"

    reversal = await service.reverse(
        original["transaction_id"], reason="retired code reversal", idempotency_key="prov-retired-reverse"
    )
    links = await _link_rows(db_session, world["tenant_id"], to_id=reversal["transaction_id"])
    assert [row["link_type"] for row in links] == ["LEDGER_REVERSAL"]
    assert links[0]["from_id"] == uuid.UUID(original["transaction_id"])
    assert Decimal(str(links[0]["qty"])) == Decimal("4") and Decimal(str(links[0]["amount_base"])) == Decimal("20")
    # The original edge is untouched; no source edge was fabricated for the retired code.
    assert await _link_rows(db_session, world["tenant_id"], to_id=original["transaction_id"]) == original_links


async def _count_where(db_session: Any, table: str, where: dict[str, Any]) -> int:
    clauses = " AND ".join(f"{column} = :{column}" for column in where)
    return int(
        (await db_session.execute(text(f"SELECT count(*) FROM {table} WHERE {clauses}"), where)).scalar_one()
    )


# --------------------------------------------------------------------------- global registry / RLS


async def test_registry_is_global_and_ledger_edges_are_tenant_isolated(db_session) -> None:
    world_a = await seed_world(db_session, code_prefix="PROVA")
    world_b = await seed_world(db_session, code_prefix="PROVB")
    service_a = LedgerService(db_session, world_a["tenant_id"])
    service_b = LedgerService(db_session, world_b["tenant_id"])
    # The same source-document UUID in two tenants exercises tenant isolation of the edge key.
    shared_source_id = uuid.uuid4()
    txn_a = await service_a.post(
        {
            "posting_type": "T-01", "transaction_date": "2026-10-23",
            "source_doc_type": "ITEM_RECEIPT", "source_doc_id": shared_source_id,
            "idempotency_key": "prov-iso-a",
            "movements": [_movement(world_a, qty="2", unit_cost="5", value_base="10")],
        }
    )
    txn_b = await service_b.post(
        {
            "posting_type": "T-01", "transaction_date": "2026-10-23",
            "source_doc_type": "ITEM_RECEIPT", "source_doc_id": shared_source_id,
            "idempotency_key": "prov-iso-b",
            "movements": [_movement(world_b, qty="3", unit_cost="5", value_base="15")],
        }
    )
    rows_a = await _link_rows(db_session, world_a["tenant_id"], from_id=shared_source_id)
    rows_b = await _link_rows(db_session, world_b["tenant_id"], from_id=shared_source_id)
    assert len(rows_a) == 1 and rows_a[0]["to_id"] == uuid.UUID(txn_a["transaction_id"])
    assert len(rows_b) == 1 and rows_b[0]["to_id"] == uuid.UUID(txn_b["transaction_id"])
    assert rows_a[0]["id"] != rows_b[0]["id"]

    # Repository read used by /platform/document-links is tenant-filtered.
    repo = ArtifactsRepository(db_session)
    listed_a = await repo.list_document_links(world_a["tenant_id"], link_type="LEDGER_SOURCE")
    listed_b = await repo.list_document_links(world_b["tenant_id"], link_type="LEDGER_SOURCE")
    assert [row["id"] for row in listed_a] == [rows_a[0]["id"]]
    assert [row["id"] for row in listed_b] == [rows_b[0]["id"]]

    # Registry is global reference data: no RLS, every tenant context sees all 35 codes.
    assert await db_session.scalar(
        text("SELECT relrowsecurity FROM pg_class WHERE oid = 'platform.source_document_type'::regclass")
    ) is False
    assert await db_session.scalar(text("SELECT count(*) FROM platform.source_document_type")) == 35

    # Behavioural RLS probe: a non-owner role with app.tenant_id set sees only its tenant's edges
    # (existing platform.document_link tenant_isolation policy) and the global registry.
    role = f"prov_rls_{uuid.uuid4().hex[:8]}"
    await db_session.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
    await db_session.execute(text(f'GRANT USAGE ON SCHEMA platform TO "{role}"'))
    await db_session.execute(
        text(f'GRANT SELECT ON platform.document_link, platform.source_document_type TO "{role}"')
    )
    await db_session.execute(text(f'SET LOCAL ROLE "{role}"'))
    await db_session.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(world_a["tenant_id"])})
    visible_a = (await db_session.execute(text("SELECT id, tenant_id FROM platform.document_link"))).mappings().all()
    assert {row["id"] for row in visible_a} == {rows_a[0]["id"]}
    assert {row["tenant_id"] for row in visible_a} == {world_a["tenant_id"]}
    assert await db_session.scalar(text("SELECT count(*) FROM platform.source_document_type")) == 35
    await db_session.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(world_b["tenant_id"])})
    visible_b = (await db_session.execute(text("SELECT id, tenant_id FROM platform.document_link"))).mappings().all()
    assert {row["id"] for row in visible_b} == {rows_b[0]["id"]}
    await db_session.execute(text("RESET ROLE"))
