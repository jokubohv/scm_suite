"""Phase 4 / P4-5 audit and P4-5a hardening: InventoryWorksheet (T-08, absolute) vs Inventory Count.

These tests run on a disposable Postgres at head ``0042_source_document_registry`` and are evidence
for ``inventory-data-model/phase4/worksheet-count-audit.md``. The P4-5 audit observed the pre-hardening
behaviour; P4-5a then hardened the worksheet guards (service/API + ledger T-08, no migration):

* worksheet targets are absolute ``new_qty`` values and post ``T-08`` owned ``WORKSHEET`` deltas;
* worksheets reject a stale snapshot at post with ``409 WORKSHEET_SNAPSHOT_DRIFT`` (FS-04 §5.14);
  the stored snapshot is not silently re-based (refresh the DRAFT lines or void and recreate);
* counts snapshot on Start, post one signed ``T-20`` ``COUNT_VARIANCE`` transaction for owned
  variance (D-05), and a zero-variance count finishes ``POSTED`` with a NULL transaction;
* a worksheet with no variance is rejected (``422 VALIDATION_FAILED``);
* P4-5a: lot/serial lines and lot/serial-numbered items are rejected at create/PATCH/post and in the
  ledger T-08 posting path (``422 PROHIBITED_WORKSHEET_ITEM``; NetSuite: numbered items use the
  Inventory Adjustment form only); consigned/non-OWNED ownership, inactive items, >1,000 lines and
  unsupported ``worksheet_type`` values are rejected too. Direct-SQL rows are re-validated at post
  (no silent mispost). The owned, non-numbered absolute flow is unchanged.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date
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
from app.modules.inventory_ledger.errors import LedgerError, ProhibitedWorksheetItem
from app.modules.inventory_ledger.facade import PostingPort
from app.tests.integration.inventory_ledger.conftest import seed_world

pytestmark = pytest.mark.integration

DAY = "2026-10-23"

LEDGER_SCOPES = frozenset(
    {
        "inventory.transaction.read",
        "inventory.transaction.post",
        "inventory.transaction.reverse",
        "inventory.worksheet.create",
        "inventory.worksheet.post",
        "inventory.balance.read",
    }
)
COUNT_SCOPES = frozenset(
    {
        "inventory.count.read",
        "inventory.count.create",
        "inventory.count.capture",
        "inventory.count.approve",
        "inventory.count.post",
        "inventory.count.recount",
        "inventory.count.plan.manage",
    }
)
ALL_SCOPES = LEDGER_SCOPES | COUNT_SCOPES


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


async def _set_worksheet_require_approval(session: Any, tenant_id: uuid.UUID, enabled: bool) -> None:
    """These P4-5a guard tests exercise direct posting; opt out of the FS-04 approval gate."""
    await session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
            "VALUES (:id, :t, 'inventory', 'worksheet.require_approval', CAST(:value AS jsonb), 'boolean', false) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = EXCLUDED.value, "
            "value_type = EXCLUDED.value_type"
        ),
        {"id": uuid.uuid4(), "t": tenant_id, "value": "true" if enabled else "false"},
    )
    await session.flush()


@pytest.fixture()
async def audit_world(db_session: Any) -> dict[str, Any]:
    """Ledger world (tenant, item, location, status, item master) with counts enabled."""
    world = await seed_world(db_session, code_prefix="P4A")
    await _enable_counts(db_session, world["tenant_id"])
    await _set_worksheet_require_approval(db_session, world["tenant_id"], False)
    return world


@pytest.fixture()
def audit_app(db_session: Any, audit_world: dict[str, Any]) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(ledger_router)
    app.include_router(counts_router)

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    principal = Principal(
        identity_id=str(audit_world["identity_id"]),
        app_user_id=str(audit_world["app_user_id"]),
        tenant_id=str(audit_world["tenant_id"]),
        token_version=0,
        scopes=ALL_SCOPES,
    )
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    return app


@pytest.fixture()
async def audit_client(audit_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=audit_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def _receipt(
    port: PostingPort,
    world: dict[str, Any],
    *,
    qty: str = "10",
    unit_cost: str = "4",
    transaction_date: str = DAY,
    lot_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    movement: dict[str, Any] = {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": qty,
        "unit_cost": unit_cost,
        "movement_type": "RECEIPT",
        "value_base": str(Decimal(qty) * Decimal(unit_cost)),
    }
    if lot_id is not None:
        movement["details"] = [
            {
                "qty": qty,
                "lot_id": str(lot_id),
                "inventory_status_id": str(world["status_id"]),
                "ownership": "OWNED",
            }
        ]
    return await port.post_receipt(
        transaction_date=transaction_date,
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"p4a-rcpt-{uuid.uuid4().hex}",
        movements=[movement],
    )


async def _owned_on_hand(session: Any, world: dict[str, Any], *, lot_id: uuid.UUID | None = None) -> Decimal:
    if lot_id is None:
        sql = (
            "SELECT coalesce(sum(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
            "WHERE tenant_id = :t AND item_id = :i AND location_id = :l AND ownership = 'OWNED' "
            "AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
        )
        params: dict[str, Any] = {"t": world["tenant_id"], "i": world["item_id"], "l": world["location_id"]}
    else:
        sql = (
            "SELECT coalesce(sum(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
            "WHERE tenant_id = :t AND item_id = :i AND location_id = :l AND ownership = 'OWNED' "
            "AND qty_class = 'ON_HAND' AND lot_id = :lot"
        )
        params = {"t": world["tenant_id"], "i": world["item_id"], "l": world["location_id"], "lot": lot_id}
    return Decimal(str((await session.execute(text(sql), params)).scalar_one()))


async def _txn_rows(
    session: Any, world: dict[str, Any], tenant_column: str, source_doc_id: str
) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT t.id, t.transaction_type, t.source_doc_type, t.source_doc_id, "
            "       l.movement_type, l.ownership, l.qty_base, l.lot_id "
            "  FROM inventory_ledger.inventory_transaction t "
            "  JOIN inventory_ledger.inventory_transaction_line l "
            "    ON l.tenant_id = t.tenant_id AND l.inventory_transaction_id = t.id "
            " WHERE t.tenant_id = :t AND t.source_doc_id = :d "
            " ORDER BY t.ledger_sequence, l.line_number"
        ),
        {"t": world["tenant_id"], "d": source_doc_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _create_worksheet(
    client: httpx.AsyncClient,
    world: dict[str, Any],
    *,
    new_qty: str = "15",
    item_id: uuid.UUID | None = None,
    lot_id: uuid.UUID | None = None,
    serial_id: uuid.UUID | None = None,
    ownership: str | None = None,
    worksheet_type: str | None = None,
    lines: list[dict[str, Any]] | None = None,
) -> httpx.Response:
    if lines is None:
        line = _line(
            world,
            item_id=str(item_id or world["item_id"]),
            new_qty=new_qty,
            lot_id=str(lot_id) if lot_id is not None else None,
            serial_id=str(serial_id) if serial_id is not None else None,
            ownership=ownership,
        )
        lines = [line]
    body: dict[str, Any] = {"transaction_date": DAY, "memo": "P4-5 audit", "lines": lines}
    if worksheet_type is not None:
        body["worksheet_type"] = worksheet_type
    return await client.post(
        "/api/v1/inventory-worksheets",
        json=body,
        headers=_idem(),
    )


def _line(world: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """A valid owned/non-numbered worksheet line, with only the explicitly set overrides."""

    line: dict[str, Any] = {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "new_qty": "15",
        "unit_cost": "4",
    }
    for key, value in overrides.items():
        if value is not None:
            line[key] = value
    return line


async def _patch_worksheet(
    client: httpx.AsyncClient,
    world: dict[str, Any],
    worksheet_id: str,
    body: dict[str, Any],
    *,
    version: int | None = None,
) -> httpx.Response:
    headers = dict(world["headers"])
    if version is not None:
        headers["If-Match"] = str(version)
    return await client.patch(f"/api/v1/inventory-worksheets/{worksheet_id}", json=body, headers=headers)


async def _post_worksheet(client: httpx.AsyncClient, worksheet_id: str | uuid.UUID) -> httpx.Response:
    return await client.post(f"/api/v1/inventory-worksheets/{worksheet_id}/post", headers=_idem())


async def _worksheet_count(session: Any, world: dict[str, Any]) -> int:
    return int(
        (
            await session.execute(
                text("SELECT count(*) FROM inventory_ledger.inventory_worksheet WHERE tenant_id = :t"),
                {"t": world["tenant_id"]},
            )
        ).scalar_one()
    )


async def _t08_count(session: Any, world: dict[str, Any]) -> int:
    return int(
        (
            await session.execute(
                text(
                    "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                    "WHERE tenant_id = :t AND transaction_type = 'T-08'"
                ),
                {"t": world["tenant_id"]},
            )
        ).scalar_one()
    )


async def _line_ownership(
    session: Any, world: dict[str, Any], worksheet_id: str | uuid.UUID
) -> list[str]:
    rows = await session.execute(
        text(
            "SELECT ownership FROM inventory_ledger.inventory_worksheet_line "
            "WHERE tenant_id = :t AND inventory_worksheet_id = :w ORDER BY line_number"
        ),
        {"t": world["tenant_id"], "w": worksheet_id},
    )
    return [str(row["ownership"]) for row in rows.mappings().all()]


async def _create_item(
    session: Any, world: dict[str, Any], item_type_code: str, prefix: str = "P4A"
) -> tuple[uuid.UUID, str]:
    from app.modules.item_master.service import ItemMasterService

    item_number = f"{prefix}-{item_type_code[:4]}-{uuid.uuid4().hex[:6]}"
    created = await ItemMasterService(session, world["tenant_id"]).create_item(
        {
            "item_number": item_number,
            "display_name": f"{item_type_code} test item",
            "item_type_code": item_type_code,
        }
    )
    return uuid.UUID(str(created["id"])), item_number


async def _deactivate_item(session: Any, world: dict[str, Any], item_id: uuid.UUID) -> None:
    await session.execute(
        text("UPDATE item_master.item SET is_active = false, inactive_at = now() WHERE tenant_id = :t AND id = :i"),
        {"t": world["tenant_id"], "i": item_id},
    )


async def _insert_lot(session: Any, world: dict[str, Any], item_id: uuid.UUID | None = None) -> uuid.UUID:
    lot_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO traceability.lot (id, tenant_id, item_id, lot_number, is_active) "
            "VALUES (:id, :tenant, :item, :number, true)"
        ),
        {
            "id": lot_id,
            "tenant": world["tenant_id"],
            "item": item_id or world["item_id"],
            "number": f"P4A-LOT-{uuid.uuid4().hex[:8]}",
        },
    )
    return lot_id


async def _insert_serial(session: Any, world: dict[str, Any], item_id: uuid.UUID | None = None) -> uuid.UUID:
    serial_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO traceability.serial_number (id, tenant_id, item_id, serial_number) "
            "VALUES (:id, :tenant, :item, :number)"
        ),
        {
            "id": serial_id,
            "tenant": world["tenant_id"],
            "item": item_id or world["item_id"],
            "number": f"P4A-SER-{uuid.uuid4().hex[:8]}",
        },
    )
    return serial_id


async def _insert_raw_worksheet(
    session: Any,
    world: dict[str, Any],
    *,
    worksheet_type: str = "ABSOLUTE",
    status: str = "DRAFT",
    lines: list[dict[str, Any]] | None = None,
) -> uuid.UUID:
    """Insert a worksheet header + lines with raw SQL (bypasses the service guards)."""

    worksheet_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_worksheet "
            "(id, tenant_id, document_number, status, transaction_date, worksheet_type) "
            "VALUES (:id, :t, :n, :status, :d, :wt)"
        ),
        {
            "id": worksheet_id,
            "t": world["tenant_id"],
            "n": f"WS-RAW-{uuid.uuid4().hex[:10]}",
            "status": status,
            "d": date.fromisoformat(DAY),
            "wt": worksheet_type,
        },
    )
    for index, line in enumerate(lines or [_line(world)], start=1):
        await session.execute(
            text(
                "INSERT INTO inventory_ledger.inventory_worksheet_line "
                "(id, tenant_id, inventory_worksheet_id, line_number, item_id, location_id, "
                " inventory_status_id, ownership, lot_id, serial_id, new_qty) "
                "VALUES (:id, :t, :w, :line, :item, :location, :status, :ownership, :lot, :serial, :new_qty)"
            ),
            {
                "id": uuid.uuid4(),
                "t": world["tenant_id"],
                "w": worksheet_id,
                "line": index,
                "item": line.get("item_id", world["item_id"]),
                "location": line.get("location_id", world["location_id"]),
                "status": line.get("inventory_status_id", world["status_id"]),
                "ownership": line.get("ownership", "OWNED"),
                "lot": line.get("lot_id"),
                "serial": line.get("serial_id"),
                "new_qty": Decimal(str(line.get("new_qty", "15"))),
            },
        )
    return worksheet_id


async def _insert_raw_worksheet_with_many_lines(
    session: Any, world: dict[str, Any], *, row_count: int = 1001
) -> uuid.UUID:
    worksheet_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_worksheet "
            "(id, tenant_id, document_number, status, transaction_date, worksheet_type) "
            "VALUES (:id, :t, :n, 'DRAFT', :d, 'ABSOLUTE')"
        ),
        {
            "id": worksheet_id,
            "t": world["tenant_id"],
            "n": f"WS-RAW-MANY-{uuid.uuid4().hex[:8]}",
            "d": date.fromisoformat(DAY),
        },
    )
    await session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_worksheet_line "
            "(id, tenant_id, inventory_worksheet_id, line_number, item_id, location_id, "
            " inventory_status_id, new_qty) "
            "SELECT gen_random_uuid(), :t, :w, g, :item, :loc, :status, 0 "
            f"FROM generate_series(1, {int(row_count)}) AS g"
        ),
        {
            "t": world["tenant_id"],
            "w": worksheet_id,
            "item": world["item_id"],
            "loc": world["location_id"],
            "status": world["status_id"],
        },
    )
    return worksheet_id


async def _create_started_count(client: httpx.AsyncClient, world: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    created = await client.post(
        "/api/v1/inventory-counts",
        json={
            "count_type": "MANUAL",
            "count_date": DAY,
            "approval_required": False,
            "scope": {"items": [str(world["item_id"])], "locations": [str(world["location_id"])]},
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


# --------------------------------------------------------------------------- worksheet absolute --


async def test_worksheet_is_absolute_and_posts_t08_owned_adjustment(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")

    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    assert worksheet["status"] == "DRAFT"
    assert worksheet["worksheet_type"] == "ABSOLUTE"
    line = worksheet["lines"][0]
    assert Decimal(str(line["system_qty"])) == Decimal("10")
    assert Decimal(str(line["new_qty"])) == Decimal("15")
    assert Decimal(str(line["variance_qty"])) == Decimal("5")

    posted = await audit_client.post(f"/api/v1/inventory-worksheets/{worksheet['id']}/post", headers=_idem())
    assert posted.status_code == 200, posted.text
    assert posted.json()["transaction_id"]

    assert await _owned_on_hand(db_session, audit_world) == Decimal("15")
    rows = await _txn_rows(db_session, audit_world, "source_doc_id", worksheet["id"])
    assert len(rows) == 1
    assert rows[0]["transaction_type"] == "T-08"
    assert rows[0]["source_doc_type"] == "INVENTORY_WORKSHEET"
    assert rows[0]["movement_type"] == "WORKSHEET"
    assert rows[0]["ownership"] == "OWNED"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("5")


async def test_worksheet_post_rejects_snapshot_drift_and_patch_refreshes_snapshot(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    """FS-04 §5.14: post re-reads live on-hand and rejects drift beyond tolerance with 409."""
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")

    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("10")
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("5")

    # Stock moves while the worksheet is still DRAFT: live on-hand becomes 13.
    await _receipt(port, audit_world, qty="3", unit_cost="4")
    assert await _owned_on_hand(db_session, audit_world) == Decimal("13")

    posted = await audit_client.post(f"/api/v1/inventory-worksheets/{worksheet['id']}/post", headers=_idem())
    assert posted.status_code == 409, posted.text
    body = posted.json()
    assert body["code"] == "WORKSHEET_SNAPSHOT_DRIFT"
    assert body["details"][0]["tolerance"] == "0.000000000001"
    drift = body["details"][0]["lines"]
    assert len(drift) == 1
    assert Decimal(str(drift[0]["snapshot_qty"])) == Decimal("10")
    assert Decimal(str(drift[0]["current_qty"])) == Decimal("13")
    assert Decimal(str(drift[0]["drift"])) == Decimal("3")
    # No T-08 was written and the stored snapshot/variance are not silently re-based.
    assert await _owned_on_hand(db_session, audit_world) == Decimal("13")
    assert await _txn_rows(db_session, audit_world, "source_doc_id", worksheet["id"]) == []
    stored = (
        (
            await db_session.execute(
                text(
                    "SELECT system_qty, new_qty, variance_qty FROM inventory_ledger.inventory_worksheet_line "
                    "WHERE tenant_id = :t AND inventory_worksheet_id = :w"
                ),
                {"t": audit_world["tenant_id"], "w": worksheet["id"]},
            )
        )
        .mappings()
        .one()
    )
    assert Decimal(str(stored["system_qty"])) == Decimal("10")
    assert Decimal(str(stored["variance_qty"])) == Decimal("5")
    fetched = (await audit_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}")).json()
    assert fetched["status"] == "DRAFT"

    # Refresh the DRAFT snapshot by replacing the line (PATCH recaptures system_qty=13 -> variance 2).
    refreshed = await _patch_worksheet(
        audit_client,
        audit_world,
        worksheet["id"],
        {"lines": [_line(audit_world, new_qty="15")]},
        version=fetched["version"],
    )
    assert refreshed.status_code == 200, refreshed.text
    assert Decimal(str(refreshed.json()["lines"][0]["system_qty"])) == Decimal("13")
    assert Decimal(str(refreshed.json()["lines"][0]["variance_qty"])) == Decimal("2")

    reposted = await _post_worksheet(audit_client, worksheet["id"])
    assert reposted.status_code == 200, reposted.text
    assert await _owned_on_hand(db_session, audit_world) == Decimal("15")
    rows = await _txn_rows(db_session, audit_world, "source_doc_id", worksheet["id"])
    assert len(rows) == 1 and Decimal(str(rows[0]["qty_base"])) == Decimal("2")


async def test_worksheet_without_variance_is_rejected(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")
    created = await _create_worksheet(audit_client, audit_world, new_qty="10")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("0")

    posted = await audit_client.post(f"/api/v1/inventory-worksheets/{worksheet['id']}/post", headers=_idem())
    assert posted.status_code == 422, posted.text
    body = posted.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert "no variance" in body["message"].lower()
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")
    assert await _txn_rows(db_session, audit_world, "source_doc_id", worksheet["id"]) == []


# --------------------------------------------------------------------------- count variance -----


async def test_count_snapshot_variance_flow_posts_single_t20(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")

    count_id, lines = await _create_started_count(audit_client, audit_world)
    assert len(lines) == 1
    line = lines[0]
    assert line["ownership"] == "OWNED"
    assert Decimal(str(line["snapshot_qty"])) == Decimal("10")
    assert line.get("counted_qty") is None  # response_model_exclude_none=True omits uncounted fields

    captured = await audit_client.post(
        f"/api/v1/inventory-counts/{count_id}/lines",
        json={"client_batch_id": uuid.uuid4().hex, "lines": [{"line_id": line["id"], "counted_qty": "7"}]},
        headers=_idem(),
    )
    assert captured.status_code == 200, captured.text
    submitted = await audit_client.post(f"/api/v1/inventory-counts/{count_id}/submit", headers=_idem())
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "PENDING_REVIEW"

    # counts.post_on_approve defaults true: approve posts the variance in the same command (D-05).
    approved = await audit_client.post(f"/api/v1/inventory-counts/{count_id}/approve", headers=_idem())
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"
    assert body["posted_transaction_id"]

    assert await _owned_on_hand(db_session, audit_world) == Decimal("7")
    rows = await _txn_rows(db_session, audit_world, "source_doc_id", count_id)
    assert len(rows) == 1
    assert rows[0]["transaction_type"] == "T-20"
    assert rows[0]["source_doc_type"] == "INVENTORY_COUNT"
    assert rows[0]["movement_type"] == "COUNT_VARIANCE"
    assert rows[0]["ownership"] == "OWNED"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("-3")


async def test_zero_variance_count_finishes_posted_with_null_txn(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")

    count_id, lines = await _create_started_count(audit_client, audit_world)
    assert len(lines) == 1
    captured = await audit_client.post(
        f"/api/v1/inventory-counts/{count_id}/lines",
        json={"client_batch_id": uuid.uuid4().hex, "lines": [{"line_id": lines[0]["id"], "counted_qty": "10"}]},
        headers=_idem(),
    )
    assert captured.status_code == 200, captured.text
    await audit_client.post(f"/api/v1/inventory-counts/{count_id}/submit", headers=_idem())
    approved = await audit_client.post(f"/api/v1/inventory-counts/{count_id}/approve", headers=_idem())
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"
    assert body["posted_transaction_id"] is None
    assert await _txn_rows(db_session, audit_world, "source_doc_id", count_id) == []
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")


# --------------------------------------------------------------------------- P4-5a hardening ----


async def test_lot_worksheet_line_is_rejected(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    """P4-5a: a lot line is rejected at create (was the pre-hardening mispost in the audit)."""
    lot_id = await _insert_lot(db_session, audit_world)
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="5", unit_cost="4", lot_id=lot_id)
    assert await _owned_on_hand(db_session, audit_world, lot_id=lot_id) == Decimal("5")

    created = await _create_worksheet(audit_client, audit_world, new_qty="7", lot_id=lot_id)
    assert created.status_code == 422, created.text
    body = created.json()
    assert body["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert body["status"] == 422
    assert body["details"][0]["reason"] == "LOT_SERIAL_LINE"
    assert body["details"][0]["field"] == "lot_id"
    assert "lot" in body["message"].lower() or "serial" in body["message"].lower()

    # Nothing persisted and the lot balance is untouched (no non-absolute +7 delta).
    assert await _worksheet_count(db_session, audit_world) == 0
    assert await _t08_count(db_session, audit_world) == 0
    assert await _owned_on_hand(db_session, audit_world, lot_id=lot_id) == Decimal("5")


async def test_serial_worksheet_line_is_rejected(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    serial_id = await _insert_serial(db_session, audit_world)
    created = await _create_worksheet(audit_client, audit_world, new_qty="7", serial_id=serial_id)
    assert created.status_code == 422, created.text
    body = created.json()
    assert body["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert body["details"][0]["reason"] == "LOT_SERIAL_LINE"
    assert body["details"][0]["field"] == "serial_id"
    assert await _worksheet_count(db_session, audit_world) == 0
    assert await _t08_count(db_session, audit_world) == 0


async def test_numbered_item_types_rejected_on_create_and_update(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    """A numbered item is rejected even when the line carries no lot_id/serial_id."""
    numbered_ids: dict[str, uuid.UUID] = {}
    for item_type_code in ("LOT_NUMBERED", "SERIALIZED"):
        item_id, _ = await _create_item(db_session, audit_world, item_type_code)
        numbered_ids[item_type_code] = item_id
        created = await _create_worksheet(audit_client, audit_world, new_qty="1", item_id=item_id)
        assert created.status_code == 422, created.text
        body = created.json()
        assert body["code"] == "PROHIBITED_WORKSHEET_ITEM"
        assert body["details"][0]["reason"] == "NUMBERED_ITEM_TYPE"
        assert body["details"][0]["item_type_code"] == item_type_code
        assert body["details"][0]["item_id"] == str(item_id)
    assert await _worksheet_count(db_session, audit_world) == 0
    assert await _t08_count(db_session, audit_world) == 0

    # PATCH to a numbered item is rejected before deleting the original owned line.
    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    patched = await _patch_worksheet(
        audit_client,
        audit_world,
        worksheet["id"],
        {"lines": [_line(audit_world, item_id=str(numbered_ids["LOT_NUMBERED"]), new_qty="20")]},
        version=worksheet["version"],
    )
    assert patched.status_code == 422, patched.text
    assert patched.json()["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert patched.json()["details"][0]["reason"] == "NUMBERED_ITEM_TYPE"
    fetched = await audit_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}")
    assert fetched.status_code == 200, fetched.text
    assert len(fetched.json()["lines"]) == 1
    assert fetched.json()["lines"][0]["item_id"] == str(audit_world["item_id"])
    assert Decimal(str(fetched.json()["lines"][0]["new_qty"])) == Decimal("15")


async def test_consigned_and_non_owned_ownership_rejected_on_create_update_and_post(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    # Explicit CONSIGNED at create -> clear 422, nothing persisted.
    created = await _create_worksheet(audit_client, audit_world, new_qty="15", ownership="CONSIGNED")
    assert created.status_code == 422, created.text
    body = created.json()
    assert body["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert body["details"][0]["reason"] == "CONSIGNED_OWNERSHIP"
    assert body["details"][0]["ownership"] == "CONSIGNED"
    assert await _worksheet_count(db_session, audit_world) == 0
    assert await _t08_count(db_session, audit_world) == 0

    # Other non-OWNED ownership is rejected too.
    other = await _create_worksheet(audit_client, audit_world, new_qty="15", ownership="IN_TRANSIT")
    assert other.status_code == 422, other.text
    assert other.json()["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert other.json()["details"][0]["reason"] == "NON_OWNED_OWNERSHIP"
    assert await _worksheet_count(db_session, audit_world) == 0

    # Explicit OWNED is accepted and stored as OWNED; PATCH with CONSIGNED is rejected atomically.
    created = await _create_worksheet(audit_client, audit_world, new_qty="15", ownership="OWNED")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    assert await _line_ownership(db_session, audit_world, worksheet["id"]) == ["OWNED"]
    for bad_ownership, reason in (("CONSIGNED", "CONSIGNED_OWNERSHIP"), ("IN_TRANSIT", "NON_OWNED_OWNERSHIP")):
        patched = await _patch_worksheet(
            audit_client,
            audit_world,
            worksheet["id"],
            {"lines": [_line(audit_world, new_qty="20", ownership=bad_ownership)]},
            version=worksheet["version"],
        )
        assert patched.status_code == 422, patched.text
        assert patched.json()["code"] == "PROHIBITED_WORKSHEET_ITEM"
        assert patched.json()["details"][0]["reason"] == reason
        fetched = await audit_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}")
        assert len(fetched.json()["lines"]) == 1
        assert Decimal(str(fetched.json()["lines"][0]["new_qty"])) == Decimal("15")
        assert await _line_ownership(db_session, audit_world, worksheet["id"]) == ["OWNED"]

    # A direct-SQL row with ownership CONSIGNED cannot post: re-validated at post, never misposted.
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")
    raw_ws = await _insert_raw_worksheet(
        db_session,
        audit_world,
        lines=[_line(audit_world, new_qty="15", ownership="CONSIGNED")],
    )
    posted = await _post_worksheet(audit_client, raw_ws)
    assert posted.status_code == 422, posted.text
    assert posted.json()["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert posted.json()["details"][0]["reason"] == "CONSIGNED_OWNERSHIP"
    assert await _t08_count(db_session, audit_world) == 0
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")
    status = (
        await db_session.execute(
            text("SELECT status FROM inventory_ledger.inventory_worksheet WHERE id = :id AND tenant_id = :t"),
            {"id": raw_ws, "t": audit_world["tenant_id"]},
        )
    ).scalar_one()
    assert status == "DRAFT"


async def test_worksheet_type_validated_on_create_patch_and_post(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    created = await _create_worksheet(
        audit_client, audit_world, new_qty="15", worksheet_type="INCREMENTAL"
    )
    assert created.status_code == 422, created.text
    body = created.json()
    assert body["code"] == "INVALID_WORKSHEET_TYPE"
    assert body["details"][0]["field"] == "worksheet_type"
    assert body["details"][0]["allowed"] == ["ABSOLUTE"]
    assert await _worksheet_count(db_session, audit_world) == 0
    assert await _t08_count(db_session, audit_world) == 0

    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    assert worksheet["worksheet_type"] == "ABSOLUTE"
    patched = await _patch_worksheet(
        audit_client,
        audit_world,
        worksheet["id"],
        {"worksheet_type": "INCREMENTAL", "memo": "should not persist"},
        version=worksheet["version"],
    )
    assert patched.status_code == 422, patched.text
    assert patched.json()["code"] == "INVALID_WORKSHEET_TYPE"
    fetched = (await audit_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}")).json()
    assert fetched["worksheet_type"] == "ABSOLUTE"
    assert fetched["memo"] == "P4-5 audit"

    # Direct-SQL header with an unsupported type cannot post.
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")
    raw_ws = await _insert_raw_worksheet(db_session, audit_world, worksheet_type="INCREMENTAL")
    posted = await _post_worksheet(audit_client, raw_ws)
    assert posted.status_code == 422, posted.text
    assert posted.json()["code"] == "INVALID_WORKSHEET_TYPE"
    assert await _t08_count(db_session, audit_world) == 0
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")


async def test_direct_sql_lot_serial_and_numbered_rows_cannot_post(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    lot_id = await _insert_lot(db_session, audit_world)
    serial_id = await _insert_serial(db_session, audit_world)
    numbered_item_id, _ = await _create_item(db_session, audit_world, "LOT_NUMBERED")
    cases: list[tuple[dict[str, Any], str, str | None]] = [
        ({"lot_id": lot_id}, "LOT_SERIAL_LINE", "lot_id"),
        ({"serial_id": serial_id}, "LOT_SERIAL_LINE", "serial_id"),
        ({"item_id": numbered_item_id}, "NUMBERED_ITEM_TYPE", None),
    ]
    for line_overrides, reason, field in cases:
        raw_ws = await _insert_raw_worksheet(
            db_session, audit_world, lines=[_line(audit_world, **line_overrides)]
        )
        posted = await _post_worksheet(audit_client, raw_ws)
        assert posted.status_code == 422, posted.text
        body = posted.json()
        assert body["code"] == "PROHIBITED_WORKSHEET_ITEM"
        assert body["details"][0]["reason"] == reason
        if field is not None:
            assert body["details"][0]["field"] == field
        status = (
            await db_session.execute(
                text("SELECT status FROM inventory_ledger.inventory_worksheet WHERE id = :id AND tenant_id = :t"),
                {"id": raw_ws, "t": audit_world["tenant_id"]},
            )
        ).scalar_one()
        assert status == "DRAFT"
    assert await _t08_count(db_session, audit_world) == 0


async def test_inactive_item_rejected_on_create_and_post(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    inactive_item_id, _ = await _create_item(db_session, audit_world, "INVENTORY")
    await _deactivate_item(db_session, audit_world, inactive_item_id)
    created = await _create_worksheet(audit_client, audit_world, new_qty="1", item_id=inactive_item_id)
    assert created.status_code == 422, created.text
    body = created.json()
    assert body["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert body["details"][0]["reason"] == "INACTIVE_ITEM"
    assert await _worksheet_count(db_session, audit_world) == 0
    assert await _t08_count(db_session, audit_world) == 0

    # The item can become inactive after the draft is created: post re-checks and refuses.
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")
    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    await _deactivate_item(db_session, audit_world, audit_world["item_id"])
    posted = await _post_worksheet(audit_client, worksheet["id"])
    assert posted.status_code == 422, posted.text
    assert posted.json()["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert posted.json()["details"][0]["reason"] == "INACTIVE_ITEM"
    assert await _t08_count(db_session, audit_world) == 0
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")


async def test_worksheet_line_limit_enforced_on_create_update_and_post(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    too_many = [_line(audit_world, new_qty="1") for _ in range(1001)]
    created = await _create_worksheet(audit_client, audit_world, lines=too_many)
    assert created.status_code == 422, created.text
    body = created.json()
    assert body["code"] == "WORKSHEET_LINE_LIMIT_EXCEEDED"
    assert body["details"][0]["lines"] == 1001
    assert body["details"][0]["max_lines"] == 1000
    assert await _worksheet_count(db_session, audit_world) == 0
    assert await _t08_count(db_session, audit_world) == 0

    # Exactly 1,000 lines is the supported boundary.
    boundary = await _create_worksheet(
        audit_client, audit_world, lines=[_line(audit_world, new_qty="0") for _ in range(1000)]
    )
    assert boundary.status_code == 201, boundary.text
    assert len(boundary.json()["lines"]) == 1000

    # PATCH over the cap is rejected before deleting the original line.
    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    patched = await _patch_worksheet(
        audit_client,
        audit_world,
        worksheet["id"],
        {"lines": too_many},
        version=worksheet["version"],
    )
    assert patched.status_code == 422, patched.text
    assert patched.json()["code"] == "WORKSHEET_LINE_LIMIT_EXCEEDED"
    fetched = (await audit_client.get(f"/api/v1/inventory-worksheets/{worksheet['id']}")).json()
    assert len(fetched["lines"]) == 1
    assert Decimal(str(fetched["lines"][0]["new_qty"])) == Decimal("15")

    # Direct-SQL rows over the cap cannot post.
    raw_ws = await _insert_raw_worksheet_with_many_lines(db_session, audit_world, row_count=1001)
    posted = await _post_worksheet(audit_client, raw_ws)
    assert posted.status_code == 422, posted.text
    assert posted.json()["code"] == "WORKSHEET_LINE_LIMIT_EXCEEDED"
    assert await _t08_count(db_session, audit_world) == 0


async def test_owned_worksheet_patch_then_post_still_absolute_owned(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")
    created = await _create_worksheet(audit_client, audit_world, new_qty="12")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    assert Decimal(str(worksheet["lines"][0]["system_qty"])) == Decimal("10")
    assert Decimal(str(worksheet["lines"][0]["variance_qty"])) == Decimal("2")

    patched = await _patch_worksheet(
        audit_client,
        audit_world,
        worksheet["id"],
        {"lines": [_line(audit_world, new_qty="20", ownership="OWNED")]},
        version=worksheet["version"],
    )
    assert patched.status_code == 200, patched.text
    line = patched.json()["lines"][0]
    assert Decimal(str(line["system_qty"])) == Decimal("10")
    assert Decimal(str(line["new_qty"])) == Decimal("20")
    assert Decimal(str(line["variance_qty"])) == Decimal("10")

    posted = await _post_worksheet(audit_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, audit_world) == Decimal("20")
    rows = await _txn_rows(db_session, audit_world, "source_doc_id", worksheet["id"])
    assert len(rows) == 1
    assert rows[0]["transaction_type"] == "T-08"
    assert rows[0]["movement_type"] == "WORKSHEET"
    assert rows[0]["ownership"] == "OWNED"
    assert Decimal(str(rows[0]["qty_base"])) == Decimal("10")

    # A retry of an already-POSTED worksheet replays the original T-08 (no double post).
    replayed = await _post_worksheet(audit_client, worksheet["id"])
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["replayed"] is True
    assert replayed.json()["transaction_id"] == posted.json()["transaction_id"]
    assert await _owned_on_hand(db_session, audit_world) == Decimal("20")
    assert await _t08_count(db_session, audit_world) == 1


async def test_voided_worksheet_cannot_be_posted(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")
    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    voided = await audit_client.post(
        f"/api/v1/inventory-worksheets/{worksheet['id']}/void", headers=_idem()
    )
    assert voided.status_code == 200, voided.text
    assert voided.json()["status"] == "VOID"

    posted = await _post_worksheet(audit_client, worksheet["id"])
    assert posted.status_code == 409, posted.text
    assert posted.json()["code"] == "INVALID_STATE_TRANSITION"
    assert await _t08_count(db_session, audit_world) == 0
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")


async def test_reversed_owned_worksheet_cannot_be_reposted(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    """T-08 reversal is still allowed (pre-hardening rows can be repaired); re-post is rejected."""
    port = PostingPort(db_session, audit_world["tenant_id"])
    await _receipt(port, audit_world, qty="10", unit_cost="4")
    created = await _create_worksheet(audit_client, audit_world, new_qty="15")
    assert created.status_code == 201, created.text
    worksheet = created.json()
    posted = await _post_worksheet(audit_client, worksheet["id"])
    assert posted.status_code == 200, posted.text
    assert await _owned_on_hand(db_session, audit_world) == Decimal("15")
    assert await _t08_count(db_session, audit_world) == 1

    reversed_resp = await audit_client.post(
        f"/api/v1/inventory-worksheets/{worksheet['id']}/reverse",
        json={"reason": "P4-5a reversal check"},
        headers=_idem(),
    )
    assert reversed_resp.status_code == 200, reversed_resp.text
    assert reversed_resp.json()["reversal_transaction_id"]
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")
    assert await _t08_count(db_session, audit_world) == 2

    reposted = await _post_worksheet(audit_client, worksheet["id"])
    assert reposted.status_code == 409, reposted.text
    assert reposted.json()["code"] == "INVALID_STATE_TRANSITION"
    assert await _t08_count(db_session, audit_world) == 2
    assert await _owned_on_hand(db_session, audit_world) == Decimal("10")


async def test_direct_t08_ledger_posting_guard_blocks_bypass(
    audit_world: dict[str, Any], db_session: Any
) -> None:
    """PostingPort.post_worksheet cannot bypass the worksheet prohibitions (defense in depth)."""
    port = PostingPort(db_session, audit_world["tenant_id"])
    lot_id = uuid.uuid4()
    base = {
        "item_id": str(audit_world["item_id"]),
        "location_id": str(audit_world["location_id"]),
        "inventory_status_id": str(audit_world["status_id"]),
        "ownership": "OWNED",
        "qty": "1",
        "movement_type": "WORKSHEET",
    }

    async def _post(movement: dict[str, Any]) -> LedgerError:
        with pytest.raises(ProhibitedWorksheetItem) as excinfo:
            await port.post_worksheet(
                transaction_date=DAY,
                source_doc_type="INVENTORY_WORKSHEET",
                source_doc_id=str(uuid.uuid4()),
                idempotency_key=f"p4a-t08-{uuid.uuid4().hex}",
                movements=[movement],
            )
        return excinfo.value

    error = await _post(base | {"lot_id": str(lot_id)})
    assert error.code == "PROHIBITED_WORKSHEET_ITEM"
    assert error.http_status == 422
    assert error.details["reason"] == "LOT_SERIAL_LINE"

    error = await _post(
        base
        | {
            "details": [
                {
                    "qty": "1",
                    "lot_id": str(lot_id),
                    "inventory_status_id": str(audit_world["status_id"]),
                    "ownership": "OWNED",
                }
            ]
        }
    )
    assert error.details["reason"] == "LOT_SERIAL_LINE"

    error = await _post(base | {"ownership": "CONSIGNED"})
    assert error.code == "PROHIBITED_WORKSHEET_ITEM"
    assert error.details["reason"] == "CONSIGNED_OWNERSHIP"

    numbered_item_id, _ = await _create_item(db_session, audit_world, "LOT_NUMBERED")
    error = await _post(base | {"item_id": str(numbered_item_id)})
    assert error.details["reason"] == "NUMBERED_ITEM_TYPE"

    inactive_item_id, _ = await _create_item(db_session, audit_world, "INVENTORY")
    await _deactivate_item(db_session, audit_world, inactive_item_id)
    error = await _post(base | {"item_id": str(inactive_item_id)})
    assert error.details["reason"] == "INACTIVE_ITEM"

    assert await _t08_count(db_session, audit_world) == 0


async def test_generic_t08_posting_route_rejects_consigned_movement(
    audit_client: httpx.AsyncClient, audit_world: dict[str, Any], db_session: Any
) -> None:
    response = await audit_client.post(
        "/api/v1/inventory-transactions",
        json={
            "posting_type": "T-08",
            "transaction_date": DAY,
            "source_doc_type": "INVENTORY_WORKSHEET",
            "source_doc_id": str(uuid.uuid4()),
            "movements": [
                {
                    "item_id": str(audit_world["item_id"]),
                    "location_id": str(audit_world["location_id"]),
                    "inventory_status_id": str(audit_world["status_id"]),
                    "ownership": "CONSIGNED",
                    "qty": "1",
                    "movement_type": "WORKSHEET",
                }
            ],
        },
        headers=_idem(),
    )
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "PROHIBITED_WORKSHEET_ITEM"
    assert body["details"][0]["reason"] == "CONSIGNED_OWNERSHIP"
    assert await _t08_count(db_session, audit_world) == 0
