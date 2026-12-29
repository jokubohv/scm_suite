"""D-13/0044 reporting completeness: external revenue feed, Revenue/Revenue Detail, profitability,
export settings and scoped dimensions. Runs on a disposable Postgres at head 0044.

Covers:
* the service-scope feed ``PUT /api/v1/internal/order-boundary/revenue-transactions`` (and the
  unprefixed canonical alias): replace/upsert semantics, defaults, validation (duplicate line,
  positive qty, non-negative amounts, uppercase currency, unknown item/location, other-tenant refs),
  atomic no-partial-write, idempotent replay/conflict and tenant RLS;
* V-22 ``/reports/revenue`` and V-23 ``/reports/revenue-detail`` routes, filters, typed rows,
  fields projection, cursor pagination, generic JSON/CSV export and data scopes;
* profitability V-12 ``revenue_base``/``gross_margin`` reflecting the feed after the in-transaction
  materialised-view refresh;
* ``reporting.export_max_rows`` / ``reporting.export_page_size`` settings: defaults, per-tenant
  overrides, 422 ``REPORT_LIMIT_EXCEEDED`` above the max and cursor continuation beyond 500 rows on
  both the generic and the summary export.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.api.deps import Principal, get_current_principal, get_db
from app.api.errors import install_error_handlers
from app.api.routers.platform import boundary as boundary_router
from app.api.routers.platform import internal as internal_router
from app.api.routers.reporting.router import router as reporting_router
from app.modules.inventory_ledger.service import LedgerService
from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world

pytestmark = pytest.mark.integration

READ_SCOPES = frozenset({"reporting.read", "reporting.cost.view", "reporting.export"})
FEED_SCOPES = READ_SCOPES | {"platform.internal"}
FEED_PATH = "/api/v1/internal/order-boundary/revenue-transactions"
CANONICAL_FEED_PATH = "/internal/order-boundary/revenue-transactions"


def _principal(*, tenant_id: str, app_user_id: str | None = None, scopes: frozenset[str] = FEED_SCOPES) -> Principal:
    return Principal(
        identity_id=str(UUID(int=1)), app_user_id=app_user_id, tenant_id=tenant_id, token_version=0,
        scopes=scopes,
    )


@asynccontextmanager
async def _client(
    db_session: Any, *, tenant_id: str, app_user_id: str | None = None,
    scopes: frozenset[str] = FEED_SCOPES, include_internal: bool = False,
) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(reporting_router)
    app.include_router(boundary_router.router)
    if include_internal:
        app.include_router(internal_router.router)
    principal = _principal(tenant_id=tenant_id, app_user_id=app_user_id, scopes=scopes)

    async def _get_db() -> AsyncIterator[Any]:
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture()
async def world(db_session):
    return await seed_world(db_session, code_prefix="RVD")


async def _new_item(db_session, tenant_id, label: str) -> tuple[uuid.UUID, str]:
    from app.modules.item_master.service import ItemMasterService

    item = await ItemMasterService(db_session, tenant_id).create_item({
        "item_number": f"RVD-{label}-{uuid.uuid4().hex[:8]}",
        "display_name": f"Revenue {label}",
        "item_type_code": "INVENTORY",
    })
    return uuid.UUID(str(item["id"])), str(item["item_number"])


async def _sql(db_session, statement: str, **params) -> None:
    await db_session.execute(text(statement), params)


def _row(item_id, location_id, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "transaction_number": "T-1",
        "line_number": 1,
        "transaction_date": "2026-11-05",
        "item_id": str(item_id),
        "location_id": str(location_id),
        "quantity_sold": "2",
        "sales_price": "10",
        "total_revenue": "20",
        "currency_code": "USD",
        "external_ref": "E-1",
    }
    row.update(overrides)
    return row


async def _put_feed(
    client: httpx.AsyncClient, rows: list[dict[str, Any]], *, key: str | None = None,
    replace: bool | None = None, path: str = FEED_PATH,
) -> httpx.Response:
    body: dict[str, Any] = {"rows": rows}
    if replace is not None:
        body["replace"] = replace
    headers = {"Idempotency-Key": key or uuid.uuid4().hex}
    return await client.put(path, json=body, headers=headers)


async def _feed_dataset(db_session, world) -> dict[str, Any]:
    """Two items / two locations / two months / two currencies, four revenue lines."""
    tenant = world["tenant_id"]
    item1, loc1 = world["item_id"], world["location_id"]
    item2, _item2_number = await _new_item(db_session, tenant, "B")
    loc2 = await _insert_location(db_session, tenant, code=f"RVD-L2-{uuid.uuid4().hex[:5]}")
    rows = [
        _row(item1, loc1, transaction_number="T-1", line_number=1, transaction_date="2026-11-05",
             quantity_sold="2", sales_price="10", total_revenue="20", currency_code="USD", external_ref="E-1"),
        _row(item1, loc1, transaction_number="T-1", line_number=2, transaction_date="2026-11-05",
             quantity_sold="1", sales_price="10", total_revenue="10", currency_code="USD", external_ref=None),
        _row(item1, loc2, transaction_number="T-2", line_number=1, transaction_date="2026-11-20",
             quantity_sold="4", sales_price="5", total_revenue="20", currency_code="EUR", external_ref="E-2"),
        _row(item2, loc1, transaction_number="T-3", line_number=1, transaction_date="2026-12-02",
             quantity_sold="3", sales_price="7", total_revenue="21", currency_code="USD", external_ref="E-3"),
    ]
    return {"tenant": tenant, "user": world["app_user_id"], "item1": item1, "item2": item2,
            "loc1": loc1, "loc2": loc2, "rows": rows}


# --------------------------------------------------------------------------- feed + routes + filters
async def test_revenue_feed_replace_aggregate_detail_filters_paging_and_export(
    db_session, world,
) -> None:
    facts = await _feed_dataset(db_session, world)
    item1, item2, loc1, loc2 = (str(facts[key]) for key in ("item1", "item2", "loc1", "loc2"))
    async with _client(db_session, tenant_id=str(facts["tenant"]), app_user_id=str(facts["user"])) as client:
        response = await _put_feed(client, facts["rows"])
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["row_count"] == 4 and body["submitted_row_count"] == 4
        assert Decimal(body["total_revenue"]) == Decimal("71")
        assert body["currencies"] == ["EUR", "USD"] and body["replace"] is True

        # --- V-22 aggregate: item/location/month/currency -----------------------------------
        revenue = await client.get("/api/v1/reports/revenue")
        assert revenue.status_code == 200, revenue.text
        rows = revenue.json()["items"]
        assert len(rows) == 3
        by_key = {(r["item_id"], r["location_id"], r["period_start"], r["currency_code"]): r for r in rows}
        r1 = by_key[(item1, loc1, "2026-11-01", "USD")]
        assert Decimal(r1["quantity_sold"]) == Decimal("3")
        assert Decimal(r1["total_revenue"]) == Decimal("30")
        assert r1["period_end"] == "2026-11-30" and r1["location_code"].startswith("RVD-WH-")
        assert r1["item_number"] == world["item_number"] and r1["item_name"] == "Ledger Item"
        r2 = by_key[(item1, loc2, "2026-11-01", "EUR")]
        assert Decimal(r2["quantity_sold"]) == Decimal("4") and Decimal(r2["total_revenue"]) == Decimal("20")
        r3 = by_key[(item2, loc1, "2026-12-01", "USD")]
        assert Decimal(r3["quantity_sold"]) == Decimal("3") and Decimal(r3["total_revenue"]) == Decimal("21")
        assert r3["period_end"] == "2026-12-31"

        # --- V-23 detail: one row per transaction line, ordered by transaction_number/line ---
        detail = await client.get("/api/v1/reports/revenue-detail")
        assert detail.status_code == 200, detail.text
        lines = detail.json()["items"]
        assert [(r["transaction_number"], r["line_number"]) for r in lines] == [
            ("T-1", 1), ("T-1", 2), ("T-2", 1), ("T-3", 1),
        ]
        assert lines[0]["transaction_date"] == "2026-11-05"
        assert lines[0]["quantity_sold"] == "2.000000000000"
        assert lines[0]["sales_price"] == "10.000000000000"
        assert lines[0]["total_revenue"] == "20.000000000000"
        assert lines[0]["currency_code"] == "USD" and lines[0]["external_ref"] == "E-1"
        assert lines[1]["external_ref"] is None
        assert lines[2]["currency_code"] == "EUR" and lines[2]["location_id"] == loc2
        assert lines[3]["item_id"] == item2 and lines[3]["item_number"].startswith("RVD-B-")

        # --- filters (V-22) -----------------------------------------------------------------
        assert {r["item_id"] for r in (await client.get(
            "/api/v1/reports/revenue", params={"item_id": item1})).json()["items"]} == {item1}
        assert {r["location_id"] for r in (await client.get(
            "/api/v1/reports/revenue", params={"location_id": loc2})).json()["items"]} == {loc2}
        dec = (await client.get("/api/v1/reports/revenue", params={
            "period_from": "2026-12-01", "period_to": "2026-12-31"})).json()["items"]
        assert [r["item_id"] for r in dec] == [item2]
        eur = (await client.get("/api/v1/reports/revenue", params={"currency_code": "EUR"})).json()["items"]
        assert len(eur) == 1 and eur[0]["total_revenue"] == "20.000000000000"
        assert (await client.get("/api/v1/reports/revenue", params={"item_id": item2, "location_id": loc2})).json()["items"] == []

        # --- filters (V-23): period bounds apply to transaction_date (not the month bucket) --
        t1 = (await client.get("/api/v1/reports/revenue-detail", params={"transaction_number": "T-1"})).json()["items"]
        assert [(r["transaction_number"], r["line_number"]) for r in t1] == [("T-1", 1), ("T-1", 2)]
        loc1_lines = (await client.get("/api/v1/reports/revenue-detail", params={"location_id": loc1})).json()["items"]
        assert [(r["transaction_number"], r["line_number"]) for r in loc1_lines] == [
            ("T-1", 1), ("T-1", 2), ("T-3", 1),
        ]
        mid_nov = (await client.get("/api/v1/reports/revenue-detail", params={
            "period_from": "2026-11-10", "period_to": "2026-11-30"})).json()["items"]
        assert [r["transaction_number"] for r in mid_nov] == ["T-2"]
        assert [r["transaction_number"] for r in (await client.get(
            "/api/v1/reports/revenue-detail", params={"currency_code": "EUR"})).json()["items"]] == ["T-2"]
        assert [r["line_number"] for r in (await client.get(
            "/api/v1/reports/revenue-detail", params={"item_id": item1, "location_id": loc2})).json()["items"]] == [1]

        # --- fields projection + cursor pagination ------------------------------------------
        projected = await client.get("/api/v1/reports/revenue-detail", params={
            "fields": "transaction_number,line_number,total_revenue", "limit": "2",
        })
        assert projected.status_code == 200, projected.text
        pbody = projected.json()
        assert len(pbody["items"]) == 2 and pbody["next_cursor"]
        assert all(set(r) == {"transaction_number", "line_number", "total_revenue"} for r in pbody["items"])
        second = await client.get("/api/v1/reports/revenue-detail", params={
            "fields": "transaction_number,line_number,total_revenue", "limit": "2",
            "cursor": pbody["next_cursor"],
        })
        assert second.status_code == 200, second.text
        assert second.json()["next_cursor"] is None
        combined = pbody["items"] + second.json()["items"]
        assert [(r["transaction_number"], r["line_number"]) for r in combined] == [
            ("T-1", 1), ("T-1", 2), ("T-2", 1), ("T-3", 1),
        ]

        # --- generic export (JSON/CSV) for both revenue reports -----------------------------
        export_json = await client.get("/api/v1/reports/revenue/export", params={"format": "json"})
        assert export_json.status_code == 200, export_json.text
        export_body = export_json.json()
        assert set(export_body) == {"items", "next_cursor", "freshness"}
        assert len(export_body["items"]) == 3 and export_body["next_cursor"] is None
        export_csv = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "csv"})
        assert export_csv.status_code == 200, export_csv.text
        csv_rows = list(csv.DictReader(io.StringIO(export_csv.text)))
        assert len(csv_rows) == 4
        assert [r["transaction_number"] for r in csv_rows] == ["T-1", "T-1", "T-2", "T-3"]
        assert list(csv_rows[0]) == [
            "tenant_id", "transaction_number", "line_number", "transaction_date", "item_id",
            "item_number", "item_name", "location_id", "location_code", "quantity_sold",
            "sales_price", "total_revenue", "currency_code", "external_ref",
        ]
        detail_export = await client.get("/api/v1/reports/revenue-detail/export", params={
            "format": "json", "fields": "transaction_number,line_number,total_revenue",
        })
        assert detail_export.status_code == 200, detail_export.text
        assert all(
            set(r) == {"transaction_number", "line_number", "total_revenue"}
            for r in detail_export.json()["items"]
        )
        bad = await client.get("/api/v1/reports/revenue", params={"not_a_filter": "x"})
        assert bad.status_code == 200  # unknown query params are ignored, as on every report route
        assert (await client.get("/api/v1/reports/revenue", params={"currency_code": "GBP"})).json()["items"] == []

        # --- replacing the tenant's rows is immediate on the plain revenue views -------------
        replaced = await _put_feed(client, [facts["rows"][0] | {"transaction_number": "T-9",
                                                               "total_revenue": "99", "quantity_sold": "9"}])
        assert replaced.status_code == 200, replaced.text
        rbody = replaced.json()
        assert rbody["row_count"] == 1 and Decimal(rbody["total_revenue"]) == Decimal("99")
        assert [r["transaction_number"] for r in (await client.get("/api/v1/reports/revenue-detail")).json()["items"]] == ["T-9"]
        assert len((await client.get("/api/v1/reports/revenue")).json()["items"]) == 1


# --------------------------------------------------------------------------- upsert / validation
async def test_revenue_feed_upsert_defaults_and_atomic_validation(db_session, world) -> None:
    tenant = str(world["tenant_id"])
    user = str(world["app_user_id"])
    item1, loc1 = world["item_id"], world["location_id"]
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        # Defaults: line_number=1, sales_price=0, currency_code='USD', external_ref=None.
        initial = await _put_feed(client, [{
            "transaction_number": "D-1",
            "transaction_date": "2026-11-05",
            "item_id": str(item1),
            "location_id": str(loc1),
            "quantity_sold": "3",
            "total_revenue": "12",
        }])
        assert initial.status_code == 200, initial.text
        assert initial.json()["currencies"] == ["USD"] and initial.json()["row_count"] == 1
        line = (await client.get("/api/v1/reports/revenue-detail")).json()["items"][0]
        assert line["line_number"] == 1 and line["currency_code"] == "USD"
        assert line["sales_price"] == "0.000000000000" and line["external_ref"] is None
        assert line["quantity_sold"] == "3.000000000000" and line["total_revenue"] == "12.000000000000"

        # Seed two lines, then upsert (replace=false): update one line untouched lines are kept.
        seeded = await _put_feed(client, [
            _row(item1, loc1, transaction_number="U-1", line_number=1, total_revenue="20", quantity_sold="2"),
            _row(item1, loc1, transaction_number="U-1", line_number=2, total_revenue="10", quantity_sold="1"),
        ])
        assert seeded.status_code == 200 and seeded.json()["row_count"] == 2
        upserted = await _put_feed(client, [
            _row(item1, loc1, transaction_number="U-1", line_number=1, total_revenue="25", quantity_sold="3"),
            _row(item1, loc1, transaction_number="U-2", line_number=1, total_revenue="7", quantity_sold="1"),
        ], replace=False)
        assert upserted.status_code == 200, upserted.text
        ubody = upserted.json()
        assert ubody["replace"] is False and ubody["row_count"] == 3
        assert Decimal(ubody["total_revenue"]) == Decimal("42")
        assert ubody["submitted_row_count"] == 2
        lines = (await client.get("/api/v1/reports/revenue-detail")).json()["items"]
        assert [(r["transaction_number"], r["line_number"], r["total_revenue"]) for r in lines] == [
            ("U-1", 1, "25.000000000000"), ("U-1", 2, "10.000000000000"), ("U-2", 1, "7.000000000000"),
        ]
        before = lines

        # Invalid rows: each is rejected 422 and leaves the tenant's rows untouched (no partial write).
        bad_cases: list[tuple[list[dict[str, Any]], str]] = [
            ([_row(item1, loc1, transaction_number="BAD-1"),
              _row(item1, loc1, transaction_number="BAD-1")], "REVENUE_VALIDATION_FAILED"),
            ([_row(item1, loc1, transaction_number="BAD-2", quantity_sold="0")], "REVENUE_VALIDATION_FAILED"),
            ([_row(item1, loc1, transaction_number="BAD-3", quantity_sold="-1")], "REVENUE_VALIDATION_FAILED"),
            ([_row(item1, loc1, transaction_number="BAD-4", sales_price="-0.01")], "REVENUE_VALIDATION_FAILED"),
            ([_row(item1, loc1, transaction_number="BAD-5", total_revenue="-1")], "REVENUE_VALIDATION_FAILED"),
            ([_row(item1, loc1, transaction_number="BAD-6", currency_code="usd")], "REVENUE_VALIDATION_FAILED"),
            ([_row(item1, loc1, transaction_number="BAD-7", currency_code="US")], "REVENUE_VALIDATION_FAILED"),
            ([_row(uuid.uuid4(), loc1, transaction_number="BAD-8")], "REVENUE_VALIDATION_FAILED"),
            ([_row(item1, uuid.uuid4(), transaction_number="BAD-9")], "REVENUE_VALIDATION_FAILED"),
            # A valid row in the same request must not be written when another row is invalid.
            ([_row(item1, loc1, transaction_number="GOOD-1"),
              _row(item1, loc1, transaction_number="GOOD-2", quantity_sold="-5")], "REVENUE_VALIDATION_FAILED"),
        ]
        for rows, expected_code in bad_cases:
            failed = await _put_feed(client, rows)
            assert failed.status_code == 422, (rows, failed.text)
            assert failed.json()["code"] == expected_code, (rows, failed.text)
        assert (await client.get("/api/v1/reports/revenue-detail")).json()["items"] == before
        assert (await client.get("/api/v1/reports/revenue", params={"item_id": item1})).json()["items"]

        # Pydantic-level validation (missing field / wrong type / extra field) is also 422.
        missing = await _put_feed(client, [{"transaction_number": "X", "transaction_date": "2026-11-05",
                                            "item_id": str(item1), "location_id": str(loc1),
                                            "quantity_sold": "1"}])
        assert missing.status_code == 422 and missing.json()["code"] == "VALIDATION_ERROR"
        extra = await _put_feed(client, [_row(item1, loc1, transaction_number="X", unknown_field=1)])
        assert extra.status_code == 422 and extra.json()["code"] == "VALIDATION_ERROR"
        wrong_type = await _put_feed(client, [{"rows": "not-a-list"}])
        assert wrong_type.status_code == 422 and wrong_type.json()["code"] == "VALIDATION_ERROR"

        # Empty replace clears the tenant's revenue rows atomically.
        cleared = await _put_feed(client, [])
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["row_count"] == 0 and cleared.json()["currencies"] == []
        assert Decimal(cleared.json()["total_revenue"]) == Decimal("0")
        assert (await client.get("/api/v1/reports/revenue-detail")).json()["items"] == []
        assert (await client.get("/api/v1/reports/revenue")).json()["items"] == []

    # A reference from another tenant is rejected even when the UUID exists in that other tenant.
    other = await seed_world(db_session, code_prefix="RVDX")
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        cross_item = await _put_feed(client, [_row(other["item_id"], loc1, transaction_number="X-1")])
        assert cross_item.status_code == 422 and cross_item.json()["code"] == "REVENUE_VALIDATION_FAILED"
        assert cross_item.json()["details"][0]["field"] == "item_id"
        assert (await client.get("/api/v1/reports/revenue-detail")).json()["items"] == []


# --------------------------------------------------------------------------- idempotency + alias
async def test_revenue_feed_idempotent_replay_conflict_and_canonical_alias(db_session, world) -> None:
    tenant, user = str(world["tenant_id"]), str(world["app_user_id"])
    item1, loc1 = world["item_id"], world["location_id"]
    rows = [_row(item1, loc1, transaction_number="I-1", total_revenue="20", quantity_sold="2")]
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        key = uuid.uuid4().hex
        first = await _put_feed(client, rows, key=key)
        assert first.status_code == 200, first.text
        replay = await _put_feed(client, rows, key=key)
        assert replay.status_code == 200, replay.text
        assert replay.json() == first.json()
        assert len((await client.get("/api/v1/reports/revenue-detail")).json()["items"]) == 1

        conflict = await _put_feed(client, rows, key=key, replace=False)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert len((await client.get("/api/v1/reports/revenue-detail")).json()["items"]) == 1

        # Missing Idempotency-Key -> 400 on the service-scope route (the shared test harness injects a
        # default key for /api/v1 writes; opt out for this request).
        missing = await client.put(FEED_PATH, json={"rows": rows},
                                   headers={"X-Test-Omit-Idempotency-Key": "1"})
        assert missing.status_code == 400, missing.text
        assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    async with _client(db_session, tenant_id=tenant, app_user_id=user,
                       scopes=READ_SCOPES) as read_only:
        denied = await _put_feed(read_only, rows)
        assert denied.status_code == 403 and denied.json()["code"] == "FORBIDDEN_SCOPE"

    # Un-prefixed canonical alias mirrors the /api/v1 route (same validation, replace, replay).
    async with _client(db_session, tenant_id=tenant, app_user_id=user, include_internal=True) as client:
        canonical_rows = [_row(item1, loc1, transaction_number="I-2", total_revenue="30", quantity_sold="3")]
        key2 = uuid.uuid4().hex
        alias_first = await _put_feed(client, canonical_rows, key=key2, path=CANONICAL_FEED_PATH)
        assert alias_first.status_code == 200, alias_first.text
        assert alias_first.json()["row_count"] == 1
        alias_replay = await _put_feed(client, canonical_rows, key=key2, path=CANONICAL_FEED_PATH)
        assert alias_replay.status_code == 200 and alias_replay.json() == alias_first.json()
        assert [r["transaction_number"] for r in (await client.get("/api/v1/reports/revenue-detail")).json()["items"]] == ["I-2"]
        alias_missing = await client.put(CANONICAL_FEED_PATH, json={"rows": canonical_rows})
        assert alias_missing.status_code == 400 and alias_missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"


# --------------------------------------------------------------------------- tenant isolation + RLS
async def _ensure_rls_role(db_session) -> None:
    # Serialize with the app-role integration test's pre-migration role creation (cluster-global).
    await db_session.execute(text("SELECT pg_advisory_xact_lock(hashtext('reporting_app_role_fixture'))"))
    await db_session.execute(text(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') "
        "THEN CREATE ROLE platform_app NOLOGIN; END IF; END $$;"
    ))
    for statement in (
        "GRANT USAGE ON SCHEMA reporting, item_master, traceability TO platform_app",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON reporting.revenue_transaction TO platform_app",
        "GRANT SELECT ON reporting.v_revenue, reporting.v_revenue_detail TO platform_app",
        "GRANT SELECT ON item_master.item, traceability.location TO platform_app",
    ):
        await db_session.execute(text(statement))


async def test_revenue_feed_tenant_isolation_and_rls(db_session, world) -> None:
    tenant_a, user_a = str(world["tenant_id"]), str(world["app_user_id"])
    other = await seed_world(db_session, code_prefix="RVDB")
    tenant_b = str(other["tenant_id"])

    async with _client(db_session, tenant_id=tenant_a, app_user_id=user_a) as client_a:
        fed_a = await _put_feed(client_a, [_row(world["item_id"], world["location_id"],
                                             transaction_number="TA-1", total_revenue="20", quantity_sold="2")])
        assert fed_a.status_code == 200, fed_a.text
    async with _client(db_session, tenant_id=tenant_b, app_user_id=str(other["app_user_id"])) as client_b:
        fed_b = await _put_feed(client_b, [_row(other["item_id"], other["location_id"],
                                             transaction_number="TB-1", total_revenue="35", quantity_sold="5")])
        assert fed_b.status_code == 200, fed_b.text
        assert [r["transaction_number"] for r in (await client_b.get("/api/v1/reports/revenue-detail")).json()["items"]] == ["TB-1"]

    async with _client(db_session, tenant_id=tenant_a, app_user_id=user_a) as client_a:
        a_lines = (await client_a.get("/api/v1/reports/revenue-detail")).json()["items"]
        assert [r["transaction_number"] for r in a_lines] == ["TA-1"]
        # Replacing tenant A's feed never touches tenant B.
        assert (await _put_feed(client_a, [])).status_code == 200
        assert (await client_a.get("/api/v1/reports/revenue-detail")).json()["items"] == []
        assert (await _put_feed(client_a, [_row(world["item_id"], world["location_id"],
                                               transaction_number="TA-2", total_revenue="11", quantity_sold="1")])).status_code == 200
    async with _client(db_session, tenant_id=tenant_b, app_user_id=str(other["app_user_id"])) as client_b:
        assert [r["transaction_number"] for r in (await client_b.get("/api/v1/reports/revenue-detail")).json()["items"]] == ["TB-1"]

    # RLS: the reporting table is tenant-isolated for the (non-owner, non-superuser) platform_app role.
    rls = await db_session.execute(text(
        "SELECT c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'reporting' AND c.relname = 'revenue_transaction'"
    ))
    assert rls.scalar_one() is True
    policies = await db_session.execute(text(
        "SELECT policyname FROM pg_policies WHERE schemaname = 'reporting' AND tablename = 'revenue_transaction'"
    ))
    assert {"tenant_isolation", "system_tenant_read"} <= {row[0] for row in policies.all()}

    await _ensure_rls_role(db_session)
    await db_session.execute(text("SET LOCAL ROLE platform_app"))
    try:
        await db_session.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": tenant_a})
        visible = await db_session.execute(text(
            "SELECT tenant_id::text, transaction_number FROM reporting.revenue_transaction ORDER BY transaction_number"
        ))
        rows = visible.all()
        assert [str(row[0]) for row in rows] == [tenant_a]
        assert [str(row[1]) for row in rows] == ["TA-2"]
        # security_invoker views apply the base-table RLS to the caller as well.
        view_rows = await db_session.execute(text(
            "SELECT tenant_id::text, transaction_number FROM reporting.v_revenue_detail"
        ))
        assert [str(row[0]) for row in view_rows.all()] == [tenant_a]
        agg = await db_session.execute(text("SELECT tenant_id::text FROM reporting.v_revenue"))
        assert [str(row[0]) for row in agg.all()] == [tenant_a]

        # WITH CHECK: a row for another tenant cannot be inserted under tenant A's context.
        with pytest.raises(DBAPIError) as rls_denied:
            async with db_session.begin_nested():
                await db_session.execute(text(
                    "INSERT INTO reporting.revenue_transaction "
                    "(id, tenant_id, transaction_number, line_number, transaction_date, item_id, location_id, "
                    " quantity_sold, sales_price, total_revenue, currency_code, created_at, updated_at, version) "
                    "VALUES (:id, CAST(:tenant AS uuid), 'EVIL-1', 1, '2026-11-05', CAST(:item AS uuid), "
                    " CAST(:loc AS uuid), 1, 1, 1, 'USD', now(), now(), 1)"
                ), {"id": uuid.uuid4(), "tenant": tenant_b, "item": str(world["item_id"]),
                    "loc": str(world["location_id"])})
        assert "row-level security" in str(rls_denied.value)
        # A row for the current tenant context is accepted.
        await db_session.execute(text(
            "INSERT INTO reporting.revenue_transaction "
            "(id, tenant_id, transaction_number, line_number, transaction_date, item_id, location_id, "
            " quantity_sold, sales_price, total_revenue, currency_code, created_at, updated_at, version) "
            "VALUES (:id, CAST(:tenant AS uuid), 'TA-3', 1, '2026-11-05', CAST(:item AS uuid), "
            " CAST(:loc AS uuid), 1, 1, 1, 'USD', now(), now(), 1)"
        ), {"id": uuid.uuid4(), "tenant": tenant_a, "item": str(world["item_id"]),
            "loc": str(world["location_id"])})

        await db_session.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": tenant_b})
        b_rows = await db_session.execute(text(
            "SELECT tenant_id::text, transaction_number FROM reporting.revenue_transaction ORDER BY transaction_number"
        ))
        assert [(str(row[0]), str(row[1])) for row in b_rows.all()] == [(tenant_b, "TB-1")]
    finally:
        await db_session.execute(text("RESET ROLE"))


# --------------------------------------------------------------------------- data scopes
async def _add_user_scope(db_session, world, scope_type: str, value: str) -> None:
    await _sql(
        db_session,
        "INSERT INTO platform.user_data_scope "
        "(id, tenant_id, user_id, role_id, scope_type, scope_value, include_descendants) "
        "VALUES (:id, :tenant, :user, NULL, :kind, :value, false)",
        id=uuid.uuid4(), tenant=str(world["tenant_id"]), user=world["app_user_id"], kind=scope_type, value=value,
    )


async def test_revenue_scopes_location_enforced_and_class_fail_closed(db_session, world) -> None:
    facts = await _feed_dataset(db_session, world)
    tenant, user = str(facts["tenant"]), str(facts["user"])
    loc1, loc2 = str(facts["loc1"]), str(facts["loc2"])
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        assert (await _put_feed(client, facts["rows"])).status_code == 200

    # LOCATION scope loc1: both revenue views and exports are filtered to loc1 (never cross-scope).
    await _add_user_scope(db_session, world, "LOCATION", loc1)
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        revenue = await client.get("/api/v1/reports/revenue")
        assert revenue.status_code == 200, revenue.text
        rows = revenue.json()["items"]
        assert {r["location_id"] for r in rows} == {loc1}
        assert len(rows) == 2  # item1@loc1 Nov + item2@loc1 Dec
        detail = await client.get("/api/v1/reports/revenue-detail")
        assert detail.status_code == 200, detail.text
        assert {r["location_id"] for r in detail.json()["items"]} == {loc1}
        assert len(detail.json()["items"]) == 3
        scoped_export = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json"})
        assert scoped_export.status_code == 200
        assert {r["location_id"] for r in scoped_export.json()["items"]} == {loc1}
        # Filter for an out-of-scope location intersects to nothing.
        other = await client.get("/api/v1/reports/revenue", params={"location_id": loc2})
        assert other.status_code == 200 and other.json()["items"] == []

    # CLASS/DEPARTMENT/SUBSIDIARY are not exposed by the revenue views -> fail closed (403).
    await _sql(db_session, "DELETE FROM platform.user_data_scope WHERE tenant_id = :t", t=facts["tenant"])
    await _add_user_scope(db_session, world, "CLASS", "CLASS-A")
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        for path in ("/api/v1/reports/revenue", "/api/v1/reports/revenue-detail"):
            denied = await client.get(path)
            assert denied.status_code == 403, (path, denied.text)
            assert denied.json()["code"] == "REPORT_SCOPE_UNENFORCEABLE"
            assert denied.json()["details"][0]["scope_types"] == ["CLASS"]
            assert denied.json()["details"][0]["view"] in {"v_revenue", "v_revenue_detail"}
        denied_export = await client.get("/api/v1/reports/revenue/export", params={"format": "json"})
        assert denied_export.status_code == 403
        assert denied_export.json()["code"] == "REPORT_SCOPE_UNENFORCEABLE"

    # Cost scope required on both revenue routes; read-only principal is denied.
    await _sql(db_session, "DELETE FROM platform.user_data_scope WHERE tenant_id = :t", t=facts["tenant"])
    async with _client(db_session, tenant_id=tenant, app_user_id=user,
                       scopes=frozenset({"reporting.read"})) as read_only:
        for path in ("/api/v1/reports/revenue", "/api/v1/reports/revenue-detail"):
            denied = await read_only.get(path)
            assert denied.status_code == 403 and denied.json()["code"] == "FORBIDDEN_SCOPE", path
    async with _client(db_session, tenant_id=tenant, app_user_id=user,
                       scopes=frozenset({"reporting.read", "reporting.cost.view"})) as cost_reader:
        assert (await cost_reader.get("/api/v1/reports/revenue")).status_code == 200
        assert (await cost_reader.get("/api/v1/reports/revenue-detail")).status_code == 200
        no_export = await cost_reader.get("/api/v1/reports/revenue/export")
        assert no_export.status_code == 403 and no_export.json()["code"] == "FORBIDDEN_SCOPE"


# --------------------------------------------------------------------------- profitability V-12
async def _seed_cost_rows(db_session, world) -> None:
    tenant, item, loc = world["tenant_id"], world["item_id"], world["location_id"]
    item_cost_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO costing.item_cost "
        "(id, tenant_id, item_id, location_id, costing_method, qty_on_hand, value_base, avg_cost, "
        " status, cost_provisional) "
        "VALUES (:id, :tenant, :item, :loc, 'AVERAGE', 4, 40, 10, 'CURRENT', false)",
        id=item_cost_id, tenant=tenant, item=item, loc=loc,
    )
    entry_sql = (
        "INSERT INTO costing.cost_ledger_entry "
        "(id, tenant_id, entry_seq, item_cost_id, movement_type, qty_delta, unit_cost, value_delta, "
        " costing_method, estimated, rounding_residual, effective_date) "
        "VALUES (:id, :tenant, :seq, :ic, :mt, :qty, :unit, :value, 'AVERAGE', false, false, :eff)"
    )
    await _sql(db_session, entry_sql, id=uuid.uuid4(), tenant=tenant, seq=1, ic=item_cost_id,
               mt="IN", qty=5, unit=10, value=50, eff=date(2026, 11, 5))
    await _sql(db_session, entry_sql, id=uuid.uuid4(), tenant=tenant, seq=2, ic=item_cost_id,
               mt="OUT", qty=-1, unit=10, value=-10, eff=date(2026, 11, 6))


async def test_profitability_uses_real_revenue_and_refreshes_on_feed(db_session, world) -> None:
    await _seed_cost_rows(db_session, world)
    from app.modules.reporting.refresh import refresh_materialized_views

    await refresh_materialized_views(db_session, concurrent=False)
    tenant, user = str(world["tenant_id"]), str(world["app_user_id"])
    item1, loc1 = world["item_id"], world["location_id"]
    loc2 = await _insert_location(db_session, tenant, code=f"RVD-P2-{uuid.uuid4().hex[:5]}")
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        before = (await client.get("/api/v1/reports/profitability")).json()["items"]
        assert len(before) == 1
        assert before[0]["revenue_base"] == "0.000000000000"
        assert Decimal(before[0]["cogs_base"]) == Decimal("10")
        assert before[0]["location_id"] == str(loc1)
        assert before[0]["category_id"] is None

        # Feed revenue for the COGS item/location/month + a revenue-only location (no COGS) row.
        fed = await _put_feed(client, [
            _row(item1, loc1, transaction_number="P-1", transaction_date="2026-11-10",
                 quantity_sold="3", sales_price="15", total_revenue="45"),
            _row(item1, loc2, transaction_number="P-2", transaction_date="2026-11-15",
                 quantity_sold="2", sales_price="10", total_revenue="20"),
        ])
        assert fed.status_code == 200, fed.text
        rows = (await client.get("/api/v1/reports/profitability")).json()["items"]
        assert len(rows) == 2
        by_loc = {r["location_id"]: r for r in rows}
        combined = by_loc[str(loc1)]
        assert combined["revenue_base"] == "45.000000000000"
        assert Decimal(combined["cogs_base"]) == Decimal("10")
        assert Decimal(combined["qty_delta"]) == Decimal("4")
        assert Decimal(combined["gross_margin"]) == Decimal("35")
        assert combined["period_start"] == "2026-11-01" and combined["period_end"] == "2026-11-30"
        assert combined["location_code"].startswith("RVD-WH-")
        rev_only = by_loc[str(loc2)]
        assert rev_only["revenue_base"] == "20.000000000000"
        assert Decimal(rev_only["cogs_base"]) == Decimal("0")
        assert Decimal(rev_only["gross_margin"]) == Decimal("20")
        assert rev_only["class_ref"] is None  # revenue rows carry no line dimensions
        # Cursor paging over the nullable class/line dimension order keys must not skip rows
        # (NULL-safe keyset comparison): page 1 + page 2 reconstruct both locations.
        first_profit = await client.get("/api/v1/reports/profitability", params={"limit": "1"})
        assert first_profit.status_code == 200, first_profit.text
        first_pbody = first_profit.json()
        assert len(first_pbody["items"]) == 1 and first_pbody["next_cursor"]
        second_profit = await client.get("/api/v1/reports/profitability", params={
            "limit": "1", "cursor": first_pbody["next_cursor"],
        })
        assert second_profit.status_code == 200, second_profit.text
        second_pbody = second_profit.json()
        assert len(second_pbody["items"]) == 1 and second_pbody["next_cursor"] is None
        assert {first_pbody["items"][0]["location_id"], second_pbody["items"][0]["location_id"]} == {
            str(loc1), str(loc2),
        }
        # location filter now works on profitability too.
        filtered = (await client.get("/api/v1/reports/profitability", params={"location_id": str(loc2)})).json()["items"]
        assert [r["location_id"] for r in filtered] == [str(loc2)]

        # Replacing the feed with no rows refreshes V-12 back to revenue 0 (COGS row remains).
        assert (await _put_feed(client, [])).status_code == 200
        rows = (await client.get("/api/v1/reports/profitability")).json()["items"]
        assert len(rows) == 1 and rows[0]["location_id"] == str(loc1)
        assert rows[0]["revenue_base"] == "0.000000000000"
        assert Decimal(rows[0]["gross_margin"]) == Decimal("-10")

        # Revenue-only feed without COGS still appears in profitability with cogs_base 0.
        assert (await _put_feed(client, [
            _row(item1, loc2, transaction_number="P-3", transaction_date="2026-12-05",
                 quantity_sold="1", sales_price="8", total_revenue="8"),
        ])).status_code == 200
        rows = (await client.get("/api/v1/reports/profitability")).json()["items"]
        dec = next(r for r in rows if r["period_start"] == "2026-12-01")
        assert dec["location_id"] == str(loc2) and dec["revenue_base"] == "8.000000000000"
        assert Decimal(dec["gross_margin"]) == Decimal("8")


# --------------------------------------------------------------------------- export settings
async def _set_export_settings(db_session, tenant_id, *, max_rows: int | None = None,
                               page_size: int | None = None) -> None:
    for key, value in (("export_max_rows", max_rows), ("export_page_size", page_size)):
        if value is None:
            continue
        await _sql(
            db_session,
            "INSERT INTO platform.tenant_setting "
            "(id, tenant_id, namespace, key, value, value_type, is_default, created_at, updated_at, version) "
            "VALUES (:id, :tenant, 'reporting', :key, CAST(:value AS jsonb), 'NUMBER', false, now(), now(), 1) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = EXCLUDED.value",
            id=uuid.uuid4(), tenant=str(tenant_id), key=key, value=str(int(value)),
        )


async def test_export_settings_defaults_limits_and_pagination_beyond_500(db_session, world) -> None:
    tenant, user = str(world["tenant_id"]), str(world["app_user_id"])
    item1, loc1 = world["item_id"], world["location_id"]
    # 505 revenue lines: proves the old 500-row export page ceiling is gone and continuation works.
    rows = [
        _row(item1, loc1, transaction_number=f"BULK-{i:04d}", line_number=1,
             transaction_date="2026-11-05", quantity_sold="1", sales_price="1", total_revenue="1")
        for i in range(505)
    ]
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        fed = await _put_feed(client, rows)
        assert fed.status_code == 200, fed.text
        assert fed.json()["row_count"] == 505

        # Defaults (no tenant setting rows): page size 10000, max 100000 -> all 505 rows in one page.
        full = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json"})
        assert full.status_code == 200, full.text
        assert len(full.json()["items"]) == 505
        assert full.json()["next_cursor"] is None
        assert "x-next-page-token" not in full.headers

        # Explicit limit up to export_max_rows is allowed, including > 500.
        big = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json", "limit": "600"})
        assert big.status_code == 200, big.text
        assert len(big.json()["items"]) == 505
        # Above export_max_rows (default 100000) -> 422 REPORT_LIMIT_EXCEEDED (never silently clamped).
        too_big = await client.get("/api/v1/reports/revenue-detail/export",
                                   params={"format": "json", "limit": "100001"})
        assert too_big.status_code == 422, too_big.text
        assert too_big.json()["code"] == "REPORT_LIMIT_EXCEEDED"
        assert too_big.json()["details"][0]["export_max_rows"] == 100000
        # Non-export reports keep their hard 500 ceiling.
        non_export = await client.get("/api/v1/reports/revenue-detail", params={"limit": "501"})
        assert non_export.status_code == 422 and non_export.json()["code"] == "VALIDATION_ERROR"

        # Per-tenant page size 300: default export page = 300, continuation covers the remaining 205.
        await _set_export_settings(db_session, world["tenant_id"], page_size=300)
        first = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json"})
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert len(first_body["items"]) == 300 and first_body["next_cursor"]
        assert first.headers.get("x-next-page-token") == first_body["next_cursor"]
        second = await client.get("/api/v1/reports/revenue-detail/export", params={
            "format": "json", "cursor": first_body["next_cursor"],
        })
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert len(second_body["items"]) == 205 and second_body["next_cursor"] is None
        assert "x-next-page-token" not in second.headers
        assert len({r["transaction_number"] for r in first_body["items"] + second_body["items"]}) == 505
        # CSV uses the same settings and continuation token.
        first_csv = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "csv"})
        assert first_csv.status_code == 200
        assert len(list(csv.DictReader(io.StringIO(first_csv.text)))) == 300
        assert first_csv.headers.get("x-next-page-token")

        # Tenant override caps (max 3, default page min(2, 3) = 2); limit above max -> 422.
        await _set_export_settings(db_session, world["tenant_id"], max_rows=3, page_size=2)
        default_small = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json"})
        assert default_small.status_code == 200, default_small.text
        assert len(default_small.json()["items"]) == 2 and default_small.json()["next_cursor"]
        at_max = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json", "limit": "3"})
        assert at_max.status_code == 200 and len(at_max.json()["items"]) == 3
        over = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json", "limit": "4"})
        assert over.status_code == 422 and over.json()["code"] == "REPORT_LIMIT_EXCEEDED"
        assert over.json()["details"][0] == {
            "limit": 4, "export_max_rows": 3,
        }
        zero = await client.get("/api/v1/reports/revenue-detail/export", params={"format": "json", "limit": "0"})
        assert zero.status_code == 422 and zero.json()["code"] == "VALIDATION_ERROR"


async def test_summary_export_applies_export_settings_and_continuation(db_session, world) -> None:
    tenant, user = str(world["tenant_id"]), str(world["app_user_id"])
    item, loc1, status = world["item_id"], world["location_id"], world["status_id"]
    loc2 = await _insert_location(db_session, tenant, code=f"RVD-S2-{uuid.uuid4().hex[:5]}")
    ledger = LedgerService(db_session, tenant)
    for key, location_id, qty, value in (("s1", loc1, "5", "50"), ("s2", loc2, "3", "30")):
        await ledger.post({
            "posting_type": "T-01", "transaction_date": "2026-11-02", "idempotency_key": f"rvd-sum-{key}",
            "movements": [{
                "item_id": str(item), "location_id": str(location_id),
                "inventory_status_id": str(status), "qty": qty, "value_base": value,
                "movement_type": "RECEIPT", "ownership": "OWNED", "qty_class": "ON_HAND",
            }],
        })
    base = {"date_from": "2026-11-01", "date_to": "2026-11-30"}
    await _set_export_settings(db_session, world["tenant_id"], max_rows=2, page_size=1)
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        # Default page = min(page_size, max_rows) = 1; cursor continuation returns the second row.
        first = await client.get("/api/v1/reports/stock-ledger-summary/export",
                                 params=base | {"format": "json"})
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert len(first_body["items"]) == 1 and first_body["next_cursor"]
        assert first.headers.get("x-next-page-token") == first_body["next_cursor"]
        second = await client.get("/api/v1/reports/stock-ledger-summary/export",
                                  params=base | {"format": "json", "cursor": first_body["next_cursor"]})
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert len(second_body["items"]) == 1 and second_body["next_cursor"] is None
        assert {first_body["items"][0]["location_id"], second_body["items"][0]["location_id"]} == {str(loc1), str(loc2)}
        # limit up to max_rows is allowed; above max_rows -> 422 REPORT_LIMIT_EXCEEDED.
        allowed = await client.get("/api/v1/reports/stock-ledger-summary/export",
                                   params=base | {"format": "json", "limit": "2"})
        assert allowed.status_code == 200 and len(allowed.json()["items"]) == 2
        over = await client.get("/api/v1/reports/stock-ledger-summary/export",
                                params=base | {"format": "json", "limit": "3"})
        assert over.status_code == 422 and over.json()["code"] == "REPORT_LIMIT_EXCEEDED"
        assert over.json()["details"][0]["export_max_rows"] == 2
        # CSV honours the same default page size and continuation header.
        first_csv = await client.get("/api/v1/reports/stock-ledger-summary/export",
                                     params=base | {"format": "csv"})
        assert first_csv.status_code == 200
        assert len(list(csv.DictReader(io.StringIO(first_csv.text)))) == 1
        assert first_csv.headers.get("x-next-page-token")
        # Non-export summary keeps the 500 ceiling.
        non_export = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"limit": "501"})
        assert non_export.status_code == 422 and non_export.json()["code"] == "VALIDATION_ERROR"


async def test_export_settings_unit_defaults_and_override_resolution(db_session, world) -> None:
    from app.core.settings import ALLOWED_NAMESPACES, SettingsService, declared_settings

    assert "reporting" in ALLOWED_NAMESPACES
    definitions = declared_settings()
    assert definitions[("reporting", "export_max_rows")].default == 100000
    assert definitions[("reporting", "export_page_size")].default == 10000
    service = SettingsService(db_session, cache_enabled=False)
    tenant = UUID(str(world["tenant_id"]))
    assert await service.get_value(tenant, "reporting", "export_max_rows") == 100000
    assert await service.get_value(tenant, "reporting", "export_page_size") == 10000
    await service.set_setting(tenant, "reporting", "export_max_rows", 1234)
    await service.set_setting(tenant, "reporting", "export_page_size", 500)
    assert await service.get_value(tenant, "reporting", "export_max_rows") == 1234
    assert await service.get_value(tenant, "reporting", "export_page_size") == 500
    # Validation: non-positive values are rejected.
    from app.core.settings import InvalidSettingValue

    with pytest.raises(InvalidSettingValue):
        await service.set_setting(tenant, "reporting", "export_max_rows", 0)
    with pytest.raises(InvalidSettingValue):
        await service.set_setting(tenant, "reporting", "export_page_size", -1)


# --------------------------------------------------------------------------- refresh failure semantics
async def test_revenue_feed_rolls_back_when_profitability_refresh_fails(
    db_session, world, monkeypatch,
) -> None:
    from app.modules.reporting.service import ReportingError

    tenant, user = str(world["tenant_id"]), str(world["app_user_id"])
    item1, loc1 = world["item_id"], world["location_id"]
    async with _client(db_session, tenant_id=tenant, app_user_id=user) as client:
        seeded = await _put_feed(client, [_row(item1, loc1, transaction_number="RB-1", total_revenue="20")])
        assert seeded.status_code == 200, seeded.text
        before = (await client.get("/api/v1/reports/revenue-detail")).json()["items"]
        assert [r["transaction_number"] for r in before] == ["RB-1"]

        async def _boom(_session: Any) -> bool:
            raise ReportingError(
                "REPORT_REFRESH_FAILED",
                "profitability refresh failed; revenue feed rolled back",
                status_code=500,
            )

        monkeypatch.setattr("app.modules.reporting.revenue.refresh_profitability_inputs", _boom)
        failed = await _put_feed(client, [_row(item1, loc1, transaction_number="RB-2", total_revenue="99")])
        assert failed.status_code == 500, failed.text
        assert failed.json()["code"] == "REPORT_REFRESH_FAILED"
        # The savepoint rolled back the delete+insert: the previous revenue rows remain and the feed
        # never reports success with a stale/unrefreshable V-12.
        after = (await client.get("/api/v1/reports/revenue-detail")).json()["items"]
        assert after == before
        assert (await client.get("/api/v1/reports/revenue")).json()["items"][0]["total_revenue"] == "20.000000000000"
