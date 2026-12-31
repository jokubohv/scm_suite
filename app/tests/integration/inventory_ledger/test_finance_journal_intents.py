"""F2 / F7 / DM-PLAT-11 / INV-29: ledger postings persist finance journal intents.

Real Postgres (rollback-isolated) + real ``PostingPort``/``LedgerCostingAdapter``/costing engine.
For every ledger posting that emits GL instructions this suite asserts:

* the persisted ``platform.finance_journal_intent`` row count equals the costing engine's
  instruction count (captured from ``CostingPort.value_movement`` during the real posting);
* exact rule/account/debit/credit/qty/uom/segment/source/ledger-sequence/idempotency fields;
* balanced instruction sets (Σ debit = Σ credit) and the posting-wide ``intent_line_no`` key;
* replay/retry idempotency (no duplicates, no errors); reversals persist their own set while the
  original rows stay; rollback removes the posting transaction and its intents together;
* readback through ``GET /api/v1/finance/journal-intents`` (list filters + detail payload).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.api.deps import get_db, token_service
from app.api.main import create_app
from app.modules.costing.service import CostingService
from app.modules.inventory_ledger.facade import PostingPort
from app.modules.inventory_ledger.finance_intents import persist_journal_intents
from app.modules.item_master import tables as item_tables
from app.modules.item_master.service import ItemMasterService
from app.tests.integration.inventory_ledger.conftest import _insert_location

pytestmark = pytest.mark.integration

FINANCE_SCOPES = frozenset({"platform.finance.read"})


# --------------------------------------------------------------------------- fixtures/helpers --
@pytest.fixture()
def engine_capture(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture every ``CostingPort.value_movement`` result during the current test."""
    from app.contracts.costing import CostingPort

    captured: list[dict[str, Any]] = []
    original = CostingPort.value_movement

    def wrapper(self: Any, movement: Any, ctx: Any, state: Any, layers: Any, settings: Any = None) -> Any:
        result = original(self, movement, ctx, state, layers, settings)
        captured.append(
            {
                "posting_rule_id": movement.posting_rule_id,
                "movement_type": movement.movement_type,
                "intents": list(result.gl_intents),
            }
        )
        return result

    monkeypatch.setattr(CostingPort, "value_movement", wrapper)
    return captured


@pytest.fixture()
async def finance_client(db_session: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def _finance_headers(world: dict[str, Any]) -> dict[str, str]:
    token, _claims = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=FINANCE_SCOPES,
    )
    return {"Authorization": f"Bearer {token}"}


async def _create_item(
    db_session: Any, tenant_id: uuid.UUID, *, method: str = "AVERAGE", initial_cost: str = "5", prefix: str = "F2"
) -> uuid.UUID:
    item = await ItemMasterService(db_session, tenant_id).create_item(
        {
            "item_number": f"{prefix}-{uuid.uuid4().hex[:8]}",
            "display_name": f"{prefix} Item",
            "item_type_code": "INVENTORY",
            "inventory": {"initial_cost": initial_cost, "costing_method": method},
        }
    )
    return uuid.UUID(item["id"])


async def _insert_uom(db_session: Any, tenant_id: uuid.UUID, *, base_uom_id: uuid.UUID | None = None) -> uuid.UUID:
    """Insert a tenant UoM row so a posting line can reference ``uom_id`` (fk_line_uom)."""
    uom_type_id = uuid.uuid4()
    await db_session.execute(
        item_tables.uom_type.insert().values(
            id=uom_type_id,
            tenant_id=tenant_id,
            name="Quantity",
            code=f"QTY-{uuid.uuid4().hex[:6]}",
            base_uom_id=base_uom_id,
            is_active=True,
            version=1,
        )
    )
    uom_id = uuid.uuid4()
    await db_session.execute(
        item_tables.uom.insert().values(
            id=uom_id,
            tenant_id=tenant_id,
            uom_type_id=uom_type_id,
            code=f"EA-{uuid.uuid4().hex[:6]}",
            name="Each",
            conversion_factor=Decimal("1"),
            is_base=True,
            rounding_precision=4,
            is_active=True,
            version=1,
        )
    )
    return uom_id


async def _activate_standard(
    db_session: Any, tenant_id: uuid.UUID, item_id: uuid.UUID, *, unit_cost: str
) -> None:
    costing = CostingService(db_session, tenant_id)
    category = await costing.create_category(
        {"code": f"MAT-{uuid.uuid4().hex[:5]}", "name": "Material", "category_type": "MATERIAL"}
    )
    version = await costing.create_version(
        {"code": f"STD-{uuid.uuid4().hex[:5]}", "name": "Standard V1", "effective_from": "2026-01-01"}
    )
    await costing.upsert_planned_standards(
        version["id"],
        {"lines": [{"item_id": str(item_id), "cost_category_id": category["id"], "unit_cost": unit_cost}]},
    )
    await costing.approve_version(version["id"], {})
    await costing.activate_version(version["id"])


