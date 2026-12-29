"""FS-08 If-Match optimistic concurrency for the eight editable-resource PATCH routes.

Covers vendor, vendor-category, item-vendor, vendor-contract, purchase-requisition, purchase-order,
item-receipt and vendor-bill PATCH:

* GET ETag (detail GETs) or list-item ``version`` (list-only resources) is accepted as ``If-Match``
  and a successful PATCH increments ``version`` exactly once;
* a stale ``If-Match`` returns ``412 STALE_VERSION`` without mutating the row, replacing lines or
  writing audit/outbox rows, and leaves sibling rows untouched;
* malformed / contradictory preconditions return ``422 PRECONDITION_INVALID``;
* an absent ``If-Match`` keeps the legacy unconditional update working; body ``version`` remains a
  compatible precondition (stale body version is also ``412 STALE_VERSION``).
"""

from __future__ import annotations

import inspect
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from app.api.routers.procurement import router

pytestmark = pytest.mark.integration


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def _headers(world: dict[str, Any], if_match: str | None = None) -> dict[str, str]:
    headers = dict(world["headers"])
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


def _assert_error(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    payload = response.json()
    assert payload["code"] == code, payload
    assert payload["status"] == status, payload
    return payload


async def _get(client: Any, world: dict[str, Any], path: str) -> Any:
    response = await client.get(path, headers=world["headers"])
    assert response.status_code == 200, response.text
    return response


async def _audit_count(db_session: Any, world: dict[str, Any], resource_type: str, resource_id: Any) -> int:
    result = await db_session.execute(
        text(
            "SELECT count(*) FROM platform.audit_event "
            "WHERE tenant_id = :tenant AND resource_type = :rt AND resource_id = :rid"
        ),
        {"tenant": world["tenant_id"], "rt": resource_type, "rid": str(resource_id)},
    )
    return int(result.scalar_one())


async def _outbox_count(db_session: Any, world: dict[str, Any]) -> int:
    result = await db_session.execute(
        text("SELECT count(*) FROM platform.outbox_event WHERE tenant_id = :tenant"),
        {"tenant": world["tenant_id"]},
    )
    return int(result.scalar_one())


async def _side_effects(db_session: Any, world: dict[str, Any], resource_type: str, resource_id: Any) -> tuple[int, int]:
    return (
        await _audit_count(db_session, world, resource_type, resource_id),
        await _outbox_count(db_session, world),
    )


async def _bill_match_row(db_session: Any, world: dict[str, Any], bill_id: str) -> dict[str, Any]:
    result = await db_session.execute(
        text(
            "SELECT match_status, version FROM procurement.vendor_bill_match "
            "WHERE tenant_id = :tenant AND vendor_bill_id = :bill"
        ),
        {"tenant": world["tenant_id"], "bill": uuid.UUID(bill_id)},
    )
    row = result.mappings().one()
    return {"match_status": row["match_status"], "version": int(row["version"])}


async def _stale_patch(
    client: Any,
    world: dict[str, Any],
    db_session: Any,
    *,
    path: str,
    body: dict[str, Any],
    if_match: str,
    resource_type: str,
    resource_id: Any,
    expected_version: int,
    current_version: int,
    label: str,
) -> None:
    before = await _side_effects(db_session, world, resource_type, resource_id)
    stale = await client.patch(path, json=body, headers=_headers(world, if_match))
    payload = _assert_error(stale, 412, "STALE_VERSION")
    assert payload["details"] == [
        {"resource": label, "expected_version": expected_version, "current_version": current_version}
    ]
    assert await _side_effects(db_session, world, resource_type, resource_id) == before


async def _create_vendor(client: Any, world: dict[str, Any], label: str = "V") -> str:
    number = _unique(label)
    response = await client.post(
        "/api/v1/vendors",
        json={"vendor_number": number, "name": f"Vendor {number}", "currency_code": "USD"},
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_category(client: Any, world: dict[str, Any]) -> str:
    code = _unique("CAT")
    response = await client.post(
        "/api/v1/vendor-categories",
        json={"code": code, "name": f"Category {code}"},
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_item_vendor(client: Any, world: dict[str, Any], vendor_id: Any) -> str:
    response = await client.post(
        "/api/v1/item-vendors",
        json={
            "item_id": str(world["item_id"]),
            "vendor_id": str(vendor_id),
            "lead_time_days": 1,
            "min_order_qty": "1",
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_contract(client: Any, world: dict[str, Any]) -> str:
    response = await client.post(
        "/api/v1/vendor-contracts",
        json={
            "vendor_id": str(world["vendor_id"]),
            "contract_number": _unique("CT"),
            "contract_type": "CONTRACT",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "currency_code": "USD",
            "terms": {"payment": "NET30"},
            "total_committed_amount": "1000",
            "items": [],
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_requisition(client: Any, world: dict[str, Any]) -> str:
    response = await client.post(
        "/api/v1/purchase-requisitions",
        json={
            "memo": "initial requisition",
            "currency_code": "USD",
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "description": "Initial line",
                    "qty": 2,
                    "estimated_unit_price": "5",
                }
            ],
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_po(client: Any, world: dict[str, Any]) -> str:
    response = await client.post(
        "/api/v1/purchase-orders",
        json={
            "vendor_id": str(world["vendor_id"]),
            "po_type": "STANDARD",
            "currency_code": "USD",
            "transaction_date": "2026-10-23",
            "ship_to_location_id": str(world["location_id"]),
            "memo": "initial po",
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "qty_ordered": 10,
                    "unit_price": "5",
                    "expected_receipt_date": "2026-11-01",
                }
            ],
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_receipt(client: Any, world: dict[str, Any]) -> str:
    response = await client.post(
        "/api/v1/item-receipts",
        json={
            "vendor_id": str(world["vendor_id"]),
            "receipt_type": "STANDALONE",
            "received_at": "2026-10-23T10:00:00Z",
            "location_id": str(world["location_id"]),
            "currency_code": "USD",
            "memo": "initial receipt",
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "qty_received": 2,
                    "unit_cost": "5",
                    "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]),
                    "details": [
                        {
                            "qty_received": 2,
                            "inventory_status_id": str(world["status_id"]),
                            "ownership": "OWNED",
                        }
                    ],
                }
            ],
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _create_bill(client: Any, world: dict[str, Any]) -> str:
    response = await client.post(
        "/api/v1/vendor-bills",
        json={
            "vendor_id": str(world["vendor_id"]),
            "vendor_bill_number": _unique("BILL"),
            "transaction_date": "2026-10-23",
            "currency_code": "USD",
            "memo": "initial bill",
            "lines": [{"description": "Consulting", "amount": "50"}],
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def test_vendor_patch_if_match_roundtrip_body_version_and_stale(client, world, db_session) -> None:
    target_id = world["vendor_id"]
    control_id = await _create_vendor(client, world, "VCTRL")
    detail = await _get(client, world, f"/api/v1/vendors/{target_id}")
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    control_before = (await _get(client, world, f"/api/v1/vendors/{control_id}")).json()

    renamed = f"Renamed Vendor {uuid.uuid4().hex[:8]}"
    patched = await client.patch(
        f"/api/v1/vendors/{target_id}",
        json={"name": renamed},
        headers=_headers(world, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == renamed
    assert patched.json()["version"] == 2
    refreshed = await _get(client, world, f"/api/v1/vendors/{target_id}")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'

    # Bare integer and weak quoted ETag forms are tolerated.
    bare = await client.patch(
        f"/api/v1/vendors/{target_id}", json={"payment_terms": "NET45"}, headers=_headers(world, "2")
    )
    assert bare.status_code == 200, bare.text
    assert bare.json()["version"] == 3 and bare.json()["payment_terms"] == "NET45"
    weak = await client.patch(
        f"/api/v1/vendors/{target_id}", json={"tax_id": "TAX-1"}, headers=_headers(world, 'W/"3"')
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 4

    for bad in ("not-a-version", "0", "*"):
        malformed = await client.patch(
            f"/api/v1/vendors/{target_id}", json={"payment_terms": "BAD"}, headers=_headers(world, bad)
        )
        payload = _assert_error(malformed, 422, "PRECONDITION_INVALID")
        assert payload["details"] == [{"field": "If-Match"}]
    mismatch = await client.patch(
        f"/api/v1/vendors/{target_id}",
        json={"payment_terms": "BAD", "version": 3},
        headers=_headers(world, "4"),
    )
    mismatch_payload = _assert_error(mismatch, 422, "PRECONDITION_INVALID")
    assert mismatch_payload["details"] == [{"field": "If-Match", "if_match": 4, "body_version": 3}]
    still = await _get(client, world, f"/api/v1/vendors/{target_id}")
    assert still.json()["version"] == 4 and still.json()["payment_terms"] == "NET45"

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/vendors/{target_id}",
        body={"payment_terms": "STALE"},
        if_match='"2"',
        resource_type="procurement.vendor",
        resource_id=target_id,
        expected_version=2,
        current_version=4,
        label="vendor",
    )
    after_stale = await _get(client, world, f"/api/v1/vendors/{target_id}")
    assert after_stale.json()["payment_terms"] == "NET45" and after_stale.json()["version"] == 4
    assert (await _get(client, world, f"/api/v1/vendors/{control_id}")).json() == control_before

    # Absent header keeps the legacy unconditional update.
    legacy = await client.patch(
        f"/api/v1/vendors/{target_id}", json={"payment_terms": "NET30"}, headers=_headers(world)
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 5

    # Body version stays a compatible precondition (matching succeeds, stale is 412).
    body_ok = await client.patch(
        f"/api/v1/vendors/{target_id}",
        json={"payment_terms": "NET60", "version": 5},
        headers=_headers(world),
    )
    assert body_ok.status_code == 200, body_ok.text
    assert body_ok.json()["version"] == 6 and body_ok.json()["payment_terms"] == "NET60"
    body_stale = await client.patch(
        f"/api/v1/vendors/{target_id}",
        json={"payment_terms": "STALE", "version": 5},
        headers=_headers(world),
    )
    stale_payload = _assert_error(body_stale, 412, "STALE_VERSION")
    assert stale_payload["details"] == [{"resource": "vendor", "expected_version": 5, "current_version": 6}]
    both = await client.patch(
        f"/api/v1/vendors/{target_id}",
        json={"payment_terms": "NET90", "version": 6},
        headers=_headers(world, '"6"'),
    )
    assert both.status_code == 200, both.text
    assert both.json()["version"] == 7 and both.json()["payment_terms"] == "NET90"


async def test_vendor_category_patch_if_match_list_version_and_stale(client, world, db_session) -> None:
    target_id = await _create_category(client, world)
    control_id = await _create_category(client, world)
    listed = await _get(client, world, "/api/v1/vendor-categories")
    assert "etag" not in listed.headers
    rows = {row["id"]: row for row in listed.json()["items"]}
    assert rows[target_id]["version"] == 1 and isinstance(rows[target_id]["version"], int)
    control_before = rows[control_id]

    patched = await client.patch(
        f"/api/v1/vendor-categories/{target_id}",
        json={"name": f"Renamed {uuid.uuid4().hex[:8]}"},
        headers=_headers(world, '"1"'),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["name"].startswith("Renamed ")

    malformed = await client.patch(
        f"/api/v1/vendor-categories/{target_id}",
        json={"name": "BAD"},
        headers=_headers(world, "not-a-version"),
    )
    _assert_error(malformed, 422, "PRECONDITION_INVALID")
    mismatch = await client.patch(
        f"/api/v1/vendor-categories/{target_id}",
        json={"name": "BAD", "version": 1},
        headers=_headers(world, "2"),
    )
    _assert_error(mismatch, 422, "PRECONDITION_INVALID")

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/vendor-categories/{target_id}",
        body={"name": "STALE"},
        if_match='"1"',
        resource_type="procurement.vendor_category",
        resource_id=target_id,
        expected_version=1,
        current_version=2,
        label="vendor category",
    )
    after = {row["id"]: row for row in (await _get(client, world, "/api/v1/vendor-categories")).json()["items"]}
    assert after[target_id]["version"] == 2 and after[target_id]["name"].startswith("Renamed ")
    assert after[control_id] == control_before

    legacy = await client.patch(
        f"/api/v1/vendor-categories/{target_id}",
        json={"is_inactive": True},
        headers=_headers(world),
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3 and legacy.json()["is_inactive"] is True


async def test_item_vendor_patch_if_match_list_version_and_stale(client, world, db_session) -> None:
    control_vendor_id = await _create_vendor(client, world, "IVCTRL")
    target_id = await _create_item_vendor(client, world, world["vendor_id"])
    control_id = await _create_item_vendor(client, world, control_vendor_id)
    listed = await _get(
        client, world, f"/api/v1/item-vendors?item_id={world['item_id']}&vendor_id={world['vendor_id']}"
    )
    assert "etag" not in listed.headers
    rows = {row["id"]: row for row in listed.json()["items"]}
    assert rows[target_id]["version"] == 1 and isinstance(rows[target_id]["version"], int)
    control_row = {row["id"]: row for row in (await _get(client, world, f"/api/v1/item-vendors?item_id={world['item_id']}&vendor_id={control_vendor_id}")).json()["items"]}[control_id]
    assert control_row["version"] == 1

    patched = await client.patch(
        f"/api/v1/item-vendors/{target_id}",
        json={"lead_time_days": 7},
        headers=_headers(world, '"1"'),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["lead_time_days"] == 7

    malformed = await client.patch(
        f"/api/v1/item-vendors/{target_id}",
        json={"lead_time_days": 1},
        headers=_headers(world, "bad"),
    )
    assert _assert_error(malformed, 422, "PRECONDITION_INVALID")["details"] == [{"field": "If-Match"}]

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/item-vendors/{target_id}",
        body={"lead_time_days": 99},
        if_match='"1"',
        resource_type="procurement.item_vendor",
        resource_id=target_id,
        expected_version=1,
        current_version=2,
        label="item vendor",
    )
    listed_after = await _get(
        client, world, f"/api/v1/item-vendors?item_id={world['item_id']}&limit=100"
    )
    view = {row["id"]: row for row in listed_after.json()["items"]}
    assert view[target_id]["version"] == 2 and view[target_id]["lead_time_days"] == 7
    assert view[control_id]["version"] == 1 and view[control_id]["lead_time_days"] == 1

    legacy = await client.patch(
        f"/api/v1/item-vendors/{target_id}",
        json={"min_order_qty": "5"},
        headers=_headers(world),
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3


async def test_contract_patch_if_match_etag_and_body_version(client, world, db_session) -> None:
    target_id = await _create_contract(client, world)
    control_id = await _create_contract(client, world)
    detail = await _get(client, world, f"/api/v1/vendor-contracts/{target_id}")
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    control_before = (await _get(client, world, f"/api/v1/vendor-contracts/{control_id}")).json()

    patched = await client.patch(
        f"/api/v1/vendor-contracts/{target_id}",
        json={
            "end_date": "2027-12-31",
            "terms": {"payment": "NET45"},
            "total_committed_amount": "1500",
        },
        headers=_headers(world, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["end_date"] == "2027-12-31"
    assert patched.json()["terms"] == {"payment": "NET45"}
    refreshed = await _get(client, world, f"/api/v1/vendor-contracts/{target_id}")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'

    malformed = await client.patch(
        f"/api/v1/vendor-contracts/{target_id}",
        json={"end_date": "2028-01-01"},
        headers=_headers(world, "not-a-version"),
    )
    _assert_error(malformed, 422, "PRECONDITION_INVALID")
    mismatch = await client.patch(
        f"/api/v1/vendor-contracts/{target_id}",
        json={"end_date": "2028-01-01", "version": 1},
        headers=_headers(world, "2"),
    )
    _assert_error(mismatch, 422, "PRECONDITION_INVALID")

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/vendor-contracts/{target_id}",
        body={"end_date": "2029-01-01", "terms": {"payment": "STALE"}},
        if_match='"1"',
        resource_type="procurement.vendor_contract",
        resource_id=target_id,
        expected_version=1,
        current_version=2,
        label="contract",
    )
    after_stale = await _get(client, world, f"/api/v1/vendor-contracts/{target_id}")
    assert after_stale.json()["version"] == 2
    assert after_stale.json()["terms"] == {"payment": "NET45"}
    assert (await _get(client, world, f"/api/v1/vendor-contracts/{control_id}")).json() == control_before

    legacy = await client.patch(
        f"/api/v1/vendor-contracts/{target_id}",
        json={"end_date": "2028-12-31"},
        headers=_headers(world),
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3
    body_ok = await client.patch(
        f"/api/v1/vendor-contracts/{target_id}",
        json={"total_committed_amount": "2000", "version": 3},
        headers=_headers(world),
    )
    assert body_ok.status_code == 200, body_ok.text
    assert body_ok.json()["version"] == 4
    body_stale = await client.patch(
        f"/api/v1/vendor-contracts/{target_id}",
        json={"total_committed_amount": "2000", "version": 3},
        headers=_headers(world),
    )
    assert _assert_error(body_stale, 412, "STALE_VERSION")["details"] == [
        {"resource": "contract", "expected_version": 3, "current_version": 4}
    ]


async def test_requisition_patch_if_match_etag_and_stale_line_guard(client, world, db_session) -> None:
    target_id = await _create_requisition(client, world)
    control_id = await _create_requisition(client, world)
    detail = await _get(client, world, f"/api/v1/purchase-requisitions/{target_id}")
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    control_before = (await _get(client, world, f"/api/v1/purchase-requisitions/{control_id}")).json()

    new_line = {
        "item_id": str(world["item_id"]),
        "description": "Updated line",
        "qty": 3,
        "estimated_unit_price": "6",
    }
    patched = await client.patch(
        f"/api/v1/purchase-requisitions/{target_id}",
        json={"memo": "updated memo", "lines": [new_line]},
        headers=_headers(world, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["memo"] == "updated memo"
    assert len(patched.json()["lines"]) == 1
    assert patched.json()["lines"][0]["description"] == "Updated line"
    assert patched.json()["estimated_total"] in {"18", "18.000000000000"}
    refreshed = await _get(client, world, f"/api/v1/purchase-requisitions/{target_id}")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'

    malformed = await client.patch(
        f"/api/v1/purchase-requisitions/{target_id}",
        json={"memo": "BAD"},
        headers=_headers(world, "not-a-version"),
    )
    _assert_error(malformed, 422, "PRECONDITION_INVALID")

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/purchase-requisitions/{target_id}",
        body={
            "memo": "STALE",
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "description": "Stale line",
                    "qty": 9,
                    "estimated_unit_price": "9",
                }
            ],
        },
        if_match='"1"',
        resource_type="procurement.purchase_requisition",
        resource_id=target_id,
        expected_version=1,
        current_version=2,
        label="purchase requisition",
    )
    after_stale = await _get(client, world, f"/api/v1/purchase-requisitions/{target_id}")
    assert after_stale.json()["version"] == 2
    assert after_stale.json()["memo"] == "updated memo"
    assert len(after_stale.json()["lines"]) == 1
    assert after_stale.json()["lines"][0]["description"] == "Updated line"
    assert after_stale.json()["estimated_total"] in {"18", "18.000000000000"}
    assert (await _get(client, world, f"/api/v1/purchase-requisitions/{control_id}")).json() == control_before

    legacy = await client.patch(
        f"/api/v1/purchase-requisitions/{target_id}",
        json={"department_ref": "OPS"},
        headers=_headers(world),
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3


async def test_purchase_order_patch_if_match_etag_and_body_version(client, world, db_session) -> None:
    target_id = await _create_po(client, world)
    control_id = await _create_po(client, world)
    detail = await _get(client, world, f"/api/v1/purchase-orders/{target_id}")
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    control_before = (await _get(client, world, f"/api/v1/purchase-orders/{control_id}")).json()

    patched = await client.patch(
        f"/api/v1/purchase-orders/{target_id}",
        json={"memo": "ifmatch po memo", "expected_receipt_date": "2026-12-01"},
        headers=_headers(world, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["memo"] == "ifmatch po memo"
    assert patched.json()["expected_receipt_date"] == "2026-12-01"
    refreshed = await _get(client, world, f"/api/v1/purchase-orders/{target_id}")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'

    malformed = await client.patch(
        f"/api/v1/purchase-orders/{target_id}",
        json={"memo": "BAD"},
        headers=_headers(world, "not-a-version"),
    )
    _assert_error(malformed, 422, "PRECONDITION_INVALID")
    mismatch = await client.patch(
        f"/api/v1/purchase-orders/{target_id}",
        json={"memo": "BAD", "version": 1},
        headers=_headers(world, "2"),
    )
    _assert_error(mismatch, 422, "PRECONDITION_INVALID")

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/purchase-orders/{target_id}",
        body={"memo": "STALE"},
        if_match='"1"',
        resource_type="procurement.purchase_order",
        resource_id=target_id,
        expected_version=1,
        current_version=2,
        label="purchase order",
    )
    after_stale = await _get(client, world, f"/api/v1/purchase-orders/{target_id}")
    assert after_stale.json()["version"] == 2 and after_stale.json()["memo"] == "ifmatch po memo"
    assert (await _get(client, world, f"/api/v1/purchase-orders/{control_id}")).json() == control_before

    legacy = await client.patch(
        f"/api/v1/purchase-orders/{target_id}",
        json={"memo": "legacy memo"},
        headers=_headers(world),
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3
    body_ok = await client.patch(
        f"/api/v1/purchase-orders/{target_id}",
        json={"memo": "body memo", "version": 3},
        headers=_headers(world),
    )
    assert body_ok.status_code == 200, body_ok.text
    assert body_ok.json()["version"] == 4 and body_ok.json()["memo"] == "body memo"
    body_stale = await client.patch(
        f"/api/v1/purchase-orders/{target_id}",
        json={"memo": "STALE", "version": 3},
        headers=_headers(world),
    )
    assert _assert_error(body_stale, 412, "STALE_VERSION")["details"] == [
        {"resource": "purchase order", "expected_version": 3, "current_version": 4}
    ]


async def test_item_receipt_patch_if_match_etag_and_body_version(client, world, db_session) -> None:
    target_id = await _create_receipt(client, world)
    control_id = await _create_receipt(client, world)
    detail = await _get(client, world, f"/api/v1/item-receipts/{target_id}")
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    control_before = (await _get(client, world, f"/api/v1/item-receipts/{control_id}")).json()

    patched = await client.patch(
        f"/api/v1/item-receipts/{target_id}",
        json={"memo": "ifmatch receipt memo"},
        headers=_headers(world, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["memo"] == "ifmatch receipt memo"
    refreshed = await _get(client, world, f"/api/v1/item-receipts/{target_id}")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'

    malformed = await client.patch(
        f"/api/v1/item-receipts/{target_id}",
        json={"memo": "BAD"},
        headers=_headers(world, "not-a-version"),
    )
    _assert_error(malformed, 422, "PRECONDITION_INVALID")

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/item-receipts/{target_id}",
        body={"memo": "STALE"},
        if_match='"1"',
        resource_type="procurement.item_receipt",
        resource_id=target_id,
        expected_version=1,
        current_version=2,
        label="item receipt",
    )
    after_stale = await _get(client, world, f"/api/v1/item-receipts/{target_id}")
    assert after_stale.json()["version"] == 2 and after_stale.json()["memo"] == "ifmatch receipt memo"
    assert (await _get(client, world, f"/api/v1/item-receipts/{control_id}")).json() == control_before

    legacy = await client.patch(
        f"/api/v1/item-receipts/{target_id}",
        json={"memo": "legacy receipt memo"},
        headers=_headers(world),
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3
    body_ok = await client.patch(
        f"/api/v1/item-receipts/{target_id}",
        json={"memo": "body receipt memo", "version": 3},
        headers=_headers(world),
    )
    assert body_ok.status_code == 200, body_ok.text
    assert body_ok.json()["version"] == 4 and body_ok.json()["memo"] == "body receipt memo"
    body_stale = await client.patch(
        f"/api/v1/item-receipts/{target_id}",
        json={"memo": "STALE", "version": 3},
        headers=_headers(world),
    )
    assert _assert_error(body_stale, 412, "STALE_VERSION")["details"] == [
        {"resource": "item receipt", "expected_version": 3, "current_version": 4}
    ]


async def test_vendor_bill_patch_if_match_etag_and_stale_match_guard(client, world, db_session) -> None:
    target_id = await _create_bill(client, world)
    control_id = await _create_bill(client, world)
    detail = await _get(client, world, f"/api/v1/vendor-bills/{target_id}")
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    assert detail.json()["match"]["match_status"] == "PENDING"
    assert await _bill_match_row(db_session, world, target_id) == {"match_status": "PENDING", "version": 1}
    control_before = (await _get(client, world, f"/api/v1/vendor-bills/{control_id}")).json()

    patched = await client.patch(
        f"/api/v1/vendor-bills/{target_id}",
        json={"memo": "ifmatch bill memo"},
        headers=_headers(world, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["memo"] == "ifmatch bill memo"
    assert await _bill_match_row(db_session, world, target_id) == {"match_status": "PENDING", "version": 2}
    refreshed = await _get(client, world, f"/api/v1/vendor-bills/{target_id}")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'

    # Force the match row out of PENDING so a stale edit would visibly reset it if it ran.
    await db_session.execute(
        text(
            "UPDATE procurement.vendor_bill_match SET match_status = 'EXCEPTION' "
            "WHERE tenant_id = :tenant AND vendor_bill_id = :bill"
        ),
        {"tenant": world["tenant_id"], "bill": uuid.UUID(target_id)},
    )

    await _stale_patch(
        client,
        world,
        db_session,
        path=f"/api/v1/vendor-bills/{target_id}",
        body={"memo": "STALE"},
        if_match='"1"',
        resource_type="procurement.vendor_bill",
        resource_id=target_id,
        expected_version=1,
        current_version=2,
        label="vendor bill",
    )
    after_stale = await _get(client, world, f"/api/v1/vendor-bills/{target_id}")
    assert after_stale.json()["version"] == 2 and after_stale.json()["memo"] == "ifmatch bill memo"
    assert after_stale.json()["match"]["match_status"] == "EXCEPTION"
    assert await _bill_match_row(db_session, world, target_id) == {"match_status": "EXCEPTION", "version": 2}
    assert (await _get(client, world, f"/api/v1/vendor-bills/{control_id}")).json() == control_before

    malformed = await client.patch(
        f"/api/v1/vendor-bills/{target_id}",
        json={"memo": "BAD"},
        headers=_headers(world, "not-a-version"),
    )
    _assert_error(malformed, 422, "PRECONDITION_INVALID")

    legacy = await client.patch(
        f"/api/v1/vendor-bills/{target_id}",
        json={"memo": "legacy bill memo"},
        headers=_headers(world),
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3
    assert legacy.json()["match"]["match_status"] == "PENDING"
    assert await _bill_match_row(db_session, world, target_id) == {"match_status": "PENDING", "version": 3}
    body_ok = await client.patch(
        f"/api/v1/vendor-bills/{target_id}",
        json={"memo": "body bill memo", "version": 3},
        headers=_headers(world),
    )
    assert body_ok.status_code == 200, body_ok.text
    assert body_ok.json()["version"] == 4
    body_stale = await client.patch(
        f"/api/v1/vendor-bills/{target_id}",
        json={"memo": "STALE", "version": 3},
        headers=_headers(world),
    )
    assert _assert_error(body_stale, 412, "STALE_VERSION")["details"] == [
        {"resource": "vendor bill", "expected_version": 3, "current_version": 4}
    ]


_PATCH_PAIRS: tuple[tuple[str, str], ...] = (
    ("/api/v1/vendors/{vendor_id}", "/api/v1/vendors/{id}"),
    ("/api/v1/vendor-categories/{category_id}", "/api/v1/vendor-categories/{id}"),
    ("/api/v1/item-vendors/{item_vendor_id}", "/api/v1/item-vendors/{id}"),
    ("/api/v1/vendor-contracts/{contract_id}", "/api/v1/vendor-contracts/{id}"),
    ("/api/v1/purchase-requisitions/{requisition_id}", "/api/v1/purchase-requisitions/{id}"),
    ("/api/v1/purchase-orders/{po_id}", "/api/v1/purchase-orders/{id}"),
    ("/api/v1/item-receipts/{receipt_id}", "/api/v1/item-receipts/{id}"),
    ("/api/v1/vendor-bills/{bill_id}", "/api/v1/vendor-bills/{id}"),
)


def _routes_for(method: str, path: str) -> list[Any]:
    return [
        route
        for route in router.routes
        if method in {str(item).upper() for item in (getattr(route, "methods", None) or set())}
        and getattr(route, "path", "") == path
    ]


def _probe_endpoint(sink: dict[str, Any]) -> Any:
    async def _probe(**kwargs: Any) -> dict[str, Any]:
        sink.update(kwargs)
        return {"ok": True}

    return _probe


def test_canonical_and_alias_patch_routes_declare_if_match() -> None:
    """Both the canonical and contract-spelled alias routes expose the same If-Match parameter.

    Concrete URLs are identical (``/api/v1/vendors/<uuid>``): the canonical route is registered
    first and serves requests, while the deprecated alias route shares the handler signature and
    ``_alias_endpoint`` forwards ``if_match`` unchanged. This test pins the surface for all 8 PATCH
    resources (canonical + alias); the HTTP tests above exercise the concrete URL contract spelling.
    """
    for canonical_path, alias_path in _PATCH_PAIRS:
        canonical_routes = _routes_for("PATCH", canonical_path)
        alias_routes = _routes_for("PATCH", alias_path)
        assert len(canonical_routes) == 1, canonical_path
        assert len(alias_routes) == 1, alias_path
        canonical, alias = canonical_routes[0], alias_routes[0]
        for route in (canonical, alias):
            header_aliases = [param.alias for param in route.dependant.header_params]
            assert header_aliases.count("If-Match") == 1, (route.path, header_aliases)
            assert "if_match" in inspect.signature(route.endpoint).parameters, route.path
        assert alias.deprecated is True, alias_path
        assert canonical.deprecated is not True, canonical_path


async def test_vendor_and_po_alias_route_handlers_forward_if_match(client, world) -> None:
    """Exercise alias endpoint wrappers for vendors and POs with canonical+alias route metadata."""
    from app.api.routers.procurement.router import _alias_endpoint

    for route_path, impl_param in (
        ("/api/v1/vendors/{vendor_id}", "vendor_id"),
        ("/api/v1/purchase-orders/{po_id}", "po_id"),
    ):
        canonical = _routes_for("PATCH", route_path)[0]
        forwarded: dict[str, Any] = {}
        _probe = _probe_endpoint(forwarded)
        probe_signature = inspect.signature(canonical.endpoint)
        _probe.__signature__ = probe_signature  # type: ignore[attr-defined]
        alias = _alias_endpoint(_probe, impl_param)
        response = await alias(**{"id": "row-1", "if_match": '"4"', "payload": {}})
        assert response == {"ok": True}
        assert forwarded[impl_param] == "row-1"
        assert forwarded["if_match"] == '"4"'

    # Concrete request URLs for both resource families accept the alias spelling with If-Match.
    vendor_id = str(world["vendor_id"])
    vendor_detail = await _get(client, world, f"/api/v1/vendors/{vendor_id}")
    alias_vendor_patch = await client.patch(
        f"/api/v1/vendors/{vendor_id}",
        json={"payment_terms": "NET20"},
        headers=_headers(world, vendor_detail.headers["etag"]),
    )
    assert alias_vendor_patch.status_code == 200, alias_vendor_patch.text
    assert alias_vendor_patch.json()["version"] == 2

    po_id = await _create_po(client, world)
    po_detail = await _get(client, world, f"/api/v1/purchase-orders/{po_id}")
    alias_po_patch = await client.patch(
        f"/api/v1/purchase-orders/{po_id}",
        json={"memo": "alias patch"},
        headers=_headers(world, po_detail.headers["etag"]),
    )
    assert alias_po_patch.status_code == 200, alias_po_patch.text
    assert alias_po_patch.json()["version"] == 2
    stale = await client.patch(
        f"/api/v1/purchase-orders/{po_id}",
        json={"memo": "stale alias patch"},
        headers=_headers(world, po_detail.headers["etag"]),
    )
    assert _assert_error(stale, 412, "STALE_VERSION")["details"] == [
        {"resource": "purchase order", "expected_version": 1, "current_version": 2}
    ]


async def test_sql_version_predicate_guard_rejects_stale_without_precheck(world, db_session) -> None:
    """The UPDATE ... AND version = :expected rowcount guard is authoritative on its own."""
    from app.modules.procurement.errors import StaleVersion

    service = world["service"]
    target_id = world["vendor_id"]
    before = await service.get_vendor(target_id)
    current = int(before["version"])
    audit_before, outbox_before = await _side_effects(db_session, world, "procurement.vendor", target_id)
    with pytest.raises(StaleVersion) as exc:
        await service._versioned_update(
            "vendor",
            target_id,
            "vendor",
            "payment_terms = :terms",
            {"terms": "PREDICATE_MISS"},
            expected_version=current + 5,
        )
    assert exc.value.code == "STALE_VERSION"
    assert exc.value.details == {
        "resource": "vendor",
        "expected_version": current + 5,
        "current_version": current,
    }
    after = await service.get_vendor(target_id)
    assert after["version"] == before["version"]
    assert after["payment_terms"] != "PREDICATE_MISS"
    assert await _side_effects(db_session, world, "procurement.vendor", target_id) == (audit_before, outbox_before)
