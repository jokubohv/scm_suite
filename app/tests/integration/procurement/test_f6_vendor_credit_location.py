"""F6 vendor-credit explicit T-05 posting location regression tests.

Covers the 0047 ``procurement.vendor_credit_line.location_id`` behaviour end to end:

* explicit standalone credit line posts its T-05 value-only movement at the explicit location
  (and exposes/stores ``location_id`` on create and GET);
* explicit location wins over a linked bill/PO location while linked credits without an explicit
  location keep the existing linked-document resolution;
* unknown/cross-tenant (404, no leak) and inactive/UNALLOCATED (422) explicit locations are rejected
  with no partial credit/line rows; a location deactivated after create is rejected at post time;
* fallback still picks the oldest active non-UNALLOCATED location and keeps the 422 guard when only
  UNALLOCATED is available (credit stays DRAFT, no ledger transaction);
* partial explicit locations on a multi-line credit resolve deterministically per line.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.modules.procurement.testing import _insert_location

pytestmark = pytest.mark.integration


def _headers(world: dict[str, Any]) -> dict[str, str]:
    return {**world["headers"], "Idempotency-Key": uuid4().hex}


async def _location(
    db_session: Any,
    tenant_id: Any,
    code: str,
    *,
    is_unallocated: bool = False,
    is_inactive: bool = False,
    age_days: int = 0,
) -> uuid.UUID:
    location_id = await _insert_location(db_session, tenant_id, code=code)
    await db_session.execute(
        text(
            "UPDATE traceability.location SET is_unallocated = :unalloc, location_type = :kind, "
            "is_inactive = :inactive, created_at = :created_at WHERE tenant_id = :t AND id = :id"
        ),
        {
            "unalloc": is_unallocated,
            "kind": "UNALLOCATED" if is_unallocated else "WAREHOUSE",
            "inactive": is_inactive,
            "created_at": datetime.now(UTC) - timedelta(days=age_days),
            "t": tenant_id,
            "id": location_id,
        },
    )
    return location_id


def _credit_payload(world: dict[str, Any], lines: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "vendor_id": str(world["vendor_id"]),
        "transaction_date": "2026-10-23",
        "lines": lines,
        **extra,
    }


def _item_line(world: dict[str, Any], qty: str = "1", price: str = "5", **extra: Any) -> dict[str, Any]:
    return {"item_id": str(world["item_id"]), "qty": qty, "unit_price": price, **extra}


async def _t05_rows(db_session: Any, tenant_id: Any, txn_id: Any) -> list[dict[str, Any]]:
    rows = (
        await db_session.execute(
            text(
                "SELECT t.transaction_type, t.source_doc_type, t.source_doc_id, t.total_qty_base, "
                "       t.total_value_base, l.line_number, l.location_id, l.qty_base, l.value_base, "
                "       l.movement_type, l.movement_direction, l.source_line_ref "
                "FROM inventory_ledger.inventory_transaction t "
                "JOIN inventory_ledger.inventory_transaction_line l "
                "  ON l.tenant_id = t.tenant_id AND l.inventory_transaction_id = t.id "
                "WHERE t.tenant_id = :t AND t.id = :txn ORDER BY l.line_number"
            ),
            {"t": tenant_id, "txn": txn_id},
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def _credit_row_counts(db_session: Any, tenant_id: Any) -> tuple[int, int]:
    credits = (
        await db_session.execute(
            text("SELECT count(*) FROM procurement.vendor_credit WHERE tenant_id = :t"), {"t": tenant_id}
        )
    ).scalar_one()
    lines = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM procurement.vendor_credit_line l "
                "JOIN procurement.vendor_credit c ON c.tenant_id = l.tenant_id AND c.id = l.vendor_credit_id "
                "WHERE c.tenant_id = :t"
            ),
            {"t": tenant_id},
        )
    ).scalar_one()
    return int(credits), int(lines)


async def _create_po(client: Any, world: dict[str, Any], *, ship_to: Any = None) -> dict[str, Any]:
    created = await client.post(
        "/api/v1/purchase-orders",
        json={
            "vendor_id": str(world["vendor_id"]),
            "po_type": "STANDARD",
            "currency_code": "USD",
            "transaction_date": "2026-10-23",
            "ship_to_location_id": str(ship_to or world["location_id"]),
            "lines": [{
                "item_id": str(world["item_id"]),
                "qty_ordered": 4,
                "unit_price": "5",
                "expected_receipt_date": "2026-11-01",
            }],
        },
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    return created.json()


async def _create_bill(client: Any, world: dict[str, Any], po: dict[str, Any]) -> dict[str, Any]:
    created = await client.post(
        "/api/v1/vendor-bills",
        json={
            "vendor_id": str(world["vendor_id"]),
            "vendor_bill_number": f"F6-BILL-{uuid4().hex[:10]}",
            "purchase_order_id": po["id"],
            "currency_code": "USD",
            "transaction_date": "2026-10-23",
            "lines": [{
                "item_id": str(world["item_id"]),
                "qty": 2,
                "unit_price": "5",
                "purchase_order_line_id": po["lines"][0]["id"],
            }],
        },
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    return created.json()


async def test_explicit_location_honoured_on_standalone_credit_t05(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    # Explicit location is newer than the tenant's default location, so posting at it proves the
    # explicit line location (not the fallback) was used.
    explicit = await _location(db_session, world["tenant_id"], f"EXPL-{uuid4().hex[:6]}", age_days=-1)
    balances_before = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :t AND item_id = :i"
            ),
            {"t": world["tenant_id"], "i": world["item_id"]},
        )
    ).scalar_one()

    created = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(world, [_item_line(world, qty="2", price="3.5", location_id=str(explicit))]),
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    credit = created.json()
    credit_id = credit["id"]
    assert len(credit["lines"]) == 1
    assert UUID(str(credit["lines"][0]["location_id"])) == explicit

    fetched = await client.get(f"/api/v1/vendor-credits/{credit_id}", headers=world["headers"])
    assert fetched.status_code == 200, fetched.text
    assert UUID(str(fetched.json()["lines"][0]["location_id"])) == explicit

    stored = (
        await db_session.execute(
            text(
                "SELECT location_id FROM procurement.vendor_credit_line "
                "WHERE tenant_id = :t AND vendor_credit_id = :c"
            ),
            {"t": world["tenant_id"], "c": credit_id},
        )
    ).scalar_one()
    assert UUID(str(stored)) == explicit

    posted = await client.post(
        f"/api/v1/vendor-credits/{credit_id}/post", json={}, headers=_headers(world)
    )
    assert posted.status_code == 200, posted.text
    txn_id = posted.json()["posted_transaction_id"]
    assert txn_id
    rows = await _t05_rows(db_session, world["tenant_id"], txn_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["transaction_type"] == "T-05"
    assert row["source_doc_type"] == "VENDOR_CREDIT"
    assert UUID(str(row["source_doc_id"])) == UUID(credit_id)
    assert UUID(str(row["location_id"])) == explicit
    assert UUID(str(row["location_id"])) != UUID(str(world["location_id"]))
    assert float(row["qty_base"]) == 0.0
    assert float(row["value_base"]) == 7.0
    assert float(row["total_qty_base"]) == 0.0
    assert float(row["total_value_base"]) == 7.0
    assert row["movement_type"] == "COST_ONLY"
    assert row["movement_direction"] == "VALUE_ONLY"

    # T-05 is value-only: no physical location balance row is created/changed.
    balances_after = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :t AND item_id = :i"
            ),
            {"t": world["tenant_id"], "i": world["item_id"]},
        )
    ).scalar_one()
    assert balances_after == balances_before


async def test_explicit_location_overrides_linked_bill_po_location(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    explicit = await _location(db_session, world["tenant_id"], f"EXPL-LINK-{uuid4().hex[:6]}")
    po = await _create_po(client, world, ship_to=world["location_id"])
    bill = await _create_bill(client, world, po)

    created = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(
            world,
            [_item_line(world, qty="1", price="5", location_id=str(explicit))],
            vendor_bill_id=bill["id"],
        ),
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    credit_id = created.json()["id"]
    posted = await client.post(
        f"/api/v1/vendor-credits/{credit_id}/post", json={}, headers=_headers(world)
    )
    assert posted.status_code == 200, posted.text
    rows = await _t05_rows(db_session, world["tenant_id"], posted.json()["posted_transaction_id"])
    assert len(rows) == 1
    assert UUID(str(rows[0]["location_id"])) == explicit
    assert UUID(str(rows[0]["location_id"])) != UUID(str(world["location_id"]))


async def test_linked_credit_without_explicit_location_is_unchanged(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    po = await _create_po(client, world, ship_to=world["location_id"])
    bill = await _create_bill(client, world, po)

    created = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(world, [_item_line(world, qty="1", price="5")], vendor_bill_id=bill["id"]),
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    credit = created.json()
    assert credit["lines"][0]["location_id"] is None

    posted = await client.post(
        f"/api/v1/vendor-credits/{credit['id']}/post", json={}, headers=_headers(world)
    )
    assert posted.status_code == 200, posted.text
    rows = await _t05_rows(db_session, world["tenant_id"], posted.json()["posted_transaction_id"])
    assert len(rows) == 1
    assert UUID(str(rows[0]["location_id"])) == UUID(str(world["location_id"]))


async def test_invalid_explicit_locations_rejected_without_partial_credit(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    from app.modules.procurement.testing import seed_procurement_world

    other = await seed_procurement_world(db_session, code_prefix="OTH")
    inactive = await _location(
        db_session, world["tenant_id"], f"INACT-{uuid4().hex[:6]}", is_inactive=True
    )
    sentinel = await _location(
        db_session, world["tenant_id"], f"UNALLOC-{uuid4().hex[:6]}", is_unallocated=True
    )
    unknown = uuid.uuid4()

    # Multi-line payload: the first line is valid; the second line has the bad location. No header
    # or first-line row may be written when any line location is rejected.
    for bad, expected_status, expected_code in (
        (unknown, 404, "NOT_FOUND"),
        (other["location_id"], 404, "NOT_FOUND"),
        (inactive, 422, "VALIDATION_FAILED"),
        (sentinel, 422, "VALIDATION_FAILED"),
    ):
        response = await client.post(
            "/api/v1/vendor-credits",
            json=_credit_payload(
                world,
                [
                    _item_line(world, qty="1", price="5"),
                    _item_line(world, qty="1", price="5", location_id=str(bad)),
                ],
            ),
            headers=_headers(world),
        )
        assert response.status_code == expected_status, (bad, response.status_code, response.text)
        assert response.json()["code"] == expected_code
        if expected_status == 404:
            # Cross-tenant ids are indistinguishable from unknown ones and never echoed.
            assert response.json()["message"] == "location not found"
            assert str(bad) not in response.text
        else:
            assert "location" in response.json()["message"].lower()

    # Malformed UUID in a line is rejected at the API boundary as 422.
    malformed = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(world, [_item_line(world, qty="1", price="5", location_id="not-a-uuid")]),
        headers=_headers(world),
    )
    assert malformed.status_code == 422, malformed.text

    assert await _credit_row_counts(db_session, world["tenant_id"]) == (0, 0)
    other_counts = await _credit_row_counts(db_session, other["tenant_id"])
    assert other_counts == (0, 0)


async def test_post_revalidates_explicit_location_deactivated_after_create(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    explicit = await _location(db_session, world["tenant_id"], f"LATER-{uuid4().hex[:6]}")
    created = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(world, [_item_line(world, location_id=str(explicit))]),
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    credit_id = created.json()["id"]
    await db_session.execute(
        text(
            "UPDATE traceability.location SET is_inactive = true "
            "WHERE tenant_id = :t AND id = :id"
        ),
        {"t": world["tenant_id"], "id": explicit},
    )
    posted = await client.post(
        f"/api/v1/vendor-credits/{credit_id}/post", json={}, headers=_headers(world)
    )
    assert posted.status_code == 422, posted.text
    assert posted.json()["code"] == "VALIDATION_FAILED"

    detail = await client.get(f"/api/v1/vendor-credits/{credit_id}", headers=world["headers"])
    assert detail.status_code == 200
    assert detail.json()["status"] == "DRAFT"
    assert detail.json()["posted_transaction_id"] is None
    txns = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND source_doc_type = 'VENDOR_CREDIT' AND source_doc_id = :c"
            ),
            {"t": world["tenant_id"], "c": credit_id},
        )
    ).scalar_one()
    assert int(txns) == 0


async def test_fallback_ignores_inactive_and_unallocated_and_picks_oldest_active(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    # world default is newer than the oldest active normal location; inactive + UNALLOCATED are older
    # still and must be ignored.
    await db_session.execute(
        text("UPDATE traceability.location SET created_at = :c WHERE tenant_id = :t AND id = :id"),
        {
            "c": datetime.now(UTC) - timedelta(hours=1),
            "t": world["tenant_id"],
            "id": world["location_id"],
        },
    )
    oldest_active = await _location(db_session, world["tenant_id"], f"OLD-ACT-{uuid4().hex[:5]}", age_days=5)
    newer_active = await _location(db_session, world["tenant_id"], f"NEW-ACT-{uuid4().hex[:5]}", age_days=2)
    await _location(
        db_session, world["tenant_id"], f"OLD-INACT-{uuid4().hex[:5]}", is_inactive=True, age_days=9
    )
    await _location(
        db_session, world["tenant_id"], f"OLD-SENT-{uuid4().hex[:5]}", is_unallocated=True, age_days=10
    )
    assert oldest_active != newer_active

    created = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(world, [_item_line(world, qty="1", price="8")]),
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    posted = await client.post(
        f"/api/v1/vendor-credits/{created.json()['id']}/post", json={}, headers=_headers(world)
    )
    assert posted.status_code == 200, posted.text
    rows = await _t05_rows(db_session, world["tenant_id"], posted.json()["posted_transaction_id"])
    assert len(rows) == 1
    assert UUID(str(rows[0]["location_id"])) == oldest_active
    assert float(rows[0]["value_base"]) == 8.0


async def test_only_unallocated_available_returns_422_and_stays_draft(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    await db_session.execute(
        text("UPDATE traceability.location SET is_inactive = true WHERE tenant_id = :t"),
        {"t": world["tenant_id"]},
    )
    sentinel = await _location(
        db_session, world["tenant_id"], f"ONLY-SENT-{uuid4().hex[:5]}", is_unallocated=True, age_days=2
    )
    created = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(world, [_item_line(world, qty="1", price="5")]),
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    credit_id = created.json()["id"]
    assert created.json()["lines"][0]["location_id"] is None

    posted = await client.post(
        f"/api/v1/vendor-credits/{credit_id}/post", json={}, headers=_headers(world)
    )
    assert posted.status_code == 422, posted.text
    assert posted.json()["code"] == "VALIDATION_FAILED"

    detail = await client.get(f"/api/v1/vendor-credits/{credit_id}", headers=world["headers"])
    assert detail.status_code == 200
    assert detail.json()["status"] == "DRAFT"
    assert detail.json()["posted_transaction_id"] is None
    txns = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND source_doc_type = 'VENDOR_CREDIT' AND source_doc_id = :c"
            ),
            {"t": world["tenant_id"], "c": credit_id},
        )
    ).scalar_one()
    assert int(txns) == 0
    # No T-05 line was posted at the sentinel.
    sentinel_lines = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction_line "
                "WHERE tenant_id = :t AND location_id = :id"
            ),
            {"t": world["tenant_id"], "id": sentinel},
        )
    ).scalar_one()
    assert int(sentinel_lines) == 0


async def test_partial_explicit_locations_resolve_deterministically_per_line(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    explicit = await _location(db_session, world["tenant_id"], f"PART-{uuid4().hex[:6]}", age_days=-1)
    created = await client.post(
        "/api/v1/vendor-credits",
        json=_credit_payload(
            world,
            [
                _item_line(world, qty="1", price="3", location_id=str(explicit)),
                _item_line(world, qty="1", price="4"),
            ],
        ),
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    credit = created.json()
    credit_id = credit["id"]
    assert UUID(str(credit["lines"][0]["location_id"])) == explicit
    assert credit["lines"][1]["location_id"] is None

    posted = await client.post(
        f"/api/v1/vendor-credits/{credit_id}/post", json={}, headers=_headers(world)
    )
    assert posted.status_code == 200, posted.text
    rows = await _t05_rows(db_session, world["tenant_id"], posted.json()["posted_transaction_id"])
    assert len(rows) == 2
    first, second = rows
    assert first["source_line_ref"] == "1"
    assert UUID(str(first["location_id"])) == explicit
    assert float(first["value_base"]) == 3.0
    assert second["source_line_ref"] == "2"
    # Line 2 has no explicit location: falls back to the tenant's oldest active non-UNALLOCATED
    # location (the seeded world location, older than the explicit one).
    assert UUID(str(second["location_id"])) == UUID(str(world["location_id"]))
    assert float(second["value_base"]) == 4.0
    assert float(first["total_value_base"]) == 7.0