def _receipt(
    item_id: uuid.UUID,
    location_id: uuid.UUID,
    status_id: uuid.UUID,
    *,
    qty: str = "10",
    unit_cost: str = "5",
    key: str,
    source_doc_id: uuid.UUID | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    movement: dict[str, Any] = {
        "item_id": str(item_id),
        "location_id": str(location_id),
        "inventory_status_id": str(status_id),
        "qty": qty,
        "unit_cost": unit_cost,
        "movement_type": "RECEIPT",
        "source_line_ref": "1",
    }
    if extra:
        movement.update(extra)
    return {
        "transaction_date": "2026-10-23",
        "source_doc_type": "ITEM_RECEIPT",
        "source_doc_id": source_doc_id or uuid.uuid4(),
        "idempotency_key": key,
        "movements": [movement],
    }


async def _rows(db_session: Any, tenant_id: uuid.UUID, transaction_id: Any) -> list[dict[str, Any]]:
    result = await db_session.execute(
        text(
            "SELECT * FROM platform.finance_journal_intent "
            "WHERE tenant_id = :tenant AND inventory_transaction_id = :txn ORDER BY intent_line_no"
        ),
        {"tenant": tenant_id, "txn": uuid.UUID(str(transaction_id))},
    )
    return [dict(row) for row in result.mappings().all()]


def _summaries(rows: list[dict[str, Any]]) -> list[tuple[str, str, Decimal, Decimal]]:
    return [
        (row["posting_rule_id"], row["account_ref"], Decimal(str(row["debit_amount_base"])), Decimal(str(row["credit_amount_base"])))
        for row in rows
    ]


def _assert_balanced(rows: list[dict[str, Any]]) -> None:
    assert rows, "expected at least one finance journal intent row"
    total_debit = sum((Decimal(str(row["debit_amount_base"])) for row in rows), Decimal("0"))
    total_credit = sum((Decimal(str(row["credit_amount_base"])) for row in rows), Decimal("0"))
    assert total_debit == total_credit, f"unbalanced intents: Dr {total_debit} != Cr {total_credit}"
    assert [row["intent_line_no"] for row in rows] == list(range(1, len(rows) + 1))


def _nets(rows: list[dict[str, Any]]) -> dict[str, Decimal]:
    """Net debit-minus-credit per account (positive = net debit)."""
    out: dict[str, Decimal] = {}
    for row in rows:
        account = str(row["account_ref"])
        out[account] = (
            out.get(account, Decimal("0"))
            + Decimal(str(row["debit_amount_base"]))
            - Decimal(str(row["credit_amount_base"]))
        )
    return out


def _assert_engine_count(engine_capture: list[dict[str, Any]], rows: list[dict[str, Any]]) -> None:
    engine_count = sum(len(call["intents"]) for call in engine_capture)
    assert len(rows) == engine_count, f"persisted rows {len(rows)} != engine instructions {engine_count}"


async def _stock(port: PostingPort, world: dict[str, Any], item_id: uuid.UUID, *, qty: str = "10", unit_cost: str = "5", key: str | None = None) -> dict[str, Any]:
    return await port.post_receipt(
        **_receipt(
            item_id,
            world["location_id"],
            world["status_id"],
            qty=qty,
            unit_cost=unit_cost,
            key=key or f"stock-{uuid.uuid4().hex}",
        )
    )


# ------------------------------------------------------------------------------- T-01 / API ----
async def test_t01_receipt_persists_exact_intents_and_api_readback(
    db_session: Any, world: dict[str, Any], finance_client: httpx.AsyncClient, engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    uom_id = await _insert_uom(db_session, tenant_id)
    doc_id = uuid.uuid4()
    key = f"t01-{uuid.uuid4().hex}"
    result = await port.post_receipt(
        transaction_date="2026-10-23",
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=doc_id,
        idempotency_key=key,
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "3",
                "qty_uom": "3",
                "uom_id": str(uom_id),
                "conversion_factor": "1",
                "unit_cost": "10",
                "movement_type": "RECEIPT",
                "source_line_ref": "1",
                "class_ref": "CLASS-A",
                "department_ref": "DEPT-1",
                "subsidiary_ref": "SUB-1",
            }
        ],
    )
    txn_id = result["transaction_id"]
    rows = await _rows(db_session, tenant_id, txn_id)
    _assert_engine_count(engine_capture, rows)
    _assert_balanced(rows)
    assert len(rows) == 2
    assert _summaries(rows) == [
        ("RCPT", "ASSET", Decimal("30"), Decimal("0")),
        ("RCPT", "ACCRUED_PURCHASES", Decimal("0"), Decimal("30")),
    ]
    for index, row in enumerate(rows, start=1):
        assert row["tenant_id"] == tenant_id
        assert row["intent_line_no"] == index
        assert row["inventory_transaction_id"] == uuid.UUID(txn_id)
        assert row["ledger_sequence"] == result["ledger_sequence"]
        assert row["idempotency_key"] == key
        assert row["source_doc_type"] == "ITEM_RECEIPT"
        assert row["source_doc_id"] == doc_id
        assert row["amount_txn"] == Decimal("30")
        assert row["currency_code"] == "USD"
        assert row["exchange_rate"] == Decimal("1")
        assert row["qty"] == Decimal("3")
        assert row["uom_id"] == uom_id
        assert row["segments"] == {
            "class_ref": "CLASS-A",
            "department_ref": "DEPT-1",
            "subsidiary_ref": "SUB-1",
        }
        assert row["status"] == "RECORDED"
        assert row["acknowledged_at"] is None
        payload = row["intent_payload"]
        assert payload["transaction_type"] == "T-01"
        assert payload["movement_type"] == "RECEIPT"
        assert payload["ledger_line_number"] == 1
        assert payload["item_id"] == str(item_id)
        assert payload["posting_rule_id"] == row["posting_rule_id"]
        assert payload["account_ref"] == row["account_ref"]
        assert payload["transaction_date"] == "2026-10-23"

    # FS-00 finance read API readback (list filters + detail payload).
    headers = _finance_headers(world)
    listed = await finance_client.get(
        "/api/v1/finance/journal-intents", params={"transaction_id": txn_id}, headers=headers
    )
    assert listed.status_code == 200, listed.text
    listed_body = listed.json()
    assert listed_body["count"] == 2
    assert {item["id"] for item in listed_body["items"]} == {str(row["id"]) for row in rows}
    by_rule = await finance_client.get(
        "/api/v1/finance/journal-intents", params={"posting_rule_id": "RCPT"}, headers=headers
    )
    assert by_rule.status_code == 200
    assert {item["id"] for item in by_rule.json()["items"]} == {str(row["id"]) for row in rows}
    assert "intent_payload" not in listed_body["items"][0]
    detail = await finance_client.get(
        f"/api/v1/finance/journal-intents/{rows[0]['id']}", headers=headers
    )
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["posting_rule_id"] == "RCPT"
    assert detail_body["debit_amount_base"] == "30.000000000000"
    assert detail_body["qty"] == "3.000000000000"
    assert detail_body["segments"] == rows[0]["segments"]
    assert detail_body["intent_payload"]["transaction_type"] == "T-01"


