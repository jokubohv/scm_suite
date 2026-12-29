"""D-13 completeness: pure fail-closed data-scope policy + catalogue guards (no DB required).

The live-column behaviour is exercised in ``app/tests/integration/reporting/``; these tests pin the
static policy: which views can express which scope dimensions, that unexpressible scope types are
reported for denial, and that Revenue/Revenue Detail are implemented from the external revenue feed
(V-22/V-23) with scoped dimensions on V-11/V-12/V-15/V-16/V-18 (flat dims still fail closed on
V-15/V-16).
"""

from __future__ import annotations

import re
from datetime import date

from app.modules.reporting.catalogue import (
    DERIVED_REPORTS,
    ENDPOINTS,
    REPORT_ALIASES,
    REPORT_SLUGS,
    VIEWS_BY_NAME,
)
from app.modules.reporting.service import ReportingError, unenforceable_scope_types
from app.modules.reporting.summary import build_summary_sql

ALL_SCOPE_COLUMNS = ["location_id", "class_ref", "department_ref", "subsidiary_ref"]

#: D-13/0044: every reporting view now exposes a single ``location_id`` dimension (including the
#: revenue views and V-18's coalesced destination/source location); none stay location-less.
LOCATION_LESS_VIEWS: set[str] = set()
#: Views that expose the flat CLASS/DEPARTMENT/SUBSIDIARY line dimensions: V-01 plus the views that
#: carry the inventory posting line (V-11/V-12 via COGS lines, V-18 via the serial history line).
FLAT_DIMENSION_VIEWS = {
    "v_stock_ledger",
    "v_inventory_turnover_inputs",
    "v_inventory_profitability_inputs",
    "v_serial_history",
}
#: Views without line dimensions stay fail-closed for CLASS/DEPARTMENT/SUBSIDIARY.
FLAT_LESS_VIEWS = {"v_purchase_history", "v_manufacturing_workbench"}


def test_scope_types_are_enforceable_when_the_view_has_the_dimension_columns() -> None:
    for scope_type in ("LOCATION", "CLASS", "DEPARTMENT", "SUBSIDIARY"):
        assert unenforceable_scope_types(ALL_SCOPE_COLUMNS, {scope_type: ["x"]}) == []
    assert unenforceable_scope_types(ALL_SCOPE_COLUMNS, {
        "LOCATION": ["l1", "l2"], "CLASS": ["C"], "DEPARTMENT": ["D"], "SUBSIDIARY": ["S"],
    }) == []


def test_unexpressible_scope_types_are_reported_for_fail_closed_denial() -> None:
    # A view without any scope dimension: every present scope type is unenforceable.
    assert unenforceable_scope_types(["tenant_id", "item_id"], {"LOCATION": ["l1"]}) == ["LOCATION"]
    assert unenforceable_scope_types(["tenant_id", "item_id"], {
        "LOCATION": ["l1"], "CLASS": ["C"],
    }) == ["CLASS", "LOCATION"]
    # Location-bearing view without CLASS/DEPARTMENT/SUBSIDIARY: LOCATION is enforceable, the rest is not.
    assert unenforceable_scope_types(["location_id"], {"LOCATION": ["l1"]}) == []
    assert unenforceable_scope_types(["location_id"], {"LOCATION": ["l1"], "CLASS": ["C"]}) == ["CLASS"]
    assert unenforceable_scope_types(["location_id"], {
        "LOCATION": ["l1"], "CLASS": ["C"], "DEPARTMENT": ["D"], "SUBSIDIARY": ["S"],
    }) == ["CLASS", "DEPARTMENT", "SUBSIDIARY"]
    # No scope rows / empty values carry no restriction and never deny.
    assert unenforceable_scope_types([], {}) == []
    assert unenforceable_scope_types([], {"LOCATION": []}) == []
    assert unenforceable_scope_types(["location_id"], {"LOCATION": ["l1"], "CLASS": []}) == []


def test_unknown_scope_type_and_case_normalisation_fail_closed() -> None:
    # An unmapped scope type can never be applied, so it must be denied rather than skipped.
    assert unenforceable_scope_types(ALL_SCOPE_COLUMNS, {"PLANET": ["MARS"]}) == ["PLANET"]
    # Scope types are normalised to upper case before mapping (as the service does when reading rows).
    assert unenforceable_scope_types(["location_id"], {"location": ["l1"]}) == []
    assert unenforceable_scope_types([], {"location": ["l1"]}) == ["LOCATION"]


