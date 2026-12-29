"""P4-5a residual decisions on a real Postgres: drift-tolerance, replay, single-step post and
group-average count prohibitions.

Evidence for ``inventory-data-model/phase4/worksheet-count-audit.md`` §11/§13:

* worksheet snapshot drift is rejected at post with ``409 WORKSHEET_SNAPSHOT_DRIFT`` beyond the
  tolerance (FS-04 §5.14 default ``0.000000000001``; tenant setting
  ``inventory.worksheet.snapshot_tolerance`` / ``worksheet.snapshot_tolerance`` may widen it);
* a stale DRAFT refreshes via PATCH lines / ``/refresh``; an already-POSTED worksheet replays the original T-08
  even after stock moves; invalid/negative tolerance falls back to the strict default;
* with ``inventory.worksheet.require_approval=false`` (set by the fixture) direct posting remains
  allowed from DRAFT/PENDING_APPROVAL/APPROVED under the unchanged ``inventory.worksheet.post``
  scope (the default-true approval workflow is covered by
  ``inventory_ledger/test_worksheet_approvals.py``);
* group-average items are rejected for owned (T-20) and consigned (T-23) count variance in both
  the approve auto-post and explicit ``/post`` paths, leaving the count unposted and stock unchanged.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from app.api.deps import Principal, get_current_principal, get_db
from app.api.errors import install_error_handlers
from app.api.routers.counts import router as counts_router
from app.api.routers.inventory_ledger import router as ledger_router
from app.core.models import platform as p
from app.modules.inventory_ledger.facade import PostingPort
from app.tests.integration.inventory_ledger.conftest import seed_world

pytestmark = pytest.mark.integration

DAY = "2026-10-23"

#: Expected averaged worksheet outcome for receipts 10 @ 4 + 10 @ 6 with target 5 (delta -15).
#: NetSuite parity: FIFO and LIFO both average at 5 (20 / 100), lose layer history and create one
#: new layer 5 @ 5 = 25. Keyed by old layer unit cost for the consumption trail.
AVERAGED_MULTI_LAYER_EXPECTED: dict[str, Any] = {
    "out_value": Decimal("-75"),
    "unit_cost": Decimal("5"),
    "item_value": Decimal("25"),
    "item_avg": Decimal("5"),
    "new_layer": (Decimal("5"), Decimal("25"), Decimal("5")),
    "consumed": {
        Decimal("4"): (Decimal("10"), Decimal("40")),
        Decimal("6"): (Decimal("10"), Decimal("60")),
    },
}

ALL_SCOPES = frozenset(
    {
        "inventory.transaction.read",
        "inventory.transaction.post",
        "inventory.transaction.reverse",
        "inventory.worksheet.create",
        "inventory.worksheet.post",
        "inventory.balance.read",
        "inventory.count.read",
        "inventory.count.create",
        "inventory.count.capture",
        "inventory.count.approve",
        "inventory.count.post",
        "inventory.count.recount",
        "inventory.count.plan.manage",
    }
)


def _idem() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


async def _enable_counts(session: Any, tenant_id: uuid.UUID) -> None:
    await session.execute(
        p.feature_flag.insert().values(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            flag_key="inventory.counts.enabled",
            is_enabled=True,
            source="TEST",
            version=1,
        )
    )
    await session.flush()


@pytest.fixture()
async def residual_world(db_session: Any) -> dict[str, Any]:
    world = await seed_world(db_session, code_prefix="P4R")
    await _enable_counts(db_session, world["tenant_id"])
    # P4-5a drills direct worksheet posting/refresh semantics; opt out of the FS-04 approval gate.
    await _set_tenant_setting(
        db_session, world, "inventory", "worksheet.require_approval", "false", value_type="boolean"
    )
    return world


@pytest.fixture()
def residual_app(db_session: Any, residual_world: dict[str, Any]) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(ledger_router)
    app.include_router(counts_router)

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    principal = Principal(
        identity_id=str(residual_world["identity_id"]),
        app_user_id=str(residual_world["app_user_id"]),
        tenant_id=str(residual_world["tenant_id"]),
        token_version=0,
        scopes=ALL_SCOPES,
    )
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    return app


@pytest.fixture()
async def residual_client(residual_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=residual_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def _receipt(
    port: PostingPort,
    world: dict[str, Any],
    *,
    qty: str = "10",
    unit_cost: str = "4",
    item_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    return await port.post_receipt(
        transaction_date=DAY,
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"p4r-rcpt-{uuid.uuid4().hex}",
        movements=[
            {
                "item_id": str(item_id or world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": qty,
                "unit_cost": unit_cost,
                "movement_type": "RECEIPT",
                "value_base": str(Decimal(qty) * Decimal(unit_cost)),
            }
        ],
    )


async def _owned_on_hand(
    session: Any,
    world: dict[str, Any],
    *,
    item_id: uuid.UUID | None = None,
    ownership: str = "OWNED",
    location_id: uuid.UUID | None = None,
) -> Decimal:
    value = await session.execute(
        text(
            "SELECT coalesce(sum(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
            "WHERE tenant_id = :t AND item_id = :i AND location_id = :l AND ownership = :o "
            "AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
        ),
        {
            "t": world["tenant_id"],
            "i": item_id or world["item_id"],
            "l": location_id or world["location_id"],
            "o": ownership,
        },
    )
    return Decimal(str(value.scalar_one()))


async def _txn_rows(session: Any, world: dict[str, Any], source_doc_id: str) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT t.id, t.id AS transaction_id, t.transaction_type, t.source_doc_type, "
            "       t.source_doc_id, t.total_value_base, l.id AS line_id, l.movement_type, "
            "       l.ownership, l.qty_base, l.value_base "
            "  FROM inventory_ledger.inventory_transaction t "
            "  JOIN inventory_ledger.inventory_transaction_line l "
            "    ON l.tenant_id = t.tenant_id AND l.inventory_transaction_id = t.id "
            " WHERE t.tenant_id = :t AND t.source_doc_id = :d "
            " ORDER BY t.ledger_sequence, l.line_number"
        ),
        {"t": world["tenant_id"], "d": source_doc_id},
    )
    return [dict(row) for row in rows.mappings().all()]


def _line(world: dict[str, Any], *, new_qty: str = "15", item_id: uuid.UUID | None = None) -> dict[str, Any]:
    return {
        "item_id": str(item_id or world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "new_qty": new_qty,
        "unit_cost": "4",
    }


async def _create_worksheet(
    client: httpx.AsyncClient,
    world: dict[str, Any],
    *,
    new_qty: str = "15",
    item_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/inventory-worksheets",
        json={
            "transaction_date": DAY,
            "memo": "P4-5a residual",
            "lines": [_line(world, new_qty=new_qty, item_id=item_id)],
        },
        headers=_idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _patch_worksheet(
    client: httpx.AsyncClient, world: dict[str, Any], worksheet_id: str, body: dict[str, Any], *, version: int
) -> httpx.Response:
    headers = dict(world["headers"])
    headers["If-Match"] = str(version)
    return await client.patch(f"/api/v1/inventory-worksheets/{worksheet_id}", json=body, headers=headers)


async def _post_worksheet(
    client: httpx.AsyncClient, worksheet_id: str, *, key: str | None = None
) -> httpx.Response:
    headers = {"Idempotency-Key": key} if key is not None else _idem()
    return await client.post(f"/api/v1/inventory-worksheets/{worksheet_id}/post", headers=headers)


async def _set_tenant_setting(
    session: Any,
    world: dict[str, Any],
    namespace: str,
    key: str,
    json_value: str,
    *,
    value_type: str = "number",
) -> None:
    await session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            f"VALUES (:id, :t, :ns, :key, '{json_value}'::jsonb, :value_type, false) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {
            "id": uuid.uuid4(),
            "t": world["tenant_id"],
            "ns": namespace,
            "key": key,
            "value_type": value_type,
        },
    )


async def _add_group_average_item(session: Any, world: dict[str, Any]) -> uuid.UUID:
    from app.modules.costing.service import CostingService
    from app.modules.item_master.service import ItemMasterService

    item = await ItemMasterService(session, world["tenant_id"]).create_item(
        {
            "item_number": f"P4R-GA-{uuid.uuid4().hex[:6]}",
            "display_name": "Group-average count residual item",
            "item_type_code": "INVENTORY",
            "inventory": {"costing_method": "GROUP_AVERAGE"},
        }
    )
    group = await CostingService(session, world["tenant_id"]).create_group(
        {
            "code": f"P4R-GRP-{uuid.uuid4().hex[:6].upper()}",
            "name": "P4-5a residual group",
            "currency_code": "USD",
            "include_in_transit_value": False,
            "members": [{"location_id": str(world["location_id"])}],
        }
    )
    assert group["id"]
    await session.flush()
    return uuid.UUID(str(item["id"]))


async def _add_item_with_method(session: Any, world: dict[str, Any], method: str) -> uuid.UUID:
    from app.modules.item_master.service import ItemMasterService

    item = await ItemMasterService(session, world["tenant_id"]).create_item(
        {
            "item_number": f"P4R-{method}-{uuid.uuid4().hex[:6]}",
            "display_name": f"{method} residual item",
            "item_type_code": "INVENTORY",
            "inventory": {"costing_method": method},
        }
    )
    await session.flush()
    return uuid.UUID(str(item["id"]))


async def _cost_state(session: Any, world: dict[str, Any], item_id: uuid.UUID) -> dict[str, Any]:
    cost = (
        (
            await session.execute(
                text(
                    "SELECT id, qty_on_hand, value_base, avg_cost FROM costing.item_cost "
                    " WHERE tenant_id = :t AND item_id = :i AND location_id = :l"
                ),
                {"t": world["tenant_id"], "i": item_id, "l": world["location_id"]},
            )
        )
        .mappings()
        .one()
    )
    layers = (
        (
            await session.execute(
                text(
                    "SELECT id, layer_seq, qty_original, qty_remaining, unit_cost, value_remaining, status "
                    "  FROM costing.cost_layer WHERE tenant_id = :t AND item_cost_id = :c "
                    " ORDER BY layer_seq"
                ),
                {"t": world["tenant_id"], "c": cost["id"]},
            )
        )
        .mappings()
        .all()
    )
    return {"cost": dict(cost), "layers": [dict(row) for row in layers]}


async def _cost_row(
    session: Any,
    world: dict[str, Any],
    *,
    item_id: uuid.UUID,
    location_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    row = (
        (
            await session.execute(
                text(
                    "SELECT id, qty_on_hand, value_base, avg_cost FROM costing.item_cost "
                    " WHERE tenant_id = :t AND item_id = :i AND location_id = :l"
                ),
                {"t": world["tenant_id"], "i": item_id, "l": location_id or world["location_id"]},
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


async def _layer_rows(session: Any, world: dict[str, Any], item_cost_id: Any) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT id, layer_seq, qty_original, qty_remaining, unit_cost, value_remaining, status, "
            "       estimated "
            "  FROM costing.cost_layer WHERE tenant_id = :t AND item_cost_id = :c ORDER BY layer_seq"
        ),
        {"t": world["tenant_id"], "c": item_cost_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _entry_rows(
    session: Any,
    world: dict[str, Any],
    *,
    transaction_id: Any | None = None,
    item_cost_id: Any | None = None,
) -> list[dict[str, Any]]:
    clauses = ["tenant_id = :t"]
    params: dict[str, Any] = {"t": world["tenant_id"]}
    if transaction_id is not None:
        clauses.append("inventory_transaction_id = :txn")
        params["txn"] = transaction_id
    if item_cost_id is not None:
        clauses.append("item_cost_id = :cost")
        params["cost"] = item_cost_id
    rows = await session.execute(
        text(
            "SELECT id, inventory_transaction_id, inventory_transaction_line_id, movement_type, "
            "       qty_delta, unit_cost, value_delta, layer_id, estimated, rounding_residual "
            "  FROM costing.cost_ledger_entry WHERE "
            + " AND ".join(clauses)
            + " ORDER BY entry_seq"
        ),
        params,
    )
    return [dict(row) for row in rows.mappings().all()]


async def _consumption_rows(
    session: Any,
    world: dict[str, Any],
    *,
    item_cost_id: Any | None = None,
    consuming_line_id: Any | None = None,
) -> list[dict[str, Any]]:
    clauses = ["c.tenant_id = :t"]
    params: dict[str, Any] = {"t": world["tenant_id"]}
    if item_cost_id is not None:
        clauses.append("l.item_cost_id = :cost")
        params["cost"] = item_cost_id
    if consuming_line_id is not None:
        clauses.append("c.consuming_transaction_line_id = :line")
        params["line"] = consuming_line_id
    rows = await session.execute(
        text(
            "SELECT c.cost_layer_id, c.consuming_transaction_line_id, c.qty, c.value, "
            "       c.consumption_seq, c.cost_ledger_entry_id, l.layer_seq, "
            "       l.unit_cost AS layer_unit_cost "
            "  FROM costing.cost_layer_consumption c "
            "  JOIN costing.cost_layer l ON l.tenant_id = c.tenant_id AND l.id = c.cost_layer_id "
            " WHERE "
            + " AND ".join(clauses)
            + " ORDER BY l.layer_seq, c.consumption_seq"
        ),
        params,
    )
    return [dict(row) for row in rows.mappings().all()]


async def _create_started_count(
    client: httpx.AsyncClient, world: dict[str, Any], item_id: uuid.UUID
) -> tuple[str, list[dict[str, Any]]]:
    created = await client.post(
        "/api/v1/inventory-counts",
        json={
            "count_type": "MANUAL",
            "count_date": DAY,
            "approval_required": False,
            "scope": {"items": [str(item_id)], "locations": [str(world["location_id"])]},
        },
        headers=_idem(),
    )
    assert created.status_code == 201, created.text
    count_id = created.json()["count_id"]
    started = await client.post(f"/api/v1/inventory-counts/{count_id}/start", headers=_idem())
    assert started.status_code == 200, started.text
    lines = await client.get(f"/api/v1/inventory-counts/{count_id}/lines", params={"limit": 500})
    assert lines.status_code == 200, lines.text
    return count_id, lines.json()["items"]


async def _count_lines(client: httpx.AsyncClient, count_id: str, counted: dict[str, str]) -> None:
    captured = await client.post(
        f"/api/v1/inventory-counts/{count_id}/lines",
        json={
            "client_batch_id": uuid.uuid4().hex,
            "lines": [{"line_id": line_id, "counted_qty": qty} for line_id, qty in counted.items()],
        },
        headers=_idem(),
    )
    assert captured.status_code == 200, captured.text


# --------------------------------------------------------------------------- drift / replay -----
async def test_worksheet_snapshot_drift_tolerance_setting_allows_within_tolerance_and_replays(
    residual_client: httpx.AsyncClient, residual_world: dict[str, Any], db_session: Any
) -> None:
    """Widened tenant tolerance accepts drift <= tolerance, records the posted basis, and replays."""
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="15")
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("10")
    await _set_tenant_setting(
        db_session,
        residual_world,
        "inventory",
        "inventory.worksheet.snapshot_tolerance",
        "5",
    )
    await _receipt(port, residual_world, qty="3", unit_cost="4")  # live 13; drift 3 <= 5

    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, residual_world) == Decimal("15")
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1 and Decimal(str(rows[0]["qty_base"])) == Decimal("2")
    # Accepted drift aligns the stored snapshot/variance with the basis actually posted.
    stored = (
        (
            await db_session.execute(
                text(
                    "SELECT system_qty, variance_qty FROM inventory_ledger.inventory_worksheet_line "
                    "WHERE tenant_id = :t AND inventory_worksheet_id = :w"
                ),
                {"t": residual_world["tenant_id"], "w": worksheet["id"]},
            )
        )
        .mappings()
        .one()
    )
    assert Decimal(str(stored["system_qty"])) == Decimal("13")
    assert Decimal(str(stored["variance_qty"])) == Decimal("2")

    # Replay is evaluated before the drift check: later stock movement does not break idempotent replay.
    await _receipt(port, residual_world, qty="7", unit_cost="4")  # live 22 (drift from stored 13 = 9 > 5)
    replayed = await _post_worksheet(residual_client, worksheet["id"])
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["replayed"] is True
    assert replayed.json()["transaction_id"] == posted.json()["transaction_id"]
    # Replay did not post anything: on-hand remains the post-receipt 22 and only one T-08 exists.
    assert await _owned_on_hand(db_session, residual_world) == Decimal("22")
    assert len(await _txn_rows(db_session, residual_world, worksheet["id"])) == 1


async def test_worksheet_snapshot_drift_invalid_tolerance_falls_back_to_strict_default(
    residual_client: httpx.AsyncClient, residual_world: dict[str, Any], db_session: Any
) -> None:
    """A negative tolerance setting must not disable the FS-04 default drift guard."""
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="15")
    await _set_tenant_setting(db_session, residual_world, "inventory", "worksheet.snapshot_tolerance", "-5")
    await _receipt(port, residual_world, qty="3", unit_cost="4")  # live 13

    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 409, posted.text
    body = posted.json()
    assert body["code"] == "WORKSHEET_SNAPSHOT_DRIFT"
    assert body["details"][0]["tolerance"] == "0.000000000001"
    assert Decimal(str(body["details"][0]["lines"][0]["drift"])) == Decimal("3")
    assert await _owned_on_hand(db_session, residual_world) == Decimal("13")
    assert await _txn_rows(db_session, residual_world, worksheet["id"]) == []


async def test_worksheet_drift_rejection_does_not_consume_idempotency_key(
    residual_client: httpx.AsyncClient, residual_world: dict[str, Any], db_session: Any
) -> None:
    """A rejected drift post writes no ledger tx, so the same key works after PATCH refresh."""
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="15")
    await _receipt(port, residual_world, qty="3", unit_cost="4")  # live 13
    key = uuid.uuid4().hex

    rejected = await _post_worksheet(residual_client, worksheet["id"], key=key)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "WORKSHEET_SNAPSHOT_DRIFT"

    fetched = (await residual_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}")).json()
    refreshed = await _patch_worksheet(
        residual_client,
        residual_world,
        worksheet["id"],
        {"lines": [_line(residual_world, new_qty="15")]},
        version=fetched["version"],
    )
    assert refreshed.status_code == 200, refreshed.text
    posted = await _post_worksheet(residual_client, worksheet["id"], key=key)
    assert posted.status_code == 200, posted.text
    assert posted.json().get("replayed") is not True
    assert await _owned_on_hand(db_session, residual_world) == Decimal("15")
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1 and Decimal(str(rows[0]["qty_base"])) == Decimal("2")


# --------------------------------------------------------------------------- single-step post ---
async def test_worksheet_direct_post_from_pending_approval_when_approval_disabled(
    residual_client: httpx.AsyncClient, residual_world: dict[str, Any], db_session: Any
) -> None:
    """With require_approval=false, submit is informational and post remains allowed from PENDING_APPROVAL."""
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4")
    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="15")
    submitted = await residual_client.post(
        f"/api/v1/inventory-worksheets/{worksheet['id']}/submit", headers=_idem()
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "PENDING_APPROVAL"
    assert submitted.json().get("approval_request_id") is None

    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, residual_world) == Decimal("15")
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1 and rows[0]["transaction_type"] == "T-08"


# --------------------------------------------------------------------------- group-average counts -
async def test_group_average_owned_count_approval_is_rejected_without_posting(
    residual_client: httpx.AsyncClient, residual_world: dict[str, Any], db_session: Any
) -> None:
    """Real-PG guard: group-average item variance cannot post T-20 on approve (auto-post)."""
    ga_item = await _add_group_average_item(db_session, residual_world)
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="5", item_id=ga_item)

    count_id, lines = await _create_started_count(residual_client, residual_world, ga_item)
    assert len(lines) == 1 and lines[0]["ownership"] == "OWNED"
    await _count_lines(residual_client, count_id, {lines[0]["id"]: "7"})
    submitted = await residual_client.post(f"/api/v1/inventory-counts/{count_id}/submit", headers=_idem())
    assert submitted.status_code == 200, submitted.text

    approved = await residual_client.post(f"/api/v1/inventory-counts/{count_id}/approve", headers=_idem())
    assert approved.status_code == 409, approved.text
    body = approved.json()
    assert body["code"] == "PROHIBITED_COUNT_TYPE"
    assert body["details"][0]["reason"] == "GROUP_AVERAGE_WORKSHEET_PROHIBITED"
    # Approval is blocked before any state write: count stays PENDING_REVIEW and no T-20 exists.
    fetched = (await residual_client.get(f"/api/v1/inventory-counts/{count_id}")).json()
    assert fetched["status"] == "PENDING_REVIEW"
    assert fetched["posted_transaction_id"] is None
    assert await _txn_rows(db_session, residual_world, count_id) == []
    assert await _owned_on_hand(db_session, residual_world, item_id=ga_item) == Decimal("10")

    # Explicit /post on an APPROVED count is also blocked (post_on_approve=false path).
    await _set_tenant_setting(db_session, residual_world, "inventory", "counts.post_on_approve", "false")
    approved_ok = await residual_client.post(f"/api/v1/inventory-counts/{count_id}/approve", headers=_idem())
    assert approved_ok.status_code == 200, approved_ok.text
    assert approved_ok.json()["status"] == "APPROVED"
    assert approved_ok.json()["auto_posted"] is False
    posted = await residual_client.post(f"/api/v1/inventory-counts/{count_id}/post", headers=_idem())
    assert posted.status_code == 409, posted.text
    assert posted.json()["code"] == "PROHIBITED_COUNT_TYPE"
    assert posted.json()["details"][0]["reason"] == "GROUP_AVERAGE_WORKSHEET_PROHIBITED"
    fetched = (await residual_client.get(f"/api/v1/inventory-counts/{count_id}")).json()
    assert fetched["status"] == "APPROVED"
    assert await _txn_rows(db_session, residual_world, count_id) == []
    assert await _owned_on_hand(db_session, residual_world, item_id=ga_item) == Decimal("10")


async def test_group_average_consigned_count_is_rejected_without_posting_t23(
    residual_client: httpx.AsyncClient, residual_world: dict[str, Any], db_session: Any
) -> None:
    """Real-PG guard: group-average consigned variance cannot post T-23 on approve."""
    ga_item = await _add_group_average_item(db_session, residual_world)
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_balance "
            "  (id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, "
            "   lot_id, serial_id, qty_on_hand, qty_committed, qty_on_order, qty_backordered, "
            "   value_base, last_ledger_sequence, created_at, updated_at, version) "
            "VALUES (gen_random_uuid(), :t, :i, :l, :s, 'CONSIGNED', 'ON_HAND', "
            "        NULL, NULL, 2, 0, 0, 0, 8, 1, now(), now(), 1)"
        ),
        {
            "t": residual_world["tenant_id"],
            "i": ga_item,
            "l": residual_world["location_id"],
            "s": residual_world["status_id"],
        },
    )
    await db_session.flush()

    count_id, lines = await _create_started_count(residual_client, residual_world, ga_item)
    assert len(lines) == 1 and lines[0]["ownership"] == "CONSIGNED"
    await _count_lines(residual_client, count_id, {lines[0]["id"]: "1"})
    submitted = await residual_client.post(f"/api/v1/inventory-counts/{count_id}/submit", headers=_idem())
    assert submitted.status_code == 200, submitted.text

    approved = await residual_client.post(f"/api/v1/inventory-counts/{count_id}/approve", headers=_idem())
    assert approved.status_code == 409, approved.text
    body = approved.json()
    assert body["code"] == "PROHIBITED_COUNT_TYPE"
    assert body["details"][0]["reason"] == "GROUP_AVERAGE_WORKSHEET_PROHIBITED"
    fetched = (await residual_client.get(f"/api/v1/inventory-counts/{count_id}")).json()
    assert fetched["status"] == "PENDING_REVIEW"
    assert fetched["posted_transaction_id"] is None
    assert await _txn_rows(db_session, residual_world, count_id) == []
    assert await _owned_on_hand(db_session, residual_world, item_id=ga_item, ownership="CONSIGNED") == Decimal("2")


# --------------------------------------------------------------------------- LIFO/FIFO layers ----
@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_fifo_lifo_worksheet_averages_cost_and_replaces_layers(
    residual_client: httpx.AsyncClient,
    residual_world: dict[str, Any],
    db_session: Any,
    method: str,
) -> None:
    """NetSuite parity: T-08 WORKSHEET averages FIFO/LIFO cost and loses layer history.

    Single open layer 10 @ 4; an absolute worksheet target of 5 posts -5/-20 averaged at 4. The old
    10@4 layer is consumed in full (EXHAUSTED 0/0; history lost) and one new 5@4 = 20 layer is
    created. Item-level numbers match the old layer-retention behaviour; the layer split does not.
    """
    item_id = await _add_item_with_method(db_session, residual_world, method)
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4", item_id=item_id)
    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("10")

    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="5", item_id=item_id)
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("10")
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("-5")

    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("5")
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1
    assert rows[0]["transaction_type"] == "T-08"
    assert rows[0]["movement_type"] == "WORKSHEET"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("-5")
    assert Decimal(str(rows[0]["value_base"])) == Decimal("-20")
    txn_id, line_id = rows[0]["transaction_id"], rows[0]["line_id"]

    state = await _cost_state(db_session, residual_world, item_id)
    assert Decimal(str(state["cost"]["qty_on_hand"])) == Decimal("5")
    assert Decimal(str(state["cost"]["value_base"])) == Decimal("20")
    assert Decimal(str(state["cost"]["avg_cost"])) == Decimal("4")
    assert len(state["layers"]) == 2
    old_layer, new_layer = state["layers"]
    assert old_layer["status"] == "EXHAUSTED"
    assert Decimal(str(old_layer["qty_original"])) == Decimal("10")
    assert Decimal(str(old_layer["qty_remaining"])) == Decimal("0")
    assert Decimal(str(old_layer["value_remaining"])) == Decimal("0")
    assert Decimal(str(old_layer["unit_cost"])) == Decimal("4")
    assert new_layer["status"] == "OPEN"
    assert int(new_layer["layer_seq"]) == 2
    assert Decimal(str(new_layer["qty_original"])) == Decimal("5")
    assert Decimal(str(new_layer["qty_remaining"])) == Decimal("5")
    assert Decimal(str(new_layer["value_remaining"])) == Decimal("20")
    assert Decimal(str(new_layer["unit_cost"])) == Decimal("4")
    open_layers = [layer for layer in state["layers"] if layer["status"] == "OPEN"]
    assert len(open_layers) == 1
    assert Decimal(str(open_layers[0]["qty_remaining"])) == Decimal("5")
    assert Decimal(str(open_layers[0]["unit_cost"])) == Decimal("4")

    entries = await _entry_rows(db_session, residual_world, transaction_id=txn_id)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert Decimal(str(entry["qty_delta"])) == Decimal("-5")
    assert Decimal(str(entry["value_delta"])) == Decimal("-20")
    assert Decimal(str(entry["unit_cost"])) == Decimal("4")
    assert entry["layer_id"] is None  # averaging rollover: layer detail is in the consumption trail
    assert entry["estimated"] is False
    assert str(entry["inventory_transaction_line_id"]) == str(line_id)
    consumptions = await _consumption_rows(db_session, residual_world, consuming_line_id=line_id)
    assert len(consumptions) == 1
    assert str(consumptions[0]["cost_layer_id"]) == str(old_layer["id"])
    assert Decimal(str(consumptions[0]["qty"])) == Decimal("10")
    assert Decimal(str(consumptions[0]["value"])) == Decimal("40")
    assert int(consumptions[0]["consumption_seq"]) == 1
    assert str(consumptions[0]["cost_ledger_entry_id"]) == str(entry["id"])


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_fifo_lifo_multi_layer_worksheet_averaged_outbound_posts_one_aggregate_entry(
    residual_client: httpx.AsyncClient,
    residual_world: dict[str, Any],
    db_session: Any,
    method: str,
) -> None:
    """NetSuite parity + INV-17: multi-layer FIFO/LIFO worksheet averages and posts ONE OUT entry.

    Receipts 10 @ 4 + 10 @ 6 (20 / 100, average 5); worksheet target 5 (delta -15). Both FIFO and
    LIFO ignore layer order, average at 5, consume BOTH old layers in full (history lost) and create
    one new 5 @ 5 = 25 layer. One aggregate OUT entry (-15 / -75, unit 5) is linked to both
    consumption rows 10/40 + 10/60 (INV-11/INV-17).
    """
    expected = AVERAGED_MULTI_LAYER_EXPECTED
    item_id = await _add_item_with_method(db_session, residual_world, method)
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4", item_id=item_id)
    await _receipt(port, residual_world, qty="10", unit_cost="6", item_id=item_id)
    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("20")

    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="5", item_id=item_id)
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("20")
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("-15")

    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1
    assert rows[0]["transaction_type"] == "T-08"
    assert rows[0]["movement_type"] == "WORKSHEET"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("-15")
    assert Decimal(str(rows[0]["value_base"])) == expected["out_value"]
    assert Decimal(str(rows[0]["total_value_base"])) == expected["out_value"]
    txn_id, line_id = rows[0]["transaction_id"], rows[0]["line_id"]
    assert str(posted.json()["transaction_id"]) == str(txn_id)

    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("5")
    cost = await _cost_row(db_session, residual_world, item_id=item_id)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("5")
    assert Decimal(str(cost["value_base"])) == expected["item_value"]
    assert Decimal(str(cost["avg_cost"])) == expected["item_avg"]

    layers = await _layer_rows(db_session, residual_world, cost["id"])
    assert len(layers) == 3
    for layer in layers[:2]:
        assert Decimal(str(layer["qty_original"])) == Decimal("10")
        assert Decimal(str(layer["qty_remaining"])) == Decimal("0")
        assert Decimal(str(layer["value_remaining"])) == Decimal("0")
        assert layer["status"] == "EXHAUSTED"
    assert [Decimal(str(layer["unit_cost"])) for layer in layers[:2]] == [Decimal("4"), Decimal("6")]
    new_layer = layers[2]
    new_qty, new_value, new_unit = expected["new_layer"]
    assert int(new_layer["layer_seq"]) == 3
    assert Decimal(str(new_layer["qty_original"])) == new_qty
    assert Decimal(str(new_layer["qty_remaining"])) == new_qty
    assert Decimal(str(new_layer["value_remaining"])) == new_value
    assert Decimal(str(new_layer["unit_cost"])) == new_unit
    assert new_layer["status"] == "OPEN"
    assert sum((Decimal(str(layer["qty_remaining"])) for layer in layers), Decimal("0")) == Decimal("5")
    assert sum((Decimal(str(layer["value_remaining"])) for layer in layers), Decimal("0")) == Decimal("25")

    entries = await _entry_rows(db_session, residual_world, transaction_id=txn_id)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert Decimal(str(entry["qty_delta"])) == Decimal("-15")
    assert Decimal(str(entry["value_delta"])) == expected["out_value"]
    assert Decimal(str(entry["unit_cost"])) == expected["unit_cost"]
    assert entry["layer_id"] is None
    assert entry["estimated"] is False
    assert entry["rounding_residual"] is False
    assert str(entry["inventory_transaction_line_id"]) == str(line_id)
    all_out_for_line = [
        row
        for row in await _entry_rows(db_session, residual_world, item_cost_id=cost["id"])
        if row["movement_type"] == "OUT" and str(row["inventory_transaction_line_id"]) == str(line_id)
    ]
    assert len(all_out_for_line) == 1  # no second OUT entry for the same ledger line/run

    consumptions = await _consumption_rows(db_session, residual_world, consuming_line_id=line_id)
    assert len(consumptions) == 2
    for row in consumptions:
        assert str(row["consuming_transaction_line_id"]) == str(line_id)
        assert str(row["cost_ledger_entry_id"]) == str(entry["id"])
        assert int(row["consumption_seq"]) == 1
        expected_qty, expected_value = expected["consumed"][Decimal(str(row["layer_unit_cost"]))]
        assert Decimal(str(row["qty"])) == expected_qty
        assert Decimal(str(row["value"])) == expected_value
        assert any(str(layer["id"]) == str(row["cost_layer_id"]) for layer in layers[:2])
    # The trail records the FULL remaining qty/value of both old layers (history lost): 20 / 100.
    assert sum((Decimal(str(row["qty"])) for row in consumptions), Decimal("0")) == Decimal("20")
    assert sum((Decimal(str(row["value"])) for row in consumptions), Decimal("0")) == Decimal("100")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_fifo_lifo_multi_layer_full_exhaustion_then_receipt_and_outbound(
    residual_client: httpx.AsyncClient,
    residual_world: dict[str, Any],
    db_session: Any,
    method: str,
) -> None:
    """Target 0 exhausts all layers with no new layer; a later receipt/target averages at 7."""
    item_id = await _add_item_with_method(db_session, residual_world, method)
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4", item_id=item_id)
    await _receipt(port, residual_world, qty="10", unit_cost="6", item_id=item_id)

    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="0", item_id=item_id)
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("-20")
    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1 and rows[0]["transaction_type"] == "T-08"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("-20")
    assert Decimal(str(rows[0]["value_base"])) == Decimal("-100")
    txn_id, line_id = rows[0]["transaction_id"], rows[0]["line_id"]

    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("0")
    cost = await _cost_row(db_session, residual_world, item_id=item_id)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("0")
    assert Decimal(str(cost["value_base"])) == Decimal("0")
    layers = await _layer_rows(db_session, residual_world, cost["id"])
    assert len(layers) == 2
    assert [
        (Decimal(str(layer["qty_remaining"])), Decimal(str(layer["value_remaining"])), layer["status"])
        for layer in layers
    ] == [
        (Decimal("0"), Decimal("0"), "EXHAUSTED"),
        (Decimal("0"), Decimal("0"), "EXHAUSTED"),
    ]

    entries = await _entry_rows(db_session, residual_world, transaction_id=txn_id)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert Decimal(str(entry["qty_delta"])) == Decimal("-20")
    assert Decimal(str(entry["value_delta"])) == Decimal("-100")
    assert Decimal(str(entry["unit_cost"])) == Decimal("5")
    assert entry["layer_id"] is None
    assert entry["estimated"] is False

    consumptions = await _consumption_rows(db_session, residual_world, consuming_line_id=line_id)
    assert len(consumptions) == 2
    assert all(str(row["cost_ledger_entry_id"]) == str(entry["id"]) for row in consumptions)
    assert all(int(row["consumption_seq"]) == 1 for row in consumptions)
    assert sum((Decimal(str(row["qty"])) for row in consumptions), Decimal("0")) == Decimal("20")
    assert sum((Decimal(str(row["value"])) for row in consumptions), Decimal("0")) == Decimal("100")

    # A subsequent receipt creates a fresh layer (seq 3). A worksheet target 2 on 5 @ 7 averages at 7:
    # the receipt layer is fully consumed (5 / 35) and one new 2 @ 7 = 14 layer (seq 4) is created.
    await _receipt(port, residual_world, qty="5", unit_cost="7", item_id=item_id)
    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("5")
    cost_after_receipt = await _cost_row(db_session, residual_world, item_id=item_id)
    assert Decimal(str(cost_after_receipt["value_base"])) == Decimal("35")
    assert Decimal(str(cost_after_receipt["avg_cost"])) == Decimal("7")
    layers_after_receipt = await _layer_rows(db_session, residual_world, cost["id"])
    assert len(layers_after_receipt) == 3
    assert layers_after_receipt[2]["layer_seq"] == 3
    assert Decimal(str(layers_after_receipt[2]["qty_original"])) == Decimal("5")
    assert Decimal(str(layers_after_receipt[2]["qty_remaining"])) == Decimal("5")
    assert Decimal(str(layers_after_receipt[2]["value_remaining"])) == Decimal("35")
    assert Decimal(str(layers_after_receipt[2]["unit_cost"])) == Decimal("7")
    assert layers_after_receipt[2]["status"] == "OPEN"

    second = await _create_worksheet(residual_client, residual_world, new_qty="2", item_id=item_id)
    second_posted = await _post_worksheet(residual_client, second["id"])
    assert second_posted.status_code == 200, second_posted.text
    second_rows = await _txn_rows(db_session, residual_world, second["id"])
    assert len(second_rows) == 1
    assert Decimal(str(second_rows[0]["qty_base"])) == Decimal("-3")
    assert Decimal(str(second_rows[0]["value_base"])) == Decimal("-21")
    assert Decimal(str(second_rows[0]["total_value_base"])) == Decimal("-21")
    cost_after_outbound = await _cost_row(db_session, residual_world, item_id=item_id)
    assert Decimal(str(cost_after_outbound["qty_on_hand"])) == Decimal("2")
    assert Decimal(str(cost_after_outbound["value_base"])) == Decimal("14")
    assert Decimal(str(cost_after_outbound["avg_cost"])) == Decimal("7")
    layers_after_outbound = await _layer_rows(db_session, residual_world, cost["id"])
    assert len(layers_after_outbound) == 4
    assert all(layer["status"] == "EXHAUSTED" for layer in layers_after_outbound[:3])
    assert all(
        Decimal(str(layer["qty_remaining"])) == Decimal("0")
        and Decimal(str(layer["value_remaining"])) == Decimal("0")
        for layer in layers_after_outbound[:3]
    )
    receipt_layer, replaced_layer = layers_after_outbound[2], layers_after_outbound[3]
    assert int(receipt_layer["layer_seq"]) == 3
    assert Decimal(str(receipt_layer["qty_original"])) == Decimal("5")
    assert int(replaced_layer["layer_seq"]) == 4
    assert Decimal(str(replaced_layer["qty_original"])) == Decimal("2")
    assert Decimal(str(replaced_layer["qty_remaining"])) == Decimal("2")
    assert Decimal(str(replaced_layer["value_remaining"])) == Decimal("14")
    assert Decimal(str(replaced_layer["unit_cost"])) == Decimal("7")
    assert replaced_layer["status"] == "OPEN"
    second_entries = await _entry_rows(db_session, residual_world, transaction_id=second_rows[0]["transaction_id"])
    assert len(second_entries) == 1
    second_entry = second_entries[0]
    assert second_entry["movement_type"] == "OUT"
    assert Decimal(str(second_entry["qty_delta"])) == Decimal("-3")
    assert Decimal(str(second_entry["value_delta"])) == Decimal("-21")
    assert Decimal(str(second_entry["unit_cost"])) == Decimal("7")
    assert second_entry["layer_id"] is None
    assert second_entry["estimated"] is False
    second_consumptions = await _consumption_rows(
        db_session, residual_world, consuming_line_id=second_rows[0]["line_id"]
    )
    assert len(second_consumptions) == 1
    assert Decimal(str(second_consumptions[0]["qty"])) == Decimal("5")
    assert Decimal(str(second_consumptions[0]["value"])) == Decimal("35")
    assert str(second_consumptions[0]["cost_layer_id"]) == str(receipt_layer["id"])
    assert int(second_consumptions[0]["consumption_seq"]) == 1
    assert str(second_consumptions[0]["cost_ledger_entry_id"]) == str(second_entry["id"])
    assert sum((Decimal(str(layer["qty_remaining"])) for layer in layers_after_outbound), Decimal("0")) == Decimal("2")
    assert sum((Decimal(str(layer["value_remaining"])) for layer in layers_after_outbound), Decimal("0")) == Decimal("14")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_fifo_lifo_partial_consumption_leaves_remaining_not_consumed_amount(
    residual_client: httpx.AsyncClient,
    residual_world: dict[str, Any],
    db_session: Any,
    method: str,
) -> None:
    """Receipt 10 @ 4; worksheet target 7 (delta -3) averages at 4 and creates a new 7 @ 28 layer."""
    item_id = await _add_item_with_method(db_session, residual_world, method)
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4", item_id=item_id)

    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="7", item_id=item_id)
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("-3")
    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("-3")
    assert Decimal(str(rows[0]["value_base"])) == Decimal("-12")
    txn_id, line_id = rows[0]["transaction_id"], rows[0]["line_id"]

    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("7")
    cost = await _cost_row(db_session, residual_world, item_id=item_id)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("7")
    assert Decimal(str(cost["value_base"])) == Decimal("28")
    assert Decimal(str(cost["avg_cost"])) == Decimal("4")
    layers = await _layer_rows(db_session, residual_world, cost["id"])
    assert len(layers) == 2
    old_layer, layer = layers
    assert int(old_layer["layer_seq"]) == 1
    assert Decimal(str(old_layer["qty_original"])) == Decimal("10")
    assert Decimal(str(old_layer["qty_remaining"])) == Decimal("0")
    assert Decimal(str(old_layer["value_remaining"])) == Decimal("0")
    assert Decimal(str(old_layer["unit_cost"])) == Decimal("4")
    assert old_layer["status"] == "EXHAUSTED"
    assert int(layer["layer_seq"]) == 2
    assert Decimal(str(layer["qty_original"])) == Decimal("7")
    assert Decimal(str(layer["qty_remaining"])) == Decimal("7")
    assert Decimal(str(layer["value_remaining"])) == Decimal("28")
    assert Decimal(str(layer["unit_cost"])) == Decimal("4")
    assert layer["status"] == "OPEN"

    entries = await _entry_rows(db_session, residual_world, transaction_id=txn_id)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "OUT"
    assert Decimal(str(entry["qty_delta"])) == Decimal("-3")
    assert Decimal(str(entry["value_delta"])) == Decimal("-12")
    assert Decimal(str(entry["unit_cost"])) == Decimal("4")
    assert entry["layer_id"] is None
    assert entry["estimated"] is False
    consumptions = await _consumption_rows(db_session, residual_world, consuming_line_id=line_id)
    assert len(consumptions) == 1
    assert str(consumptions[0]["cost_layer_id"]) == str(old_layer["id"])
    assert Decimal(str(consumptions[0]["qty"])) == Decimal("10")
    assert Decimal(str(consumptions[0]["value"])) == Decimal("40")
    assert int(consumptions[0]["consumption_seq"]) == 1
    assert str(consumptions[0]["cost_ledger_entry_id"]) == str(entry["id"])


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_fifo_lifo_worksheet_target_above_current_averages_and_posts_positive_rollover(
    residual_client: httpx.AsyncClient,
    residual_world: dict[str, Any],
    db_session: Any,
    method: str,
) -> None:
    """Target 25 on 10 @ 4 + 10 @ 6 (20 / 100, avg 5): ONE aggregate IN rollover entry +5/+25.

    Both old layers are consumed in full and one new 25 @ 5 = 125 layer is created; the two
    consumption rows link to the single positive IN entry (INV-17/INV-10).
    """
    item_id = await _add_item_with_method(db_session, residual_world, method)
    port = PostingPort(db_session, residual_world["tenant_id"])
    await _receipt(port, residual_world, qty="10", unit_cost="4", item_id=item_id)
    await _receipt(port, residual_world, qty="10", unit_cost="6", item_id=item_id)

    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="25", item_id=item_id)
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("20")
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("5")
    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1 and rows[0]["transaction_type"] == "T-08"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("5")
    assert Decimal(str(rows[0]["value_base"])) == Decimal("25")
    assert Decimal(str(rows[0]["total_value_base"])) == Decimal("25")
    txn_id, line_id = rows[0]["transaction_id"], rows[0]["line_id"]

    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("25")
    cost = await _cost_row(db_session, residual_world, item_id=item_id)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("25")
    assert Decimal(str(cost["value_base"])) == Decimal("125")
    assert Decimal(str(cost["avg_cost"])) == Decimal("5")
    layers = await _layer_rows(db_session, residual_world, cost["id"])
    assert len(layers) == 3
    assert all(layer["status"] == "EXHAUSTED" for layer in layers[:2])
    assert all(
        Decimal(str(layer["qty_remaining"])) == Decimal("0")
        and Decimal(str(layer["value_remaining"])) == Decimal("0")
        for layer in layers[:2]
    )
    new_layer = layers[2]
    assert int(new_layer["layer_seq"]) == 3
    assert Decimal(str(new_layer["qty_original"])) == Decimal("25")
    assert Decimal(str(new_layer["qty_remaining"])) == Decimal("25")
    assert Decimal(str(new_layer["value_remaining"])) == Decimal("125")
    assert Decimal(str(new_layer["unit_cost"])) == Decimal("5")
    assert new_layer["status"] == "OPEN"
    assert sum((Decimal(str(layer["qty_remaining"])) for layer in layers), Decimal("0")) == Decimal("25")
    assert sum((Decimal(str(layer["value_remaining"])) for layer in layers), Decimal("0")) == Decimal("125")

    entries = await _entry_rows(db_session, residual_world, transaction_id=txn_id)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "IN"
    assert Decimal(str(entry["qty_delta"])) == Decimal("5")
    assert Decimal(str(entry["value_delta"])) == Decimal("25")
    assert Decimal(str(entry["unit_cost"])) == Decimal("5")
    assert entry["layer_id"] is None
    assert entry["estimated"] is False
    assert entry["rounding_residual"] is False
    assert str(entry["inventory_transaction_line_id"]) == str(line_id)

    consumptions = await _consumption_rows(db_session, residual_world, consuming_line_id=line_id)
    assert len(consumptions) == 2
    for row in consumptions:
        assert str(row["cost_ledger_entry_id"]) == str(entry["id"])  # positive IN rollover link
        assert int(row["consumption_seq"]) == 1
    assert sorted(
        (Decimal(str(row["layer_unit_cost"])), Decimal(str(row["qty"])), Decimal(str(row["value"])))
        for row in consumptions
    ) == [(Decimal("4"), Decimal("10"), Decimal("40")), (Decimal("6"), Decimal("10"), Decimal("60"))]
    assert sum((Decimal(str(row["qty"])) for row in consumptions), Decimal("0")) == Decimal("20")
    assert sum((Decimal(str(row["value"])) for row in consumptions), Decimal("0")) == Decimal("100")


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_fifo_lifo_worksheet_positive_target_with_no_layers_uses_zero_cost_fallback(
    residual_client: httpx.AsyncClient,
    residual_world: dict[str, Any],
    db_session: Any,
    method: str,
) -> None:
    """Empty item: target 5 has no on-hand/avg/last-purchase cost basis -> avg 0, estimated IN.

    Documented fallback: the averaged worksheet creates a zero-value 5 @ 0 layer and one aggregate
    IN entry (+5 / 0) flagged ``estimated=true``; INV-10 still holds (item 5 / 0, layer 5 / 0).
    """
    item_id = await _add_item_with_method(db_session, residual_world, method)
    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("0")
    worksheet = await _create_worksheet(residual_client, residual_world, new_qty="5", item_id=item_id)
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("0")
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("5")
    posted = await _post_worksheet(residual_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    rows = await _txn_rows(db_session, residual_world, worksheet["id"])
    assert len(rows) == 1 and rows[0]["transaction_type"] == "T-08"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("5")
    assert Decimal(str(rows[0]["value_base"])) == Decimal("0")
    txn_id, line_id = rows[0]["transaction_id"], rows[0]["line_id"]

    assert await _owned_on_hand(db_session, residual_world, item_id=item_id) == Decimal("5")
    cost = await _cost_row(db_session, residual_world, item_id=item_id)
    assert Decimal(str(cost["qty_on_hand"])) == Decimal("5")
    assert Decimal(str(cost["value_base"])) == Decimal("0")
    assert Decimal(str(cost["avg_cost"])) == Decimal("0")
    layers = await _layer_rows(db_session, residual_world, cost["id"])
    assert len(layers) == 1
    assert Decimal(str(layers[0]["qty_original"])) == Decimal("5")
    assert Decimal(str(layers[0]["qty_remaining"])) == Decimal("5")
    assert Decimal(str(layers[0]["value_remaining"])) == Decimal("0")
    assert Decimal(str(layers[0]["unit_cost"])) == Decimal("0")
    assert layers[0]["status"] == "OPEN"
    assert layers[0]["estimated"] is True

    entries = await _entry_rows(db_session, residual_world, transaction_id=txn_id)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["movement_type"] == "IN"
    assert Decimal(str(entry["qty_delta"])) == Decimal("5")
    assert Decimal(str(entry["value_delta"])) == Decimal("0")
    assert Decimal(str(entry["unit_cost"])) == Decimal("0")
    assert entry["layer_id"] is None
    assert entry["estimated"] is True
    assert str(entry["inventory_transaction_line_id"]) == str(line_id)
    assert await _consumption_rows(db_session, residual_world, consuming_line_id=line_id) == []