# --------------------------------------------------------------------------- T-02 reversal -----
async def test_t02_reversal_persists_own_set_and_retains_original(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    receipt = await _stock(port, world, item_id, qty="4", unit_cost="5", key=f"t01-{uuid.uuid4().hex}")
    original_txn = receipt["transaction_id"]
    original_rows = await _rows(db_session, tenant_id, original_txn)
    assert len(original_rows) == 2
    assert {row["posting_rule_id"] for row in original_rows} == {"RCPT"}

    engine_capture.clear()
    reversal_key = f"t02-{uuid.uuid4().hex}"
    reversal = await port.reverse(original_txn, reason="t02 reversal test", idempotency_key=reversal_key)
    reversal_txn = reversal["transaction_id"]
    assert reversal["transaction_type"] == "T-02"
    assert reversal["reversal_of_transaction_id"] == original_txn

    reversal_rows = await _rows(db_session, tenant_id, reversal_txn)
    _assert_engine_count(engine_capture, reversal_rows)
    _assert_balanced(reversal_rows)
    assert len(reversal_rows) == 2
    assert _summaries(reversal_rows) == [
        ("RCPT_REV", "ACCRUED_PURCHASES", Decimal("20"), Decimal("0")),
        ("RCPT_REV", "ASSET", Decimal("0"), Decimal("20")),
    ]
    for row in reversal_rows:
        assert row["inventory_transaction_id"] == uuid.UUID(reversal_txn)
        assert row["inventory_transaction_id"] != uuid.UUID(original_txn)
        assert row["idempotency_key"] == reversal_key
        assert row["posting_rule_id"] == "RCPT_REV"
        assert row["source_doc_type"] == "ITEM_RECEIPT"
        assert row["status"] == "RECORDED"
        assert row["intent_payload"]["reversal_of_transaction_id"] == original_txn
        assert row["intent_payload"]["reversal_reason"] == "t02 reversal test"
        assert row["qty"] == Decimal("-4")

    # Original intent set is append-only and retained unchanged.
    assert await _rows(db_session, tenant_id, original_txn) == original_rows
    # Reversing again is idempotent: same reversal txn, no duplicate intents.
    again = await port.reverse(original_txn, reason="t02 reversal test", idempotency_key=f"t02-again-{uuid.uuid4().hex}")
    assert again["transaction_id"] == reversal_txn
    assert len(await _rows(db_session, tenant_id, reversal_txn)) == 2


# ------------------------------------------------------------------------------- T-07 ADJ ------
async def test_t07_adjustment_intents_directions_and_balance(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    await _stock(port, world, item_id, qty="10", unit_cost="5", key=f"t07-stock-{uuid.uuid4().hex}")

    # Positive adjustment (+2 @ 5): Dr ASSET 10 / Cr INVENTORY_ADJUSTMENT 10.
    engine_capture.clear()
    up = await port.post_adjustment(
        transaction_date="2026-10-23",
        source_doc_type="INVENTORY_ADJUSTMENT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t07-up-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "2",
                "unit_cost": "5",
                "movement_type": "ADJUSTMENT",
                "source_line_ref": "1",
                "class_ref": "CLASS-ADJ",
            }
        ],
    )
    up_rows = await _rows(db_session, tenant_id, up["transaction_id"])
    _assert_engine_count(engine_capture, up_rows)
    _assert_balanced(up_rows)
    assert _summaries(up_rows) == [
        ("ADJ", "ASSET", Decimal("10"), Decimal("0")),
        ("ADJ", "INVENTORY_ADJUSTMENT", Decimal("0"), Decimal("10")),
    ]
    assert up_rows[0]["qty"] == Decimal("2")
    assert up_rows[0]["segments"] == {"class_ref": "CLASS-ADJ"}
    assert up_rows[0]["source_doc_type"] == "INVENTORY_ADJUSTMENT"

    # Negative adjustment (-3 @ 5): Dr INVENTORY_ADJUSTMENT 15 / Cr ASSET 15.
    engine_capture.clear()
    down = await port.post_adjustment(
        transaction_date="2026-10-23",
        source_doc_type="INVENTORY_ADJUSTMENT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t07-down-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "-3",
                "unit_cost": "5",
                "movement_type": "ADJUSTMENT",
                "source_line_ref": "1",
            }
        ],
    )
    down_rows = await _rows(db_session, tenant_id, down["transaction_id"])
    _assert_engine_count(engine_capture, down_rows)
    _assert_balanced(down_rows)
    assert _summaries(down_rows) == [
        ("ADJ", "INVENTORY_ADJUSTMENT", Decimal("15"), Decimal("0")),
        ("ADJ", "ASSET", Decimal("0"), Decimal("15")),
    ]
    assert down_rows[0]["qty"] == Decimal("-3")


# ------------------------------------------------------------------- T-12 COGS / T-26 / T-27 ----
async def test_cogs_and_landed_cost_intents(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    await _stock(port, world, item_id, qty="5", unit_cost="5", key=f"cogs-stock-{uuid.uuid4().hex}")

    # T-12 COGS: 2 units out at avg 5 -> Dr COGS 10 / Cr ASSET 10.
    engine_capture.clear()
    fulfillment = await port.post_fulfillment(
        transaction_date="2026-10-23",
        source_doc_type="ORDER_FULFILLMENT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t12-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "-2",
                "movement_type": "FULFILLMENT",
                "source_line_ref": "1",
            }
        ],
    )
    cogs_rows = await _rows(db_session, tenant_id, fulfillment["transaction_id"])
    _assert_engine_count(engine_capture, cogs_rows)
    _assert_balanced(cogs_rows)
    assert _summaries(cogs_rows) == [
        ("COGS", "COGS", Decimal("10"), Decimal("0")),
        ("COGS", "ASSET", Decimal("0"), Decimal("10")),
    ]
    assert cogs_rows[0]["qty"] == Decimal("-2")

    # T-26 actual landed cost: value-only +7 -> Dr ASSET 7 / Cr ACCRUED_LANDED_COST 7.
    engine_capture.clear()
    landed = await port.post_landed_cost(
        transaction_date="2026-10-23",
        source_doc_type="LANDED_COST",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t26-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "0",
                "value_base": "7",
                "movement_type": "LANDED_COST",
                "source_line_ref": "1",
            }
        ],
    )
    landed_rows = await _rows(db_session, tenant_id, landed["transaction_id"])
    _assert_engine_count(engine_capture, landed_rows)
    _assert_balanced(landed_rows)
    assert _summaries(landed_rows) == [
        ("LANDED", "ASSET", Decimal("7"), Decimal("0")),
        ("LANDED", "ACCRUED_LANDED_COST", Decimal("0"), Decimal("7")),
    ]
    assert landed_rows[0]["qty"] == Decimal("0")
    assert landed_rows[0]["uom_id"] is None

    # T-27 estimated landed cost: value-only +3 -> Dr ASSET 3 / Cr ACCRUED_LANDED_COST 3.
    engine_capture.clear()
    estimated = await port.post_estimated_landed_cost(
        transaction_date="2026-10-23",
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t27-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "0",
                "value_base": "3",
                "movement_type": "LANDED_COST",
                "source_line_ref": "1",
            }
        ],
    )
    estimated_rows = await _rows(db_session, tenant_id, estimated["transaction_id"])
    _assert_engine_count(engine_capture, estimated_rows)
    _assert_balanced(estimated_rows)
    assert _summaries(estimated_rows) == [
        ("LANDEDEST", "ASSET", Decimal("3"), Decimal("0")),
        ("LANDEDEST", "ACCRUED_LANDED_COST", Decimal("0"), Decimal("3")),
    ]


# --------------------------------------------------------------------------- T-24 / T-25 ------
async def test_t24_revaluation_and_t25_cogs_adjustment_intents(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    await _stock(port, world, item_id, qty="10", unit_cost="5", key=f"val-stock-{uuid.uuid4().hex}")

    # T-24 revaluation value-only +20: Dr ASSET 20 / Cr INVENTORY_REVALUATION 20, rule STDREVAL.
    engine_capture.clear()
    reval = await port.post_revaluation(
        transaction_date="2026-10-23",
        source_doc_type="COST_REVALUATION",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t24-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "0",
                "value_base": "20",
                "movement_type": "REVALUATION",
                "source_line_ref": "1",
            }
        ],
    )
    reval_rows = await _rows(db_session, tenant_id, reval["transaction_id"])
    _assert_engine_count(engine_capture, reval_rows)
    _assert_balanced(reval_rows)
    assert _summaries(reval_rows) == [
        ("STDREVAL", "ASSET", Decimal("20"), Decimal("0")),
        ("STDREVAL", "INVENTORY_REVALUATION", Decimal("0"), Decimal("20")),
    ]
    assert reval_rows[0]["qty"] == Decimal("0")
    assert reval_rows[0]["source_doc_type"] == "COST_REVALUATION"

    # T-24 reversal value-only -20: Cr ASSET 20 / Dr INVENTORY_REVALUATION 20, still STDREVAL.
    engine_capture.clear()
    reval_back = await port.post_revaluation(
        transaction_date="2026-10-23",
        source_doc_type="COST_REVALUATION_REVERSAL",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t24-rev-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "0",
                "value_base": "-20",
                "movement_type": "REVALUATION",
                "source_line_ref": "1",
            }
        ],
    )
    reval_back_rows = await _rows(db_session, tenant_id, reval_back["transaction_id"])
    _assert_engine_count(engine_capture, reval_back_rows)
    _assert_balanced(reval_back_rows)
    assert _summaries(reval_back_rows) == [
        ("STDREVAL", "ASSET", Decimal("0"), Decimal("20")),
        ("STDREVAL", "INVENTORY_REVALUATION", Decimal("20"), Decimal("0")),
    ]

    # T-25 COGS adjustment value-only +5: Dr ASSET 5 / Cr COGS_ADJUSTMENT 5, rule COGSADJ.
    engine_capture.clear()
    cogs_adj = await port.post_cogs_adjustment(
        transaction_date="2026-10-23",
        source_doc_type="COGS_ADJUSTMENT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t25-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "0",
                "value_base": "5",
                "movement_type": "COGS_ADJUST",
                "source_line_ref": "1",
            }
        ],
    )
    cogs_adj_rows = await _rows(db_session, tenant_id, cogs_adj["transaction_id"])
    _assert_engine_count(engine_capture, cogs_adj_rows)
    _assert_balanced(cogs_adj_rows)
    assert _summaries(cogs_adj_rows) == [
        ("COGSADJ", "ASSET", Decimal("5"), Decimal("0")),
        ("COGSADJ", "COGS_ADJUSTMENT", Decimal("0"), Decimal("5")),
    ]
    assert cogs_adj_rows[0]["source_doc_type"] == "COGS_ADJUSTMENT"