def test_v18_located_dimension_is_the_coalesced_destination_or_source_location() -> None:
    # D-13/0044: V-18 exposes ``location_id`` = COALESCE(to_location_id, from_location_id) as the
    # single enforceable location dimension (destination wins; receipts have no source location) and
    # keeps the from/to columns. A view with only from/to columns would still fail closed.
    v18 = VIEWS_BY_NAME["v_serial_history"]
    assert "COALESCE(h.to_location_id, h.from_location_id) AS location_id" in v18.sql
    assert "from_location_id" in v18.sql and "to_location_id" in v18.sql
    assert unenforceable_scope_types(["from_location_id", "to_location_id"], {"LOCATION": ["l1"]}) == [
        "LOCATION"
    ]


def test_view_specs_expose_the_expected_scope_dimensions() -> None:
    """Static guard from the view SQL: every view has a location dim; flat dims only on line views."""
    location_less: set[str] = set()
    flat_carriers: dict[str, set[str]] = {column: set() for column in ("class_ref", "department_ref", "subsidiary_ref")}
    for name, spec in VIEWS_BY_NAME.items():
        # ``location_id`` as its own identifier; ``from_location_id``/``to_location_id`` do not match.
        if not re.search(r"(?<![A-Za-z0-9_])location_id\b", spec.sql):
            location_less.add(name)
        for column in flat_carriers:
            if re.search(rf"(?<![A-Za-z0-9_]){column}\b", spec.sql):
                flat_carriers[column].add(name)
    assert location_less == LOCATION_LESS_VIEWS
    for column, carriers in flat_carriers.items():
        assert carriers == FLAT_DIMENSION_VIEWS, (column, carriers)
    # V-15/V-16 still cannot express CLASS/DEPARTMENT/SUBSIDIARY -> fail closed for those scopes.
    for view in FLAT_LESS_VIEWS:
        spec = VIEWS_BY_NAME[view]
        assert "location_id" in spec.sql, view
        for column in flat_carriers:
            assert column not in spec.sql, (view, column)
    # V-22/V-23 (Revenue) expose location_id and are plain security-invoker views.
    for view in ("v_revenue", "v_revenue_detail"):
        spec = VIEWS_BY_NAME[view]
        assert "location_id" in spec.sql and not spec.materialized
        assert "reporting.revenue_transaction" in spec.sql


def test_summary_sql_fails_closed_on_an_unmapped_scope_type() -> None:
    # All four mapped scope types are expressible over v_stock_ledger (location/class/dept/sub columns).
    sql, params = build_summary_sql(
        tenant_id="00000000-0000-0000-0000-000000000001", date_from=date(2026, 11, 1),
        date_to=date(2026, 11, 30),
        scope={"LOCATION": ["l1"], "CLASS": ["C"], "DEPARTMENT": ["D"], "SUBSIDIARY": ["S"]},
    )
    assert "scope_location" in params and "scope_class" in params
    assert "scope_department" in params and "scope_subsidiary" in params
    for kind in ("LOCATION", "CLASS", "DEPARTMENT", "SUBSIDIARY"):
        assert f"scope_{kind.lower()}" in sql
    # An unmapped scope type must never be silently skipped on the summary path.
    try:
        build_summary_sql(
            tenant_id="00000000-0000-0000-0000-000000000001", date_from=date(2026, 11, 1),
            date_to=date(2026, 11, 30), scope={"PLANET": ["MARS"]},
        )
    except ReportingError as exc:
        assert exc.code == "REPORT_SCOPE_UNENFORCEABLE" and exc.status_code == 403
        assert exc.details == {
            "view": "v_stock_ledger", "scope_types": ["PLANET"], "reason": "view_lacks_scope_dimension",
        }
    else:  # pragma: no cover
        raise AssertionError("unknown data-scope type was skipped on the summary query")


def test_revenue_reports_are_implemented_in_the_catalogue_and_routes() -> None:
    # D-13/0044: NetSuite Inventory Revenue / Revenue Detail are backed by the external revenue feed
    # (reporting.revenue_transaction) through V-22/V-23 and cost-view endpoints.
    assert REPORT_ALIASES["revenue"] == "v_revenue"
    assert REPORT_ALIASES["revenue-detail"] == "v_revenue_detail"
    assert {"v_revenue", "v_revenue_detail"} <= set(REPORT_SLUGS)
    assert {"revenue", "revenue-detail"} <= set(REPORT_SLUGS.values())
    assert any(spec.path == "/reports/revenue" for spec in ENDPOINTS)
    assert any(spec.path == "/reports/revenue-detail" for spec in ENDPOINTS)
    # Revenue is view-backed (not a derived computed report); the summary stays the only derived one.
    assert not any("revenue" in spec.path or "revenue" in spec.slug for spec in DERIVED_REPORTS)
    assert {spec.slug for spec in DERIVED_REPORTS} == {"stock-ledger-summary"}
    # Summary export + generic view export are the only export endpoints (no summary alias added).
    assert {spec.path for spec in ENDPOINTS if spec.export} == {
        "/reports/stock-ledger-summary/export", "/reports/{report}/export",
    }
    assert "stock-ledger-summary" not in REPORT_ALIASES
