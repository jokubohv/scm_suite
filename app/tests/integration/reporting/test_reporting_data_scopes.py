"""D-13 remaining: role-level reporting data scopes and LOCATION ``include_descendants`` expansion.

Runs on a disposable Postgres at repo head. Seeded through the real ``LedgerService`` writer with a
four-location hierarchy (root -> child -> grandchild, plus an unrelated location) so every scope
variant is checked against the posting-line report, a second typed view report and the period
summary. Scope rows are real ``platform.user_data_scope`` / ``user_role`` rows (rolled back with the
test transaction).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.modules.inventory_ledger.service import LedgerService
from app.modules.reporting.catalogue import ENDPOINTS_BY_PATH, VIEWS_BY_NAME
from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world

pytestmark = pytest.mark.integration

PERIOD_FROM = "2026-11-01"
PERIOD_TO = "2026-11-30"


@pytest.fixture()
async def world(db_session):
    return await seed_world(db_session, code_prefix="SCPD")


async def _sql(db_session, statement: str, **params) -> None:
    await db_session.execute(text(statement), params)


async def _insert_location_child(db_session, tenant_id, *, code: str, parent_id) -> uuid.UUID:
    location_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO traceability.location "
        "(id, tenant_id, code, name, parent_id, location_type, is_bins_enabled, is_statuses_enabled, "
        " is_consignment_allowed, allow_commit_from_non_available, timezone, is_unallocated, is_inactive) "
        "VALUES (:id, :tenant, :code, :code, :parent, 'WAREHOUSE', false, false, false, false, 'UTC', false, false)",
        id=location_id, tenant=tenant_id, code=code, parent=parent_id,
    )
    return location_id


async def _seed_hierarchy(db_session, world) -> dict:
    tenant = world["tenant_id"]
    l1 = world["location_id"]  # root warehouse
    l2 = await _insert_location_child(db_session, tenant, code=f"SCPD-L2-{uuid.uuid4().hex[:5]}", parent_id=l1)
    l3 = await _insert_location_child(db_session, tenant, code=f"SCPD-L3-{uuid.uuid4().hex[:5]}", parent_id=l2)
    l4 = await _insert_location(db_session, tenant, code=f"SCPD-L4-{uuid.uuid4().hex[:5]}")  # unrelated
    ledger = LedgerService(db_session, tenant)
    specs = [
        ("l1", l1, "10", "100", "CLASS-A"),
        ("l2", l2, "4", "40", "CLASS-B"),
        ("l3", l3, "3", "30", "CLASS-A"),
        ("l4", l4, "2", "20", "CLASS-B"),
    ]
    for key, location_id, qty, value, class_ref in specs:
        await ledger.post({
            "posting_type": "T-01", "transaction_date": "2026-11-02",
            "idempotency_key": f"scpd-{key}",
            "movements": [{
                "item_id": str(world["item_id"]), "location_id": str(location_id),
                "inventory_status_id": str(world["status_id"]), "qty": qty, "value_base": value,
                "movement_type": "RECEIPT", "ownership": "OWNED", "qty_class": "ON_HAND",
                "class_ref": class_ref,
            }],
        })
    return {"tenant": tenant, "user": world["app_user_id"], "l1": l1, "l2": l2, "l3": l3, "l4": l4}


async def _clear_scopes(db_session, ctx) -> None:
    await _sql(db_session, "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant", tenant=ctx["tenant"])
    await _sql(db_session, "DELETE FROM platform.user_role WHERE tenant_id = :tenant", tenant=ctx["tenant"])


async def _create_role(db_session, ctx, code: str) -> uuid.UUID:
    role_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO platform.role (id, tenant_id, code, name) VALUES (:id, :tenant, :code, :code)",
        id=role_id, tenant=ctx["tenant"], code=code,
    )
    return role_id


async def _assign_role(db_session, ctx, role_id, *, effective_from: datetime, effective_to: datetime | None = None) -> None:
    await _sql(
        db_session,
        "DELETE FROM platform.user_role WHERE tenant_id = :tenant AND user_id = :user AND role_id = :role",
        tenant=ctx["tenant"], user=ctx["user"], role=role_id,
    )
    await _sql(
        db_session,
        "INSERT INTO platform.user_role (tenant_id, user_id, role_id, effective_from, effective_to) "
        "VALUES (:tenant, :user, :role, :effective_from, :effective_to)",
        tenant=ctx["tenant"], user=ctx["user"], role=role_id,
        effective_from=effective_from, effective_to=effective_to,
    )


async def _add_scope(
    db_session, ctx, scope_type: str, scope_value: str, *, include_descendants: bool = False,
    role_id: uuid.UUID | None = None,
) -> None:
    await _sql(
        db_session,
        "INSERT INTO platform.user_data_scope "
        "(id, tenant_id, user_id, role_id, scope_type, scope_value, include_descendants) "
        "VALUES (:id, :tenant, :user, :role, :kind, :value, :expand)",
        id=uuid.uuid4(), tenant=ctx["tenant"], user=None if role_id else ctx["user"], role=role_id,
        kind=scope_type, value=scope_value, expand=include_descendants,
    )


async def _visible(reporting_client_for, tenant_id: str, app_user_id: str, *, include_snapshot: bool = True) -> dict:
    """Location/class sets returned by the stock ledger, summary and (optionally) snapshot view.

    ``include_snapshot=False`` is used when the principal carries a CLASS/DEPARTMENT/SUBSIDIARY scope:
    V-05 has no flat-dimension column, so those views are now denied fail-closed (see below) instead
    of returning unfiltered rows; the denial itself is asserted by the caller.
    """
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=app_user_id) as client:
        ledger_resp = await client.get("/api/v1/reports/stock-ledger")
        assert ledger_resp.status_code == 200, ledger_resp.text
        summary_resp = await client.get(
            "/api/v1/reports/stock-ledger-summary", params={"date_from": PERIOD_FROM, "date_to": PERIOD_TO}
        )
        assert summary_resp.status_code == 200, summary_resp.text
        snapshot_resp = await client.get("/api/v1/reports/inventory-snapshot") if include_snapshot else None
    ledger = ledger_resp.json()["items"]
    summary = summary_resp.json()["items"]
    seen = {
        "ledger": ledger,
        "summary": summary,
        "ledger_locations": {row["location_id"] for row in ledger},
        "summary_locations": {row["location_id"] for row in summary},
        "ledger_classes": {row["class_ref"] for row in ledger},
        "summary_classes": {row["class_ref"] for row in summary},
        "snapshot": None,
        "snapshot_locations": None,
    }
    if snapshot_resp is not None:
        assert snapshot_resp.status_code == 200, snapshot_resp.text
        snapshot = snapshot_resp.json()["items"]
        seen["snapshot"] = snapshot
        seen["snapshot_locations"] = {row["location_id"] for row in snapshot}
    return seen


def _assert_all_views(seen: dict, expected_locations: set[str]) -> None:
    assert seen["ledger_locations"] == expected_locations
    assert seen["snapshot_locations"] == expected_locations
    assert seen["summary_locations"] == expected_locations
    assert len(seen["ledger"]) == len(expected_locations)
    assert len(seen["snapshot"]) == len(expected_locations)
    assert len(seen["summary"]) == len(expected_locations)


# --------------------------------------------------------------------------- role scope / hierarchy
async def test_role_level_location_scope_and_include_descendants(db_session, world, reporting_client_for) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    tenant_id, user = str(ctx["tenant"]), str(ctx["user"])
    l1, l2, l3, l4 = (str(ctx[key]) for key in ("l1", "l2", "l3", "l4"))
    all_locations = {l1, l2, l3, l4}

    # No scope rows at all: unrestricted (existing behaviour).
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, all_locations)
    assert seen["ledger_classes"] == {"CLASS-A", "CLASS-B"}

    role_id = await _create_role(db_session, ctx, f"SCPD_ROLE_{uuid.uuid4().hex[:6]}")
    now = datetime.now(UTC)
    await _assign_role(db_session, ctx, role_id, effective_from=now - timedelta(hours=1))

    # Role-level LOCATION scope with include_descendants=true: root + child + grandchild, not L4.
    # (The user has no user-level scope row; the role grant alone must restrict.)
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=True, role_id=role_id)
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, {l1, l2, l3})
    summary_by_location = {row["location_id"]: row for row in seen["summary"]}
    assert summary_by_location[l1]["receipts_qty"] == "10.000000000000"
    assert summary_by_location[l2]["receipts_qty"] == "4.000000000000"
    assert summary_by_location[l3]["receipts_qty"] == "3.000000000000"
    assert l4 not in summary_by_location

    # include_descendants=false: the exact root only.
    await _sql(
        db_session,
        "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant AND role_id = :role",
        tenant=ctx["tenant"], role=role_id,
    )
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=False, role_id=role_id)
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, {l1})

    # An expired role assignment does not grant its scopes (unrestricted again).
    await _sql(
        db_session,
        "UPDATE platform.user_role SET effective_to = :expired "
        "WHERE tenant_id = :tenant AND user_id = :user AND role_id = :role",
        expired=now - timedelta(hours=1), tenant=ctx["tenant"], user=ctx["user"], role=role_id,
    )
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, all_locations)

    # A future-dated role assignment is not effective yet either.
    await _assign_role(db_session, ctx, role_id, effective_from=now + timedelta(days=1))
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, all_locations)

    # Reactivate the role assignment (descendants scope still present): restricted again.
    await _assign_role(db_session, ctx, role_id, effective_from=now - timedelta(hours=1))
    await _sql(
        db_session,
        "UPDATE platform.user_data_scope SET include_descendants = true "
        "WHERE tenant_id = :tenant AND role_id = :role",
        tenant=ctx["tenant"], role=role_id,
    )
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, {l1, l2, l3})

    # User-level scope rows combine with role-level rows for the same dimension (union, ANY within
    # the dimension - the platform auth/membership resolution; no precedence override).
    await _add_scope(db_session, ctx, "LOCATION", l4, include_descendants=True)
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, all_locations)

    # User-level include_descendants alone (role-related rows removed, role assignment still active).
    await _clear_scopes(db_session, ctx)
    await _assign_role(db_session, ctx, role_id, effective_from=now - timedelta(hours=1))
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=True)
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, {l1, l2, l3})


async def test_bad_location_scope_values_fail_closed(db_session, world, reporting_client_for) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    tenant_id, user = str(ctx["tenant"]), str(ctx["user"])
    l4 = str(ctx["l4"])

    # Malformed scope value with include_descendants: kept verbatim -> matches nothing (not unrestricted).
    await _add_scope(db_session, ctx, "LOCATION", "not-a-uuid", include_descendants=True)
    seen = await _visible(reporting_client_for, tenant_id, user)
    assert seen["ledger"] == [] and seen["snapshot"] == [] and seen["summary"] == []

    # Valid but non-existent location id: also matches nothing (fail closed).
    await _sql(db_session, "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant", tenant=ctx["tenant"])
    await _add_scope(db_session, ctx, "LOCATION", str(uuid.uuid4()), include_descendants=True)
    seen = await _visible(reporting_client_for, tenant_id, user)
    assert seen["ledger"] == [] and seen["snapshot"] == [] and seen["summary"] == []

    # Invalid + valid value: only the valid location is visible (the bad value cannot widen access).
    await _sql(db_session, "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant", tenant=ctx["tenant"])
    await _add_scope(db_session, ctx, "LOCATION", "not-a-uuid", include_descendants=True)
    await _add_scope(db_session, ctx, "LOCATION", l4, include_descendants=True)
    seen = await _visible(reporting_client_for, tenant_id, user)
    _assert_all_views(seen, {l4})


# --------------------------------------------------------------------------- CLASS / flat dimensions
async def test_role_level_class_scope_is_exact_and_has_no_descendant_expansion(
    db_session, world, reporting_client_for,
) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    tenant_id, user = str(ctx["tenant"]), str(ctx["user"])
    l2, l4 = str(ctx["l2"]), str(ctx["l4"])
    role_id = await _create_role(db_session, ctx, f"SCPD_CLASS_{uuid.uuid4().hex[:6]}")
    await _assign_role(db_session, ctx, role_id, effective_from=datetime.now(UTC) - timedelta(hours=1))
    # CLASS is a flat text dimension: include_descendants=true cannot widen it; the exact value applies.
    await _add_scope(db_session, ctx, "CLASS", "CLASS-B", include_descendants=True, role_id=role_id)

    seen = await _visible(reporting_client_for, tenant_id, user, include_snapshot=False)
    assert seen["ledger_classes"] == {"CLASS-B"}
    assert seen["ledger_locations"] == {l2, l4}
    assert seen["summary_classes"] == {"CLASS-B"}
    assert seen["summary_locations"] == {l2, l4}
    assert {row["class_ref"] for row in seen["summary"]} == {"CLASS-B"}
    # V-05 has no CLASS column: a CLASS-scoped principal is denied fail-closed instead of receiving
    # unfiltered snapshot rows.
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        denied = await client.get("/api/v1/reports/inventory-snapshot")
        assert denied.status_code == 403, denied.text
        body = denied.json()
        assert body["code"] == "REPORT_SCOPE_UNENFORCEABLE"
        assert body["details"][0]["scope_types"] == ["CLASS"]
        assert body["details"][0]["view"] == "v_inventory_snapshot"

    # A second flat dimension restricts independently (AND across scope types).
    await _add_scope(db_session, ctx, "LOCATION", l2, include_descendants=False, role_id=role_id)
    seen = await _visible(reporting_client_for, tenant_id, user, include_snapshot=False)
    assert seen["ledger_locations"] == {l2}
    assert seen["summary_locations"] == {l2}
    assert seen["ledger_classes"] == {"CLASS-B"}
    # Snapshot still cannot be constrained by the CLASS component, even with LOCATION narrowed to L2.
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        still_denied = await client.get("/api/v1/reports/inventory-snapshot")
        assert still_denied.status_code == 403
        assert still_denied.json()["details"][0]["scope_types"] == ["CLASS"]
    # A LOCATION-only scope on the same role (CLASS row removed) does enforce on V-05.
    await _sql(
        db_session,
        "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant AND role_id = :role AND scope_type = 'CLASS'",
        tenant=ctx["tenant"], role=role_id,
    )
    seen = await _visible(reporting_client_for, tenant_id, user)
    assert seen["ledger_locations"] == {l2}
    assert seen["snapshot_locations"] == {l2}
    assert seen["summary_locations"] == {l2}

    # LOCATION + CLASS both apply (AND): CLASS-A outside the location scope yields nothing.
    await _add_scope(db_session, ctx, "CLASS", "CLASS-A", include_descendants=True, role_id=role_id)
    seen = await _visible(reporting_client_for, tenant_id, user, include_snapshot=False)
    # L2 is CLASS-B, so no row can satisfy LOCATION=L2 AND CLASS=CLASS-A.
    assert seen["ledger"] == [] and seen["summary"] == []


async def test_dimensions_absent_from_a_view_fail_closed(
    db_session, world, reporting_client_for,
) -> None:
    """A scope type is only enforceable where the view exposes its dimension; otherwise deny.

    D-13/0044: every reporting view now exposes ``location_id`` (V-11/V-12/V-15/V-16/V-18 included),
    so a LOCATION-scoped principal is filtered on all of them. The flat CLASS/DEPARTMENT/SUBSIDIARY
    line dimensions exist on V-01, V-11, V-12 and V-18; views without line dimensions (V-05 and the
    other base-table projections, including V-15/V-16) still fail closed with 403
    ``REPORT_SCOPE_UNENFORCEABLE`` for those scopes.
    """
    ctx = await _seed_hierarchy(db_session, world)
    tenant_id, user = str(ctx["tenant"]), str(ctx["user"])
    role_id = await _create_role(db_session, ctx, f"SCPD_GAP_{uuid.uuid4().hex[:6]}")
    await _assign_role(db_session, ctx, role_id, effective_from=datetime.now(UTC) - timedelta(hours=1))
    await _add_scope(db_session, ctx, "CLASS", "CLASS-A", include_descendants=True, role_id=role_id)

    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        ledger = (await client.get("/api/v1/reports/stock-ledger")).json()["items"]
        assert {row["class_ref"] for row in ledger} == {"CLASS-A"}
        # V-05 has no class_ref column: the CLASS scope cannot be applied, so the request is denied
        # rather than returning cross-class rows.
        snapshot = await client.get("/api/v1/reports/inventory-snapshot")
        assert snapshot.status_code == 403, snapshot.text
        assert snapshot.json()["code"] == "REPORT_SCOPE_UNENFORCEABLE"
        assert snapshot.json()["details"][0]["view"] == "v_inventory_snapshot"
        assert snapshot.json()["details"][0]["scope_types"] == ["CLASS"]
        # V-11/V-12/V-18 now expose line class_ref/department_ref/subsidiary_ref, so the CLASS scope
        # is enforceable there (200; no matching rows seeded in this fixture); V-15/V-16 have no
        # line dimensions and stay fail-closed for flat scopes.
        for path in ("/api/v1/reports/turnover", "/api/v1/reports/profitability",
                     "/api/v1/reports/serial-history"):
            allowed = await client.get(path)
            assert allowed.status_code == 200, (path, allowed.text)
            assert allowed.json()["items"] == []
        for path in ("/api/v1/reports/purchase-history", "/api/v1/reports/manufacturing-workbench"):
            denied = await client.get(path)
            assert denied.status_code == 403, (path, denied.text)
            assert denied.json()["code"] == "REPORT_SCOPE_UNENFORCEABLE"
            assert denied.json()["details"][0]["scope_types"] == ["CLASS"]

    # A LOCATION scope enforces on V-05 and on the five previously location-less views (all now
    # expose location_id; empty here because the fixture seeds no costing/procurement/MFG/serial rows).
    await _sql(db_session, "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant", tenant=ctx["tenant"])
    await _add_scope(db_session, ctx, "LOCATION", str(ctx["l4"]), role_id=role_id)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        snapshot = await client.get("/api/v1/reports/inventory-snapshot")
        assert snapshot.status_code == 200, snapshot.text
        assert {row["location_id"] for row in snapshot.json()["items"]} == {str(ctx["l4"])}
        for path in ("/api/v1/reports/turnover", "/api/v1/reports/profitability",
                     "/api/v1/reports/purchase-history", "/api/v1/reports/manufacturing-workbench",
                     "/api/v1/reports/serial-history"):
            allowed = await client.get(path)
            assert allowed.status_code == 200, (path, allowed.text)
            assert allowed.json()["items"] == []

    # Confirm which views carry which scope dimensions (the documented blocker list).
    endpoint_views = {
        spec.view_name for path, spec in ENDPOINTS_BY_PATH.items()
        if spec.view_name and path != "/reports/stock-ledger-summary"
    }
    assert endpoint_views == set(VIEWS_BY_NAME)
    col_rows = await db_session.execute(text(
        "SELECT c.relname, a.attname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid "
        "WHERE n.nspname = 'reporting' AND c.relkind IN ('v', 'm') AND a.attnum > 0 AND NOT a.attisdropped"
    ))
    view_columns: dict[str, set[str]] = {}
    for view_name, column in col_rows.all():
        view_columns.setdefault(str(view_name), set()).add(str(column))
    assert set(view_columns) == set(VIEWS_BY_NAME)
    # D-13/0044: every view now exposes location_id; flat line dimensions on V-01/V-11/V-12/V-18.
    missing_location = {name for name, columns in view_columns.items() if "location_id" not in columns}
    assert missing_location == set()
    for column in ("class_ref", "department_ref", "subsidiary_ref"):
        carriers = {name for name, columns in view_columns.items() if column in columns}
        assert carriers == {
            "v_stock_ledger", "v_inventory_turnover_inputs", "v_inventory_profitability_inputs",
            "v_serial_history",
        }, (column, carriers)