# --------------------------------------------------------------------------- PPV / T-01/T-02 ---
async def test_standard_receipt_ppv_intents_balanced_and_cost_variance_account(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id, method="STANDARD", initial_cost="4", prefix="PPV")
    await _activate_standard(db_session, tenant_id, item_id, unit_cost="4")
    port = PostingPort(db_session, tenant_id)

    engine_capture.clear()
    receipt = await port.post_receipt(
        **_receipt(item_id, world["location_id"], world["status_id"], qty="10", unit_cost="5", key=f"ppv-{uuid.uuid4().hex}")
    )
    txn_id = receipt["transaction_id"]
    rows = await _rows(db_session, tenant_id, txn_id)
    _assert_engine_count(engine_capture, rows)
    _assert_balanced(rows)
    # FS-05 §5.14 / FS-04 §5.18: Dr Inventory @std 40 + Dr PPV 10 / Cr Accrued @actual 50.
    assert _summaries(rows) == [
        ("RCPT", "ASSET", Decimal("40"), Decimal("0")),
        ("RCPT", "ACCRUED_PURCHASES", Decimal("0"), Decimal("50")),
        ("BILLVAR", "VARIANCE", Decimal("10"), Decimal("0")),
    ]
    assert {call["posting_rule_id"] for call in engine_capture} == {"RCPT"}

    # Cost entries / variance facts are unchanged by the GL balancing correction, and
    # cost_variance.account_ref still resolves from the BILLVAR intent.
    cost_entries = (
        await db_session.execute(
            text(
                "SELECT movement_type, value_delta FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn ORDER BY entry_seq"
            ),
            {"t": tenant_id, "txn": uuid.UUID(txn_id)},
        )
    ).mappings().all()
    assert [(row["movement_type"], Decimal(str(row["value_delta"]))) for row in cost_entries] == [
        ("IN", Decimal("40")),
        ("VARIANCE", Decimal("10")),
    ]
    variance = (
        await db_session.execute(
            text(
                "SELECT variance_type, amount_base, status, account_ref FROM costing.cost_variance "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn"
            ),
            {"t": tenant_id, "txn": uuid.UUID(txn_id)},
        )
    ).mappings().one()
    assert variance["variance_type"] == "PURCHASE_PRICE"
    assert Decimal(str(variance["amount_base"])) == Decimal("10")
    assert variance["status"] == "OPEN"
    assert variance["account_ref"] == "VARIANCE"

    # T-02 standard reversal (variance_override = -10): own balanced set + original retained.
    engine_capture.clear()
    reversal = await port.reverse(txn_id, reason="ppv reversal", idempotency_key=f"ppv-rev-{uuid.uuid4().hex}")
    rev_rows = await _rows(db_session, tenant_id, reversal["transaction_id"])
    _assert_engine_count(engine_capture, rev_rows)
    _assert_balanced(rev_rows)
    assert _summaries(rev_rows) == [
        ("RCPT_REV", "ACCRUED_PURCHASES", Decimal("40"), Decimal("0")),
        ("RCPT_REV", "ASSET", Decimal("0"), Decimal("40")),
        ("BILLVAR", "VARIANCE", Decimal("0"), Decimal("10")),
        ("BILLVAR", "ACCRUED_PURCHASES", Decimal("10"), Decimal("0")),
    ]
    assert len(await _rows(db_session, tenant_id, txn_id)) == 3
    closed = (
        await db_session.execute(
            text(
                "SELECT status FROM costing.cost_variance "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn"
            ),
            {"t": tenant_id, "txn": uuid.UUID(txn_id)},
        )
    ).mappings().one()
    assert closed["status"] == "CLOSED"


