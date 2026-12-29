"""D-07 / M-20: group-average costing over location costing groups (disposable Postgres).

Covers:
* group resolution via **location membership** (items are never assigned to groups);
* group average = total inventory value across group locations / total qty across group;
* the canonical group cost object is the ``(item, group)`` ``item_cost`` row and the group cost is
  shared by every location in the group (an outbound at one location uses the group average);
* a GROUP_AVERAGE item at a location with no group falls back to Average;
* there is **no** ``group_average_balance`` mirror store: Phase 4 P4-1 (D-07, migration 0041) dropped
  the table, its writer and drift helper; ``GET /group-average-balances`` derives from the canonical
  ``item_cost`` group rows (``avg_cost = value / qty``) and ``/costs/reconcile`` no longer reports a
  group-average drift metric;
* in-transit value is excluded from the group average by default and included only when configured;
* group-average items cannot use Inventory Adjustment Worksheets.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from app.modules.costing.service import CostingService
from app.modules.inventory_ledger.errors import LedgerError
from app.modules.inventory_ledger.facade import PostingPort
from app.tests.integration.inventory_ledger.conftest import seed_world

pytestmark = pytest.mark.integration

DAY = date(2026, 10, 23)


async def _add_location(session: Any, tenant_id: uuid.UUID, code: str) -> uuid.UUID:
    location_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO traceability.location "
            "(id, tenant_id, code, name, location_type, timezone, is_unallocated, is_inactive, created_at, updated_at, version) "
            "VALUES (:id, :t, :code, :code, 'WAREHOUSE', 'UTC', false, false, now(), now(), 1)"
        ),
        {"id": location_id, "t": tenant_id, "code": code},
    )
    return location_id


async def _world(session: Any, prefix: str, *, include_in_transit: bool = False) -> dict[str, Any]:
    """Tenant + GROUP_AVERAGE item + group{loc1, loc2} + loc3 outside any group.

    The item is created with GROUP_AVERAGE from the start: the D-22 immutability trigger forbids
    changing costing_method after save (tested separately in item_master).
    """
    from app.modules.item_master.service import ItemMasterService

    world = await seed_world(session, code_prefix=prefix)
    item = await ItemMasterService(session, world["tenant_id"]).create_item(
        {
            "item_number": f"{prefix}-GA-{uuid.uuid4().hex[:6]}",
            "display_name": "Group average item",
            "item_type_code": "INVENTORY",
            "inventory": {"costing_method": "GROUP_AVERAGE"},
        }
    )
    world["item_id"] = uuid.UUID(str(item["id"]))
    loc2 = await _add_location(session, world["tenant_id"], f"{prefix}-WH2")
    loc3 = await _add_location(session, world["tenant_id"], f"{prefix}-WH3")
    service = CostingService(session, world["tenant_id"])
    group = await service.create_group(
        {
            "code": f"{prefix}-GRP",
            "name": f"{prefix} group",
            "currency_code": "USD",
            "include_in_transit_value": include_in_transit,
            "members": [{"location_id": str(world["location_id"])}, {"location_id": str(loc2)}],
        }
    )
    await session.flush()
    return {**world, "loc1": world["location_id"], "loc2": loc2, "loc3": loc3, "group_id": uuid.UUID(str(group["id"]))}


def _movement(world: dict[str, Any], location_id: uuid.UUID, qty: str, *, unit_cost: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "item_id": str(world["item_id"]),
        "location_id": str(location_id),
        "inventory_status_id": str(world["status_id"]),
        "qty": qty,
        "movement_type": "RECEIPT" if Decimal(qty) > 0 else "FULFILLMENT",
    }
    if unit_cost is not None:
        payload["unit_cost"] = unit_cost
    return payload


async def _receipt(port: PostingPort, world: dict[str, Any], location_id: uuid.UUID, qty: str, cost: str) -> dict[str, Any]:
    return await port.post_receipt(
        transaction_date=DAY,
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"grp-rcpt-{uuid.uuid4().hex}",
        movements=[_movement(world, location_id, qty, unit_cost=cost)],
    )


async def _group_cost(session: Any, world: dict[str, Any]) -> dict[str, Any] | None:
    row = (
        await session.execute(
            text(
                "SELECT * FROM costing.item_cost WHERE tenant_id = :t AND item_id = :i "
                "AND location_costing_group_id = :g AND location_id IS NULL"
            ),
            {"t": world["tenant_id"], "i": world["item_id"], "g": world["group_id"]},
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def _item_costs(session: Any, world: dict[str, Any]) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text("SELECT * FROM costing.item_cost WHERE tenant_id = :t AND item_id = :i ORDER BY location_id NULLS FIRST"),
            {"t": world["tenant_id"], "i": world["item_id"]},
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def test_group_average_arithmetic_sync_and_out_of_group_fallback(db_session: Any) -> None:
    world = await _world(db_session, "GRPAVG")
    port = PostingPort(db_session, world["tenant_id"])

    # loc1: 10 @ 5 = 50; loc2: 20 @ 8 = 160 -> group 30 qty / 210 value / 7.000000000000 avg.
    await _receipt(port, world, world["loc1"], "10", "5")
    await _receipt(port, world, world["loc2"], "20", "8")

    cost = await _group_cost(db_session, world)
    assert cost is not None
    assert cost["costing_method"] == "GROUP_AVERAGE"
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("30")
    assert Decimal(str(cost["value_base"])) == Decimal("210")
    assert Decimal(str(cost["avg_cost"])) == Decimal("7")

    # One canonical group cost object — no separate per-location item_cost rows for loc1/loc2.
    assert [str(row["location_id"]) if row["location_id"] else None for row in await _item_costs(db_session, world)] == [None]

    # C-10 (D-07): the group cost object agrees with the cost ledger facts and with ledger ON_HAND qty
    # across the group's locations (one source of truth, no drift).
    ledger = (
        await db_session.execute(
            text(
                "SELECT coalesce(sum(value_delta), 0), coalesce(sum(qty_delta), 0) FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND item_cost_id = :c"
            ),
            {"t": world["tenant_id"], "c": cost["id"]},
        )
    ).one()
    assert Decimal(str(ledger[0])) == Decimal("210")
    assert Decimal(str(ledger[1])) == Decimal("30")
    balance_qty = (
        await db_session.execute(
            text(
                "SELECT coalesce(sum(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :t AND item_id = :i AND location_id IN (:l1, :l2) AND qty_class = 'ON_HAND'"
            ),
            {"t": world["tenant_id"], "i": world["item_id"], "l1": world["loc1"], "l2": world["loc2"]},
        )
    ).scalar_one()
    assert Decimal(str(balance_qty)) == Decimal("30")

    # P4-1 (D-07): the repo-only group_average_balance mirror table is gone (0041). The canonical
    # (item, group) item_cost row is the only group-average cost store; there is nothing to sync.
    assert (
        await db_session.execute(text("SELECT to_regclass('costing.group_average_balance')"))
    ).scalar_one() is None

    # Group avg is shared: issuing at loc2 (local receipts were @8) costs at the group average 7.
    issue = await port.post_fulfillment(
        transaction_date=DAY,
        source_doc_type="ORDER_FULFILLMENT",
        source_doc_id=uuid.uuid4(),
        idempotency_key="grp-issue-1",
        movements=[_movement(world, world["loc2"], "-5")],
    )
    issue_value = (
        await db_session.execute(
            text("SELECT value_base FROM inventory_ledger.inventory_transaction_line WHERE tenant_id = :t AND inventory_transaction_id = :id"),
            {"t": world["tenant_id"], "id": uuid.UUID(issue["transaction_id"])},
        )
    ).scalar_one()
    assert Decimal(str(issue_value)) == Decimal("-35")
    cost = await _group_cost(db_session, world)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("25")
    assert Decimal(str(cost["value_base"])) == Decimal("175")
    assert Decimal(str(cost["avg_cost"])) == Decimal("7")

    # Out-of-group location falls back to Average at location grain; the group is untouched.
    await _receipt(port, world, world["loc3"], "4", "3")
    rows = await _item_costs(db_session, world)
    assert len(rows) == 2
    fallback = next(row for row in rows if row["location_id"] is not None)
    assert str(fallback["location_id"]) == str(world["loc3"])
    assert fallback["location_costing_group_id"] is None
    assert fallback["costing_method"] == "AVERAGE"
    assert Decimal(str(fallback["qty_on_hand"])) == Decimal("4")
    assert Decimal(str(fallback["value_base"])) == Decimal("12")
    assert Decimal(str(fallback["avg_cost"])) == Decimal("3")
    cost = await _group_cost(db_session, world)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("25")
    assert Decimal(str(cost["value_base"])) == Decimal("175")

    # Derived read (GET /group-average-balances): derives from the canonical item_cost group row;
    # qty/value/avg and watermark follow the canonical cost state (no mirror to drift).
    service = CostingService(db_session, world["tenant_id"])
    derived = await service.group_average_balances(item_id=str(world["item_id"]), group_id=str(world["group_id"]))
    assert derived["count"] == 1
    item = derived["items"][0]
    assert item["item_id"] == str(world["item_id"])
    assert item["location_costing_group_id"] == str(world["group_id"])
    assert Decimal(str(item["qty_on_hand"])) == Decimal("25")
    assert Decimal(str(item["value_base"])) == Decimal("175")
    assert Decimal(str(item["avg_cost"])) == Decimal("7")
    assert item["last_cost_ledger_seq"] == cost["last_cost_ledger_seq"]
    assert item["status"] == "CURRENT"
    # Filters: a non-matching group yields an empty derived page; the out-of-group AVERAGE fallback
    # row is not a group-average object and does not appear.
    assert (await service.group_average_balances(group_id=str(uuid.uuid4())))["count"] == 0
    assert len((await service.group_average_balances(item_id=str(world["item_id"])))["items"]) == 1

    # Next posting updates the canonical group row; the derived read follows it with no refresh step.
    await _receipt(port, world, world["loc1"], "1", "7")
    cost = await _group_cost(db_session, world)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("26")
    assert Decimal(str(cost["value_base"])) == Decimal("182")
    assert Decimal(str(cost["avg_cost"])) == Decimal("7")
    derived = await service.group_average_balances(item_id=str(world["item_id"]), group_id=str(world["group_id"]))
    assert Decimal(str(derived["items"][0]["qty_on_hand"])) == Decimal("26")
    assert Decimal(str(derived["items"][0]["value_base"])) == Decimal("182")
    assert Decimal(str(derived["items"][0]["avg_cost"])) == Decimal("7")
    assert derived["items"][0]["last_cost_ledger_seq"] == cost["last_cost_ledger_seq"]

    # C-10: item_cost projections agree with cost_ledger_entry facts. Reconciliation reports no
    # group-average mirror drift metric any more; the mirror writer/drift helpers are removed.
    summary = await service.reconciliation()
    assert summary["drift_count"] == 0, summary
    assert "group_average_drift_count" not in summary
    assert not hasattr(service.repo, "sync_group_average_balance")
    assert not hasattr(service.repo, "group_average_projection_drift")


async def test_in_transit_value_excluded_from_group_average_by_default(db_session: Any) -> None:
    world = await _world(db_session, "GRPINT")
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, world["loc1"], "10", "5")
    await _receipt(port, world, world["loc2"], "20", "8")

    # T-10: move all 10 units from loc1 to in-transit at loc2 (value leaves loc1 at group avg 7).
    await port.post(
        {
            "posting_type": "T-10",
            "transaction_date": DAY,
            "source_doc_type": "TRANSFER_ORDER",
            "source_doc_id": str(uuid.uuid4()),
            "idempotency_key": "grp-t10-1",
            "movements": [
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc1"]),
                    "inventory_status_id": str(world["status_id"]), "qty": "-10", "movement_type": "TO_FULFILLMENT",
                },
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc2"]),
                    "inventory_status_id": str(world["status_id"]), "qty_class": "IN_TRANSIT",
                    "qty": "10", "movement_type": "TO_FULFILLMENT",
                },
            ],
        }
    )
    # Default (exclude): group qty/value excludes the 10 in-transit units; they are staged in a
    # location-scoped cost object inside the group.
    cost = await _group_cost(db_session, world)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("20")
    assert Decimal(str(cost["value_base"])) == Decimal("140")
    assert Decimal(str(cost["avg_cost"])) == Decimal("7")
    staging = (
        await db_session.execute(
            text(
                "SELECT * FROM costing.item_cost WHERE tenant_id = :t AND item_id = :i "
                "AND location_id = :loc AND location_costing_group_id = :g"
            ),
            {"t": world["tenant_id"], "i": world["item_id"], "loc": world["loc2"], "g": world["group_id"]},
        )
    ).mappings().one()
    assert Decimal(str(staging["qty_on_hand"])) == Decimal("10")
    assert Decimal(str(staging["value_base"])) == Decimal("70")
    derived = await CostingService(db_session, world["tenant_id"]).group_average_balances(item_id=str(world["item_id"]))
    assert [Decimal(str(item["qty_on_hand"])) for item in derived["items"]] == [Decimal("20")]

    # T-11: receipt into loc2 on-hand: in-transit OUT then ON_HAND IN at the carried transfer cost.
    await port.post(
        {
            "posting_type": "T-11",
            "transaction_date": DAY,
            "source_doc_type": "TRANSFER_ORDER",
            "source_doc_id": str(uuid.uuid4()),
            "idempotency_key": "grp-t11-1",
            "movements": [
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc2"]),
                    "inventory_status_id": str(world["status_id"]), "qty_class": "IN_TRANSIT",
                    "qty": "-10", "movement_type": "TO_RECEIPT",
                },
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc2"]),
                    "inventory_status_id": str(world["status_id"]), "qty": "10", "movement_type": "TO_RECEIPT",
                },
            ],
        }
    )
    cost = await _group_cost(db_session, world)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("30")
    assert Decimal(str(cost["value_base"])) == Decimal("210")
    assert Decimal(str(cost["avg_cost"])) == Decimal("7")
    staging = (
        await db_session.execute(
            text(
                "SELECT * FROM costing.item_cost WHERE tenant_id = :t AND item_id = :i "
                "AND location_id = :loc AND location_costing_group_id = :g"
            ),
            {"t": world["tenant_id"], "i": world["item_id"], "loc": world["loc2"], "g": world["group_id"]},
        )
    ).mappings().one()
    assert Decimal(str(staging["qty_on_hand"])) == Decimal("0")
    assert Decimal(str(staging["value_base"])) == Decimal("0")


async def test_in_transit_value_included_only_when_configured(db_session: Any) -> None:
    world = await _world(db_session, "GRPINC", include_in_transit=True)
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, world["loc1"], "10", "5")
    await _receipt(port, world, world["loc2"], "20", "8")
    await port.post(
        {
            "posting_type": "T-10",
            "transaction_date": DAY,
            "source_doc_type": "TRANSFER_ORDER",
            "source_doc_id": str(uuid.uuid4()),
            "idempotency_key": "grp-inc-t10",
            "movements": [
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc1"]),
                    "inventory_status_id": str(world["status_id"]), "qty": "-10", "movement_type": "TO_FULFILLMENT",
                },
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc2"]),
                    "inventory_status_id": str(world["status_id"]), "qty_class": "IN_TRANSIT",
                    "qty": "10", "movement_type": "TO_FULFILLMENT",
                },
            ],
        }
    )
    # include_in_transit_value=True: the in-transit 10 stays in the group total (30 qty / 210 value).
    cost = await _group_cost(db_session, world)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("30")
    assert Decimal(str(cost["value_base"])) == Decimal("210")
    assert Decimal(str(cost["avg_cost"])) == Decimal("7")
    rows = await _item_costs(db_session, world)
    assert len(rows) == 1  # no staging row when in-transit is included


async def test_group_average_item_cannot_post_inventory_worksheet(db_session: Any) -> None:
    world = await _world(db_session, "GRPWS")
    port = PostingPort(db_session, world["tenant_id"])
    await _receipt(port, world, world["loc1"], "10", "5")
    with pytest.raises(LedgerError) as excinfo:
        await port.post_worksheet(
            transaction_date=DAY,
            source_doc_type="INVENTORY_WORKSHEET",
            source_doc_id=str(uuid.uuid4()),
            idempotency_key="grp-worksheet-1",
            movements=[
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc1"]),
                    "inventory_status_id": str(world["status_id"]), "qty": "1",
                    "movement_type": "WORKSHEET",
                }
            ],
        )
    assert excinfo.value.code == "COSTING_ERROR"
    assert "worksheet" in str(excinfo.value).lower() or "GROUP_AVERAGE" in str(excinfo.value)
    # The rejected posting left no partial worksheet transaction.
    count = (
        await db_session.execute(
            text("SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND transaction_type = 'T-08'"),
            {"t": world["tenant_id"]},
        )
    ).scalar_one()
    assert int(count) == 0


async def test_tenant_preference_enables_in_transit_in_group_average(db_session: Any) -> None:
    """D-07: tenant setting ``costing.group_average.include_in_transit`` also enables inclusion."""
    world = await _world(db_session, "GRPSET", include_in_transit=False)
    port = PostingPort(db_session, world["tenant_id"])
    # Default excludes: prove the preference is off before enabling it.
    service = CostingService(db_session, world["tenant_id"])
    assert (await service.settings()).group_average_include_in_transit is False
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (:id, :t, 'costing', 'group_average.include_in_transit', 'true'::jsonb, 'BOOLEAN', false)"
        ),
        {"id": uuid.uuid4(), "t": world["tenant_id"]},
    )
    # A fresh service reads the tenant preference (adapter caches settings per posting adapter).
    assert (await CostingService(db_session, world["tenant_id"]).settings()).group_average_include_in_transit is True

    await _receipt(port, world, world["loc1"], "10", "5")
    await _receipt(port, world, world["loc2"], "20", "8")
    await port.post(
        {
            "posting_type": "T-10",
            "transaction_date": DAY,
            "source_doc_type": "TRANSFER_ORDER",
            "source_doc_id": str(uuid.uuid4()),
            "idempotency_key": "grp-set-t10",
            "movements": [
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc1"]),
                    "inventory_status_id": str(world["status_id"]), "qty": "-10", "movement_type": "TO_FULFILLMENT",
                },
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["loc2"]),
                    "inventory_status_id": str(world["status_id"]), "qty_class": "IN_TRANSIT",
                    "qty": "10", "movement_type": "TO_FULFILLMENT",
                },
            ],
        }
    )
    cost = await _group_cost(db_session, world)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("30")
    assert Decimal(str(cost["value_base"])) == Decimal("210")
    assert Decimal(str(cost["avg_cost"])) == Decimal("7")