# --------------------------------------------------------------------------- T-18/T-17/T-19 ----
async def test_wip_rules_and_backflush_component_lines(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    component_id = await _create_item(db_session, tenant_id, initial_cost="2", prefix="WIPC")
    assembly_id = await _create_item(db_session, tenant_id, initial_cost="6", prefix="WIPA")
    port = PostingPort(db_session, tenant_id)
    await _stock(port, world, component_id, qty="10", unit_cost="2", key=f"wip-stock-{uuid.uuid4().hex}")

    # T-17 WIP issue: 2 components out at 2 -> Dr WIP_ASSET 4 / Cr ASSET 4, rule WIPISS.
    engine_capture.clear()
    issued = await port.post_wip_issue(
        transaction_date="2026-10-23",
        source_doc_type="WIP_TRANSACTION",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t17-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(component_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "-2",
                "movement_type": "WIP_ISSUE",
                "source_line_ref": "1",
            }
        ],
    )
    issue_rows = await _rows(db_session, tenant_id, issued["transaction_id"])
    _assert_engine_count(engine_capture, issue_rows)
    _assert_balanced(issue_rows)
    assert _summaries(issue_rows) == [
        ("WIPISS", "WIP_ASSET", Decimal("4"), Decimal("0")),
        ("WIPISS", "ASSET", Decimal("0"), Decimal("4")),
    ]
    assert {call["posting_rule_id"] for call in engine_capture} == {"WIPISS"}

    # T-18 WIP completion with a backflush component line (line-level WIP_ISSUE) + FG output line
    # (WIP_COMPLETION): components stay WIPISS, the assembly output is WIPCMP (never RCPT/COGS).
    engine_capture.clear()
    completed = await port.post_wip_completion(
        transaction_date="2026-10-23",
        source_doc_type="WIP_TRANSACTION",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t18-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(component_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "-1",
                "movement_type": "WIP_ISSUE",
                "source_line_ref": "1",
            },
            {
                "item_id": str(assembly_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "1",
                "unit_cost": "6",
                "movement_type": "WIP_COMPLETION",
                "source_line_ref": "2",
            },
        ],
    )
    txn_id = completed["transaction_id"]
    completion_rows = await _rows(db_session, tenant_id, txn_id)
    _assert_engine_count(engine_capture, completion_rows)
    _assert_balanced(completion_rows)
    assert len(completion_rows) == 4
    assert [call["posting_rule_id"] for call in engine_capture] == ["WIPISS", "WIPCMP"]
    assert _summaries(completion_rows) == [
        ("WIPISS", "WIP_ASSET", Decimal("2"), Decimal("0")),
        ("WIPISS", "ASSET", Decimal("0"), Decimal("2")),
        ("WIPCMP", "ASSET", Decimal("6"), Decimal("0")),
        ("WIPCMP", "WIP_ASSET", Decimal("0"), Decimal("6")),
    ]
    assert [row["intent_payload"]["movement_type"] for row in completion_rows] == [
        "WIP_ISSUE",
        "WIP_ISSUE",
        "WIP_COMPLETION",
        "WIP_COMPLETION",
    ]
    assert [row["intent_payload"]["ledger_line_number"] for row in completion_rows] == [1, 1, 2, 2]
    assert {row["source_doc_type"] for row in completion_rows} == {"WIP_TRANSACTION"}
    # F7 design note retained: T-18 header, WIP_ISSUE on the backflush component ledger line.
    lines = (
        await db_session.execute(
            text(
                "SELECT line_number, movement_type FROM inventory_ledger.inventory_transaction_line "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn ORDER BY line_number"
            ),
            {"t": tenant_id, "txn": uuid.UUID(txn_id)},
        )
    ).mappings().all()
    assert [(row["line_number"], row["movement_type"]) for row in lines] == [
        (1, "WIP_ISSUE"),
        (2, "WIP_COMPLETION"),
    ]
    header_type = (
        await db_session.execute(
            text(
                "SELECT transaction_type FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND id = :txn"
            ),
            {"t": tenant_id, "txn": uuid.UUID(txn_id)},
        )
    ).scalar_one()
    assert header_type == "T-18"

    # T-19 WIP close value-only +5 -> Dr WIP_ASSET 5 / Cr PRODUCTION_VARIANCE 5, rule WIPCLS.
    engine_capture.clear()
    closed = await port.post_wip_close(
        transaction_date="2026-10-23",
        source_doc_type="WIP_TRANSACTION",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t19-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(assembly_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "0",
                "value_base": "5",
                "movement_type": "COST_ONLY",
                "source_line_ref": "1",
            }
        ],
    )
    close_rows = await _rows(db_session, tenant_id, closed["transaction_id"])
    _assert_engine_count(engine_capture, close_rows)
    _assert_balanced(close_rows)
    assert _summaries(close_rows) == [
        ("WIPCLS", "WIP_ASSET", Decimal("5"), Decimal("0")),
        ("WIPCLS", "PRODUCTION_VARIANCE", Decimal("0"), Decimal("5")),
    ]
    assert {row["posting_rule_id"] for row in close_rows} == {"WIPCLS"}

    # Negative T-19 residual reverses direction: Dr PRODUCTION_VARIANCE / Cr WIP_ASSET.
    engine_capture.clear()
    closed_neg = await port.post_wip_close(
        transaction_date="2026-10-23",
        source_doc_type="WIP_TRANSACTION",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t19-neg-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(assembly_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "0",
                "value_base": "-3",
                "movement_type": "COST_ONLY",
                "source_line_ref": "1",
            }
        ],
    )
    close_neg_rows = await _rows(db_session, tenant_id, closed_neg["transaction_id"])
    _assert_engine_count(engine_capture, close_neg_rows)
    _assert_balanced(close_neg_rows)
    assert _summaries(close_neg_rows) == [
        ("WIPCLS", "WIP_ASSET", Decimal("0"), Decimal("3")),
        ("WIPCLS", "PRODUCTION_VARIANCE", Decimal("3"), Decimal("0")),
    ]


# --------------------------------------------------------------------------- replay/retry ------
async def test_replay_and_retry_are_idempotent(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    key = f"replay-{uuid.uuid4().hex}"
    command = _receipt(item_id, world["location_id"], world["status_id"], qty="2", unit_cost="10", key=key)
    command["posting_type"] = "T-01"
    first = await port.post(command)
    first_rows = await _rows(db_session, tenant_id, first["transaction_id"])
    _assert_engine_count(engine_capture, first_rows)
    assert len(first_rows) == 2

    # Replay of the same posting key: same transaction, no new rows, no error.
    replayed = await port.post(command)
    assert replayed["transaction_id"] == first["transaction_id"]
    assert replayed["replayed"] is True
    assert await _rows(db_session, tenant_id, first["transaction_id"]) == first_rows

    # Direct retry of the persistence hook with the same instruction lines: skipped, no error,
    # no duplicate.  Persisted count still equals the engine instruction count.
    retried = await persist_journal_intents(
        db_session,
        tenant_id=tenant_id,
        transaction_id=uuid.UUID(first["transaction_id"]),
        ledger_sequence=first["ledger_sequence"],
        idempotency_key=key,
        posting_type="T-01",
        transaction_date=date(2026, 10, 23),
        currency_code="USD",
        exchange_rate=Decimal("1"),
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=command["source_doc_id"],
        entries=[
            {
                "movement": {
                    "_line_id": uuid.uuid4(),
                    "line_number": 1,
                    "item_id": item_id,
                    "location_id": world["location_id"],
                    "inventory_status_id": world["status_id"],
                    "ownership": "OWNED",
                    "qty_class": "ON_HAND",
                    "uom_id": None,
                    "qty_uom": Decimal("2"),
                    "qty_base": Decimal("2"),
                    "value_base": Decimal("20"),
                    "unit_cost": Decimal("10"),
                    "movement_type": "RECEIPT",
                },
                "intents": [
                    {"posting_rule_id": "RCPT", "account_ref": "ASSET", "debit": Decimal("20"), "credit": Decimal("0")},
                    {"posting_rule_id": "RCPT", "account_ref": "ACCRUED_PURCHASES", "debit": Decimal("0"), "credit": Decimal("20")},
                ],
            }
        ],
    )
    assert retried["inserted"] == 0
    assert retried["skipped"] == 2
    assert len(await _rows(db_session, tenant_id, first["transaction_id"])) == 2


# --------------------------------------------------------------------------- rollback ----------
async def test_rollback_removes_transaction_and_intents_together(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    key = f"rollback-{uuid.uuid4().hex}"

    # (a) Explicit savepoint rollback: header + lines + cost entries + intents all disappear.
    with pytest.raises(RuntimeError, match="force rollback"):
        async with db_session.begin_nested():
            posted = await port.post_receipt(
                **_receipt(item_id, world["location_id"], world["status_id"], qty="2", unit_cost="10", key=key)
            )
            assert len(await _rows(db_session, tenant_id, posted["transaction_id"])) == 2
            raise RuntimeError("force rollback")
    remaining_txn = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND idempotency_key = :k"
            ),
            {"t": tenant_id, "k": key},
        )
    ).scalar_one()
    remaining_intents = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.finance_journal_intent "
                "WHERE tenant_id = :t AND idempotency_key = :k"
            ),
            {"t": tenant_id, "k": key},
        )
    ).scalar_one()
    assert remaining_txn == 0
    assert remaining_intents == 0

    # (b) An intent-set validation failure aborts the whole posting: no POSTED transaction without
    # intents (RULE-PLAT-10).  Simulate an engine emitting an unbalanced set for the T-01 line.
    from app.contracts.costing import CostingPort

    original = CostingPort.value_movement

    def unbalanced(self: Any, movement: Any, ctx: Any, state: Any, layers: Any, settings: Any = None) -> Any:
        result = original(self, movement, ctx, state, layers, settings)
        broken = list(result.gl_intents)
        broken[1] = type(broken[1])(
            posting_rule_id=broken[1].posting_rule_id,
            account_ref=broken[1].account_ref,
            debit=broken[1].debit,
            credit=broken[1].credit + Decimal("5"),
        )
        return type(result)(**{**result.__dict__, "gl_intents": tuple(broken)})

    monkeypatch.setattr(CostingPort, "value_movement", unbalanced)
    bad_key = f"rollback-bad-{uuid.uuid4().hex}"
    with pytest.raises(Exception) as excinfo:
        async with db_session.begin_nested():
            await port.post_receipt(
                **_receipt(item_id, world["location_id"], world["status_id"], qty="2", unit_cost="10", key=bad_key)
            )
    assert getattr(excinfo.value, "code", None) == "UNBALANCED_JOURNAL_INTENT"
    assert getattr(excinfo.value, "http_status", None) == 422
    # The savepoint rolled back the header, lines, cost entries and any intents together.
    assert (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND idempotency_key = :k"
            ),
            {"t": tenant_id, "k": bad_key},
        )
    ).scalar_one() == 0
    assert (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.finance_journal_intent "
                "WHERE tenant_id = :t AND idempotency_key = :k"
            ),
            {"t": tenant_id, "k": bad_key},
        )
    ).scalar_one() == 0
    # After restoring the engine the same key posts cleanly with count == engine instructions.
    monkeypatch.setattr(CostingPort, "value_movement", original)
    engine_capture.clear()
    recovered = await port.post_receipt(
        **_receipt(item_id, world["location_id"], world["status_id"], qty="2", unit_cost="10", key=bad_key)
    )
    recovered_rows = await _rows(db_session, tenant_id, recovered["transaction_id"])
    _assert_engine_count(engine_capture, recovered_rows)
    _assert_balanced(recovered_rows)
    assert len(recovered_rows) == 2


# --------------------------------------------------------------------------- multi-line/T-09 ----
async def test_multi_line_transfer_intent_line_numbers_and_t09_memo_rule(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    await _stock(port, world, item_id, qty="5", unit_cost="4", key=f"t09-stock-{uuid.uuid4().hex}")
    dest_location = await _insert_location(db_session, tenant_id, code=f"DEST-{uuid.uuid4().hex[:6]}")

    engine_capture.clear()
    transfer = await port.post_transfer(
        transaction_date="2026-10-23",
        source_doc_type="INVENTORY_TRANSFER",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"t09-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "-2",
                "movement_type": "TRANSFER",
                "source_line_ref": "1",
            },
            {
                "item_id": str(item_id),
                "location_id": str(dest_location),
                "inventory_status_id": str(world["status_id"]),
                "qty": "2",
                "movement_type": "TRANSFER",
                "source_line_ref": "2",
            },
        ],
    )
    rows = await _rows(db_session, tenant_id, transfer["transaction_id"])
    _assert_engine_count(engine_capture, rows)
    _assert_balanced(rows)
    # T-09 one-step transfer is a same-entity memo (FS-04 §5.18 XFRMEMO), value-neutral: 2 lines
    # x 2 instruction lines, posting-wide intent_line_no 1..4.
    assert len(rows) == 4
    assert [row["intent_line_no"] for row in rows] == [1, 2, 3, 4]
    assert {row["posting_rule_id"] for row in rows} == {"XFRMEMO"}
    assert {row["account_ref"] for row in rows} == {"ASSET"}
    assert [row["intent_payload"]["ledger_line_number"] for row in rows] == [1, 1, 2, 2]
    keys = {
        (row["inventory_transaction_id"], row["posting_rule_id"], row["intent_line_no"]) for row in rows
    }
    assert len(keys) == 4


# --------------------------------------------------------------------------- zero-intent ------
async def test_zero_value_posting_persists_no_intents_and_does_not_error(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    engine_capture.clear()
    posted = await port.post_receipt(
        **_receipt(item_id, world["location_id"], world["status_id"], qty="2", unit_cost="0", key=f"zero-{uuid.uuid4().hex}")
    )
    assert posted["status"] == "POSTED"
    assert sum(len(call["intents"]) for call in engine_capture) == 0
    assert await _rows(db_session, tenant_id, posted["transaction_id"]) == []


# --------------------------------------------------------------------------- additional T-codes --
async def test_additional_posting_codes_map_rule_and_accounts(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    """T-03 VRET / T-08 ADJ / T-13 RET / T-20 CNTVAR / T-28 DROPSHIP end-to-end."""
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    await _stock(port, world, item_id, qty="10", unit_cost="5", key=f"misc-stock-{uuid.uuid4().hex}")

    async def _post(code: str, source_type: str, movement_type: str, movement: dict[str, Any], *, value_only: bool = False):
        fn = {
            "T-03": port.post_vendor_return,
            "T-08": port.post_worksheet,
            "T-13": port.post_return,
            "T-20": port.post_count_variance,
            "T-28": port.post_drop_ship,
        }[code]
        base = {
            "item_id": str(item_id),
            "location_id": str(world["location_id"]),
            "inventory_status_id": str(world["status_id"]),
            "movement_type": movement_type,
            "source_line_ref": "1",
        }
        base.update(movement)
        engine_capture.clear()
        result = await fn(
            transaction_date="2026-10-23",
            source_doc_type=source_type,
            source_doc_id=uuid.uuid4(),
            idempotency_key=f"{code.lower()}-{uuid.uuid4().hex}",
            movements=[base],
        )
        rows = await _rows(db_session, tenant_id, result["transaction_id"])
        _assert_engine_count(engine_capture, rows)
        _assert_balanced(rows)
        return rows

    rows = await _post("T-03", "VENDOR_RETURN", "VENDOR_RETURN", {"qty": "-2"})
    assert _summaries(rows) == [
        ("VRET", "ACCRUED_PURCHASES", Decimal("10"), Decimal("0")),
        ("VRET", "ASSET", Decimal("0"), Decimal("10")),
    ]
    rows = await _post("T-08", "INVENTORY_WORKSHEET", "WORKSHEET", {"qty": "2", "unit_cost": "5"})
    assert _summaries(rows) == [
        ("ADJ", "ASSET", Decimal("10"), Decimal("0")),
        ("ADJ", "INVENTORY_ADJUSTMENT", Decimal("0"), Decimal("10")),
    ]
    rows = await _post("T-13", "ORDER_RETURN", "RETURN", {"qty": "2", "unit_cost": "6"})
    assert _summaries(rows) == [
        ("RET", "ASSET", Decimal("12"), Decimal("0")),
        ("RET", "COGS", Decimal("0"), Decimal("12")),
    ]
    rows = await _post("T-20", "INVENTORY_COUNT", "COUNT_VARIANCE", {"qty": "2", "unit_cost": "5"})
    assert _summaries(rows) == [
        ("CNTVAR", "ASSET", Decimal("10"), Decimal("0")),
        ("CNTVAR", "COUNT_VARIANCE", Decimal("0"), Decimal("10")),
    ]
    rows = await _post("T-28", "SPECIAL_ORDER_LINK", "DROP_SHIP", {"qty": "0", "value_base": "15"})
    assert _summaries(rows) == [
        ("DROPSHIP", "COGS", Decimal("15"), Decimal("0")),
        ("DROPSHIP", "ACCRUED_PURCHASES", Decimal("0"), Decimal("15")),
    ]


async def test_procurement_owned_value_documents_emit_no_ledger_intents(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    """T-04/T-05/T-06 ledger value documents have no costing effect => zero ledger intents.

    Procurement's own VENDOR_BILL / variance finance-intent writer remains the single writer for
    those documents (no double-write with the new ledger F2 hook).
    """
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    await _stock(port, world, item_id, qty="5", unit_cost="5", key=f"proc-stock-{uuid.uuid4().hex}")

    common = {
        "item_id": str(item_id),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": "0",
        "value_base": "10",
        "source_line_ref": "1",
    }
    for posting_type, fn, movement_type, source_type in (
        ("T-04", port.post_vendor_bill, "VENDOR_BILL", "VENDOR_BILL"),
        ("T-05", port.post_vendor_credit, "VENDOR_CREDIT", "VENDOR_CREDIT"),
        ("T-06", port.post_variance, "VARIANCE", "VENDOR_BILL_VARIANCE"),
    ):
        engine_capture.clear()
        result = await fn(
            transaction_date="2026-10-23",
            source_doc_type=source_type,
            source_doc_id=uuid.uuid4(),
            idempotency_key=f"{posting_type.lower()}-{uuid.uuid4().hex}",
            movements=[{**common, "movement_type": movement_type}],
        )
        assert result["transaction_type"] == posting_type
        assert sum(len(call["intents"]) for call in engine_capture) == 0
        assert await _rows(db_session, tenant_id, result["transaction_id"]) == []


async def test_direct_posting_without_source_doc_type_uses_fallback(
    db_session: Any, world: dict[str, Any], engine_capture: list[dict[str, Any]]
) -> None:
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    engine_capture.clear()
    posted = await port.post(
        {
            "posting_type": "T-01",
            "transaction_date": "2026-10-23",
            "idempotency_key": f"nosrc-{uuid.uuid4().hex}",
            "movements": [
                {
                    "item_id": str(item_id),
                    "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]),
                    "qty": "2",
                    "unit_cost": "10",
                    "movement_type": "RECEIPT",
                    "source_line_ref": "1",
                }
            ],
        }
    )
    rows = await _rows(db_session, tenant_id, posted["transaction_id"])
    _assert_engine_count(engine_capture, rows)
    _assert_balanced(rows)
    assert len(rows) == 2
    for row in rows:
        assert row["source_doc_type"] == "INVENTORY_TRANSACTION"
        assert row["source_doc_id"] is None
        assert row["posting_rule_id"] == "RCPT"


# --------------------------------------------------------------------------- T-10/T-11 TO flow --
async def test_t10_t11_real_transfer_order_flow_nets_and_reversals(
    db_session: Any,
    world: dict[str, Any],
    ledger_client: httpx.AsyncClient,
    engine_capture: list[dict[str, Any]],
) -> None:
    """P1-P2-01 (real TO flow, no mocks): T-10/T-11 persist only the ON_HAND leg's GL pair.

    The paired IN_TRANSIT leg is still valued by costing but its offsetting transfer instruction is
    suppressed, so T-10 nets Dr IN_TRANSIT / Cr ASSET (source out) and T-11 nets Dr ASSET / Cr
    IN_TRANSIT (destination in); reversals are the symmetric reverse on the ON_HAND leg.  Engine
    instruction count == persisted row count == 2 per posting, all rows ON_HAND, source doc type
    TRANSFER_ORDER, replay adds no rows.
    """
    tenant_id = world["tenant_id"]
    item_id = await _create_item(db_session, tenant_id)
    port = PostingPort(db_session, tenant_id)
    destination = await _insert_location(db_session, tenant_id, code=f"F2TO-{uuid.uuid4().hex[:6]}")
    await _stock(port, world, item_id, qty="5", unit_cost="4", key=f"f2to-stock-{uuid.uuid4().hex}")
    headers = world["headers"]

    created = await ledger_client.post(
        "/api/v1/transfer-orders",
        json={
            "transaction_date": "2026-10-23",
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(destination),
            "in_transit_ownership": "DAP",
            "lines": [{"item_id": str(item_id), "qty_requested": "2"}],
        },
        headers=headers | {"Idempotency-Key": f"f2to-create-{uuid.uuid4().hex}"},
    )
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    submitted = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/submit",
        headers=headers | {"Idempotency-Key": f"f2to-submit-{uuid.uuid4().hex}"},
    )
    assert submitted.status_code == 200, submitted.text
    approved = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/approve",
        headers=headers | {"Idempotency-Key": f"f2to-approve-{uuid.uuid4().hex}"},
    )
    assert approved.status_code == 200, approved.text

    # ---- T-10 fulfilment: source ON_HAND -2 + transit IN_TRANSIT +2 (DAP holder = source).
    engine_capture.clear()
    fulfilled = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/fulfil",
        json={"lines": [{"line_number": 1}]},
        headers=headers | {"Idempotency-Key": f"f2to-fulfil-{uuid.uuid4().hex}"},
    )
    assert fulfilled.status_code == 200, fulfilled.text
    t10_id = fulfilled.json()["transaction_id"]
    t10_rows = await _rows(db_session, tenant_id, t10_id)
    _assert_engine_count(engine_capture, t10_rows)
    _assert_balanced(t10_rows)
    assert len(t10_rows) == 2
    assert _summaries(t10_rows) == [
        ("XFROUT", "IN_TRANSIT", Decimal("8"), Decimal("0")),
        ("XFROUT", "ASSET", Decimal("0"), Decimal("8")),
    ]
    assert _nets(t10_rows) == {"IN_TRANSIT": Decimal("8"), "ASSET": Decimal("-8")}
    for row in t10_rows:
        assert row["source_doc_type"] == "TRANSFER_ORDER"
        assert row["source_doc_id"] == uuid.UUID(order_id)
        assert row["intent_payload"]["movement_type"] == "TO_FULFILLMENT"
        assert row["intent_payload"]["qty_class"] == "ON_HAND"
        assert row["qty"] == Decimal("-2")

    # ---- T-11 receipt: transit IN_TRANSIT -2 + destination ON_HAND +2.
    engine_capture.clear()
    received = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/receive",
        json={"lines": [{"line_number": 1}]},
        headers=headers | {"Idempotency-Key": f"f2to-receive-{uuid.uuid4().hex}"},
    )
    assert received.status_code == 200, received.text
    t11_id = received.json()["transaction_id"]
    t11_rows = await _rows(db_session, tenant_id, t11_id)
    _assert_engine_count(engine_capture, t11_rows)
    _assert_balanced(t11_rows)
    assert len(t11_rows) == 2
    assert _summaries(t11_rows) == [
        ("XFRIN", "ASSET", Decimal("8"), Decimal("0")),
        ("XFRIN", "IN_TRANSIT", Decimal("0"), Decimal("8")),
    ]
    assert _nets(t11_rows) == {"ASSET": Decimal("8"), "IN_TRANSIT": Decimal("-8")}
    for row in t11_rows:
        assert row["source_doc_type"] == "TRANSFER_ORDER"
        assert row["source_doc_id"] == uuid.UUID(order_id)
        assert row["intent_payload"]["movement_type"] == "TO_RECEIPT"
        assert row["intent_payload"]["qty_class"] == "ON_HAND"
        assert row["qty"] == Decimal("2")

    # All persisted rows across the four T-10/T-11/two-reversal postings are ON_HAND-only.
    all_rows_before_reversals = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.finance_journal_intent "
                "WHERE tenant_id = :t AND source_doc_type = 'TRANSFER_ORDER'"
            ),
            {"t": tenant_id},
        )
    ).scalar_one()
    assert int(all_rows_before_reversals) == 4

    # ---- T-11 reversal: ON_HAND OUT with XFRIN -> Dr IN_TRANSIT 8 / Cr ASSET 8 (symmetric reverse).
    engine_capture.clear()
    t11_reversed = await ledger_client.post(
        f"/api/v1/inventory-transactions/{t11_id}/reverse",
        json={"reason": "receive reversal"},
        headers=headers | {"Idempotency-Key": f"f2to-rev11-{uuid.uuid4().hex}"},
    )
    assert t11_reversed.status_code == 200, t11_reversed.text
    t11_rev_id = t11_reversed.json()["transaction_id"]
    t11_rev_rows = await _rows(db_session, tenant_id, t11_rev_id)
    _assert_engine_count(engine_capture, t11_rev_rows)
    _assert_balanced(t11_rev_rows)
    assert len(t11_rev_rows) == 2
    assert _summaries(t11_rev_rows) == [
        ("XFRIN", "IN_TRANSIT", Decimal("8"), Decimal("0")),
        ("XFRIN", "ASSET", Decimal("0"), Decimal("8")),
    ]
    assert _nets(t11_rev_rows) == {"IN_TRANSIT": Decimal("8"), "ASSET": Decimal("-8")}
    for row in t11_rev_rows:
        assert row["source_doc_type"] == "TRANSFER_ORDER"
        assert row["intent_payload"]["reversal_of_transaction_id"] == t11_id
        assert row["intent_payload"]["qty_class"] == "ON_HAND"
        assert row["qty"] == Decimal("-2")

    # ---- T-10 reversal: ON_HAND IN with XFROUT -> Dr ASSET 8 / Cr IN_TRANSIT 8 (symmetric reverse).
    engine_capture.clear()
    t10_reversed = await ledger_client.post(
        f"/api/v1/inventory-transactions/{t10_id}/reverse",
        json={"reason": "fulfil reversal"},
        headers=headers | {"Idempotency-Key": f"f2to-rev10-{uuid.uuid4().hex}"},
    )
    assert t10_reversed.status_code == 200, t10_reversed.text
    t10_rev_id = t10_reversed.json()["transaction_id"]
    t10_rev_rows = await _rows(db_session, tenant_id, t10_rev_id)
    _assert_engine_count(engine_capture, t10_rev_rows)
    _assert_balanced(t10_rev_rows)
    assert len(t10_rev_rows) == 2
    assert _summaries(t10_rev_rows) == [
        ("XFROUT", "ASSET", Decimal("8"), Decimal("0")),
        ("XFROUT", "IN_TRANSIT", Decimal("0"), Decimal("8")),
    ]
    assert _nets(t10_rev_rows) == {"ASSET": Decimal("8"), "IN_TRANSIT": Decimal("-8")}
    for row in t10_rev_rows:
        assert row["source_doc_type"] == "TRANSFER_ORDER"
        assert row["intent_payload"]["reversal_of_transaction_id"] == t10_id
        assert row["intent_payload"]["qty_class"] == "ON_HAND"
        assert row["qty"] == Decimal("2")

    # Original rows are retained unchanged; total = 4 postings x 2 ON_HAND rows = 8.
    assert await _rows(db_session, tenant_id, t10_id) == t10_rows
    assert await _rows(db_session, tenant_id, t11_id) == t11_rows
    total_rows = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.finance_journal_intent "
                "WHERE tenant_id = :t AND source_doc_type = 'TRANSFER_ORDER'"
            ),
            {"t": tenant_id},
        )
    ).scalar_one()
    assert int(total_rows) == 8
    all_to_rows = (
        await db_session.execute(
            text(
                "SELECT intent_payload FROM platform.finance_journal_intent "
                "WHERE tenant_id = :t AND source_doc_type = 'TRANSFER_ORDER'"
            ),
            {"t": tenant_id},
        )
    ).scalars().all()
    assert all(payload["qty_class"] == "ON_HAND" for payload in all_to_rows)

    # ---- Replay of the original T-10 / T-11 postings with their stored idempotency keys adds no rows.
    for txn_id, posting_type, movement_type, extra_movements in (
        (t10_id, "T-10", "TO_FULFILLMENT", [("ON_HAND", -2, world["location_id"]), ("IN_TRANSIT", 2, world["location_id"])]),
        (t11_id, "T-11", "TO_RECEIPT", [("IN_TRANSIT", -2, world["location_id"]), ("ON_HAND", 2, destination)]),
    ):
        key = (
            await db_session.execute(
                text(
                    "SELECT idempotency_key FROM inventory_ledger.inventory_transaction "
                    "WHERE tenant_id = :t AND id = :id"
                ),
                {"t": tenant_id, "id": uuid.UUID(txn_id)},
            )
        ).scalar_one()
        replay = await port.post(
            {
                "posting_type": posting_type,
                "transaction_date": "2026-10-23",
                "source_doc_type": "TRANSFER_ORDER",
                "source_doc_id": order_id,
                "idempotency_key": key,
                "movements": [
                    {
                        "item_id": str(item_id),
                        "location_id": str(location),
                        "inventory_status_id": str(world["status_id"]),
                        "ownership": "OWNED",
                        "qty_class": qty_class,
                        "qty": str(qty),
                        "movement_type": movement_type,
                        "source_line_ref": "1",
                    }
                    for qty_class, qty, location in extra_movements
                ],
            }
        )
        assert replay["transaction_id"] == txn_id
        assert replay.get("replayed") is True
    total_after_replay = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM platform.finance_journal_intent "
                "WHERE tenant_id = :t AND source_doc_type = 'TRANSFER_ORDER'"
            ),
            {"t": tenant_id},
        )
    ).scalar_one()
    assert int(total_after_replay) == 8
