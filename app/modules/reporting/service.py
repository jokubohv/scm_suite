"""FS-15 reporting query service: tenant/data-scope filtered, cursor-paged, read-only view queries."""

from __future__ import annotations

import base64
import csv
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.reporting.catalogue import (
    DERIVED_REPORTS,
    ENDPOINTS_BY_PATH,
    FILTER_COLUMN_OVERRIDES,
    FILTER_COLUMNS,
    FILTER_TYPES,
    REPORT_ALIASES,
    REPORT_SLUGS,
    VIEWS,
    VIEWS_BY_NAME,
    EndpointSpec,
)
from app.modules.reporting.views import ViewSpec

MAX_PAGE = 500
DEFAULT_PAGE = 100
#: FS-15 freshness budget for the materialised reporting views (seconds); plain views are live (0).
MATERIALIZED_MAX_STALENESS_SECONDS = 900
#: Run outcomes after which the previously refreshed snapshot remains served but freshness degrades.
_DEGRADED_RUN_STATUSES = frozenset({"FAILED", "CANCELLED"})
#: FS-15 §8 export defaults (used when a tenant has no ``reporting.export_*`` setting row).
DEFAULT_EXPORT_MAX_ROWS = 100000
DEFAULT_EXPORT_PAGE_SIZE = 10000
IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*$")
_SCOPE_TO_COLUMN = {"LOCATION": "location_id", "CLASS": "class_ref", "DEPARTMENT": "department_ref",
                    "SUBSIDIARY": "subsidiary_ref"}
_VIEW_SCHEMA_CACHE: dict[str, tuple[list[str], dict[str, str]]] = {}


class ReportingError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400,
                 details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = dict(details or {})


def json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    return value


def encode_cursor(values: Sequence[Any]) -> str:
    payload = json.dumps([json_safe(v) for v in values], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def decode_cursor(token: str | None, expected: int) -> list[Any] | None:
    if not token:
        return None
    try:
        padded = token + "=" * (-len(token) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (ValueError, json.JSONDecodeError) as exc:
        raise ReportingError("REPORT_CURSOR_INVALID", "invalid cursor", details={"cursor": token}) from exc
    if not isinstance(values, list) or len(values) != expected:
        raise ReportingError("REPORT_CURSOR_INVALID", "cursor does not match the report ordering",
                             details={"cursor": token})
    return values


def allowed_filters(spec: EndpointSpec | ViewSpec | str) -> tuple[str, ...]:
    if isinstance(spec, EndpointSpec):
        return spec.filters
    name = spec if isinstance(spec, str) else spec.name
    for endpoint in ENDPOINTS_BY_PATH.values():
        if endpoint.view_name == name:
            return endpoint.filters
    return tuple(name for name in FILTER_COLUMNS)


def _all_view_filters(view: str) -> set[str]:
    return {k for k, v in FILTER_COLUMNS.items() if v in _column_names(view)}


def _column_names(view: str) -> set[str]:
    if view in _VIEW_SCHEMA_CACHE:
        return set(_VIEW_SCHEMA_CACHE[view][0])
    return set()


def _validate_identifier(value: str) -> str:
    if not IDENTIFIER.match(value):
        raise ReportingError("REPORT_FILTER_INVALID", f"invalid filter column {value!r}")
    return value


def _cast(value: str, type_name: str) -> str:
    mapping = {"uuid": "uuid", "date": "date", "timestamptz": "timestamptz", "numeric": "numeric",
               "bool": "boolean", "text": "text"}
    return f"CAST(:{value} AS {mapping.get(type_name, 'text')})"


def unenforceable_scope_types(columns: Sequence[str], scope: Mapping[str, Sequence[str]]) -> list[str]:
    """Data-scope types present for the principal that the view's ``columns`` cannot express.

    Reporting is **fail-closed** for data scopes (D-13 residual): a principal whose effective data
    scope includes a dimension the requested report cannot constrain is denied (HTTP 403
    ``REPORT_SCOPE_UNENFORCEABLE``) instead of silently receiving unfiltered rows. A scope type with
    no column mapping (an unknown type) is treated the same way so it can never widen access. An
    empty value list carries no restriction and is ignored.
    """
    column_set = set(columns)
    present = {str(kind).upper() for kind, values in scope.items() if values}
    return sorted(kind for kind in present if _SCOPE_TO_COLUMN.get(kind) not in column_set)


@dataclass(slots=True)
class Page:
    items: list[dict[str, Any]]
    next_cursor: str | None
    freshness: dict[str, Any]
    total: int | None = None


@dataclass(slots=True)
class ExportPage:
    """One serialized export page plus the continuation cursor for the next request (D-13)."""

    body: str
    media_type: str
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class ExportLimits:
    """Resolved per-tenant export caps (``reporting.export_max_rows`` / ``export_page_size``)."""

    max_rows: int
    page_size: int


class ReportService:
    def __init__(self, session: AsyncSession, *, tenant_id: str, app_user_id: str | None = None) -> None:
        self.session = session
        self.tenant_id = tenant_id
        self.app_user_id = app_user_id

    # ------------------------------------------------------------------ schema helpers -----
    async def _view_schema(self, view: str) -> tuple[list[str], dict[str, str]]:
        if view in _VIEW_SCHEMA_CACHE:
            return _VIEW_SCHEMA_CACHE[view]
        rows = await self.session.execute(
            text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'reporting' AND table_name = :view ORDER BY ordinal_position"
            ),
            {"view": view},
        )
        columns = [(str(row[0]), str(row[1])) for row in rows.all()]
        if not columns:
            # Materialised views are not exposed by information_schema; read pg_attribute instead so
            # materialised read models (V-04/V-11/V-12/V-16/V-21) are queryable through the service.
            matview_rows = await self.session.execute(
                text(
                    "SELECT a.attname, format_type(a.atttypid, a.atttypmod) AS data_type "
                    "FROM pg_attribute a "
                    "JOIN pg_class c ON c.oid = a.attrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'reporting' AND c.relname = :view AND a.attnum > 0 AND NOT a.attisdropped "
                    "ORDER BY a.attnum"
                ),
                {"view": view},
            )
            columns = [(str(row[0]), str(row[1])) for row in matview_rows.all()]
        if not columns:
            raise ReportingError("REPORT_VIEW_UNAVAILABLE", f"reporting view {view!r} is not available",
                                 status_code=503)
        names = [name for name, _ in columns]
        types = {name: kind for name, kind in columns}
        _VIEW_SCHEMA_CACHE[view] = (names, types)
        return names, types

    async def _data_scope_columns(self) -> dict[str, list[str]]:
        """Effective report data-scope values for the acting membership.

        Applies ``platform.user_data_scope`` rows owned by the user **and** rows granted through the
        user's currently effective ``platform.user_role`` assignments (``effective_from <= now()``
        and not expired), mirroring the platform auth resolution. A missing scope row set means
        unrestricted, as before.

        ``include_descendants`` is honoured for ``LOCATION`` scopes: the value is expanded through
        the FS-03 location hierarchy (``LocationResolver.expand_location_scope``) so a parent
        warehouse scope also covers its child locations. ``CLASS`` / ``DEPARTMENT`` / ``SUBSIDIARY``
        are flat text line dimensions with no hierarchy in the repo, so their values stay exact even
        when the flag is set. Values that are not valid location ids (or do not resolve) are kept
        verbatim so a bad scope row still matches nothing and fails closed instead of widening access.
        """
        if not self.app_user_id:
            return {}
        rows = await self.session.execute(
            text(
                "SELECT scope_type, scope_value, include_descendants FROM platform.user_data_scope "
                "WHERE tenant_id = CAST(:tenant AS uuid) AND ("
                "  user_id = CAST(:user AS uuid) OR role_id IN ("
                "    SELECT role_id FROM platform.user_role "
                "    WHERE tenant_id = CAST(:tenant AS uuid) AND user_id = CAST(:user AS uuid) "
                "      AND effective_from <= now() AND (effective_to IS NULL OR effective_to > now())"
                "  )"
                ") ORDER BY scope_type, scope_value, include_descendants"
            ),
            {"tenant": self.tenant_id, "user": self.app_user_id},
        )
        raw = [(str(kind).upper(), str(value), bool(expand)) for kind, value, expand in rows.all()]
        if not raw:
            return {}
        out: dict[str, list[str]] = {}
        for scope_type, scope_value, include_descendants in raw:
            values = out.setdefault(scope_type, [])
            if scope_type == "LOCATION" and include_descendants:
                values.extend(await self._expand_location_scope(scope_value))
            else:
                values.append(scope_value)
        return {kind: list(dict.fromkeys(values)) for kind, values in out.items() if values}

    async def _expand_location_scope(self, scope_value: str) -> list[str]:
        """Expand one LOCATION scope value through the FS-03 hierarchy (fail closed on bad ids)."""
        raw = str(scope_value).strip()
        try:
            UUID(raw)
        except (ValueError, AttributeError, TypeError):
            return [str(scope_value)]
        from app.modules.traceability.resolver import LocationResolver

        expanded = await LocationResolver(self.session).expand_location_scope(
            self.tenant_id, [raw], include_descendants=True
        )
        # An unresolvable root keeps the raw value (matches nothing) rather than disappearing.
        return list(expanded) if expanded else [str(scope_value)]

    # ------------------------------------------------------------------ pagination ---------
    async def query(self, view: str, *, filters: Mapping[str, Any] | None = None, cursor: str | None = None,
                    limit: int = DEFAULT_PAGE, fields: str | Sequence[str] | None = None,
                    max_limit: int = MAX_PAGE) -> Page:
        """Query one read model with tenant/data-scope filters and keyset cursor pagination.

        ``max_limit`` is the page ceiling: ``MAX_PAGE`` (500) for ordinary report queries and the
        tenant's ``reporting.export_max_rows`` for export pages (the export routes resolve the limit).
        Ordering and cursor comparison are NULL-safe: every order column is compared as
        ``(col IS NULL, col)`` so a nullable dimension column (e.g. a cost entry location) never drops
        rows during cursor continuation (NULLs sort last, matching the default ASC NULLS LAST order).
        """
        spec = VIEWS_BY_NAME.get(view)
        if spec is None:
            raise ReportingError("REPORT_NOT_FOUND", f"unknown report view {view!r}", status_code=404)
        columns, types = await self._view_schema(view)
        allowed_fields = self._parse_fields(fields, columns)
        filter_sql, params = await self._filters(spec, filters or {}, columns, types)
        order = [part.strip() for part in spec.order_key.split(",")]
        order = [_validate_identifier(part) for part in order]
        if any(part not in columns for part in order):
            order = ["tenant_id"] if "tenant_id" in columns else []
        order_sql = ", ".join(f"({col} IS NULL), {col}" for col in order) if order else ""
        cursor_values = decode_cursor(cursor, len(order)) if cursor and order else None
        if cursor_values:
            left = ", ".join(f"({col} IS NULL), {col}" for col in order)
            right = ", ".join(
                f"(CAST(:cursor_{i} AS {_sql_type(types.get(col))}) IS NULL), "
                f"CAST(:cursor_{i} AS {_sql_type(types.get(col))})"
                for i, col in enumerate(order)
            )
            filter_sql.append(f"({left}) > ({right})")
            for i, value in enumerate(cursor_values):
                params[f"cursor_{i}"] = _coerce_cursor_value(value, _sql_type(types.get(order[i])))
        where = " AND ".join(s for s in filter_sql if s)
        # ``fields=`` projection must not drop the ordering columns: the continuation cursor is
        # built from them, so a projected page would otherwise continue with null keys. Select the
        # order columns alongside the projection and strip them from the returned items below.
        selected = list(dict.fromkeys([*allowed_fields, *order]))
        select = ", ".join(selected) if selected else "*"
        sql = f"SELECT {select} FROM reporting.{view}"
        if where:
            sql += " WHERE " + where
        if order_sql:
            sql += " ORDER BY " + order_sql
        page_limit = max(1, min(int(limit), max(1, int(max_limit))))
        sql += f" LIMIT {page_limit + 1}"
        result = await self.session.execute(text(sql), params)
        rows = [dict(row._mapping) for row in result.all()]
        next_cursor = None
        if len(rows) > page_limit:
            rows = rows[:page_limit]
            last = rows[-1]
            next_cursor = encode_cursor([last.get(col) for col in order])
        items = [{name: json_safe(row[name]) for name in allowed_fields} for row in rows]
        return Page(items=items, next_cursor=next_cursor, freshness=await self.get_freshness(view))

    async def _filters(self, spec: ViewSpec, filters: Mapping[str, Any], columns: list[str],
                       types: dict[str, str]) -> tuple[list[str], dict[str, Any]]:
        scope = await self._data_scope_columns()
        # Fail closed: any data-scope type the requested view cannot express (e.g. the LOCATION gap
        # that D-13/0044 closes for V-11/V-12/V-15/V-16/V-18, or CLASS/DEPARTMENT/SUBSIDIARY on views
        # without line dimensions, including V-15/V-16) must deny the request, never return
        # cross-scope rows unfiltered.
        unenforceable = unenforceable_scope_types(columns, scope)
        if unenforceable:
            raise ReportingError(
                "REPORT_SCOPE_UNENFORCEABLE",
                f"report {spec.name!r} cannot be constrained by "
                f"{'/'.join(unenforceable)} data scope; access denied",
                status_code=403,
                details={
                    "view": spec.name,
                    "scope_types": unenforceable,
                    "reason": "view_lacks_scope_dimension",
                },
            )
        filter_map = {**FILTER_COLUMNS, **FILTER_COLUMN_OVERRIDES.get(spec.name, {})}
        allowed = {name for name, column in filter_map.items() if column in columns}
        clauses: list[str] = ["tenant_id = CAST(:tenant AS uuid)"] if "tenant_id" in columns else []
        params: dict[str, Any] = {"tenant": self.tenant_id}
        for public, raw in filters.items():
            if raw is None or raw == "":
                continue
            if public not in allowed:
                raise ReportingError("REPORT_FILTER_NOT_ALLOWED", f"filter {public!r} is not allowed for {spec.name}",
                                     status_code=422, details={"filter": public})
            column = filter_map[public]
            kind = FILTER_TYPES.get(public, types.get(column, "text"))
            param = f"f_{public}"
            if public in {"date_from", "from", "required_by_from", "occurred_from", "layer_date_from",
                          "period_from", "bucket_from"}:
                clauses.append(f"{column} >= {_cast(param, kind)}")
            elif public in {"date_to", "to", "required_by_to", "occurred_to", "layer_date_to",
                            "period_to", "bucket_to", "expiry_before"}:
                clauses.append(f"{column} <= {_cast(param, kind)}")
            elif public == "include_estimated":
                clauses.append(f"estimated_negative = CAST({param} AS boolean)" if _is_true(raw) else "TRUE")
            elif public == "include_expired":
                clauses.append("TRUE" if _is_true(raw) else "(expiry_date IS NULL OR expiry_date >= CURRENT_DATE)")
            elif public == "shortage_only":
                clauses.append("shortage_qty > 0" if _is_true(raw) else "TRUE")
            elif public == "serial_number":
                clauses.append(f"serial_number = {_cast(param, kind)}")
            else:
                clauses.append(f"{column} = {_cast(param, kind)}")
            params[param] = _coerce_filter_value(public, kind, raw)
        for scope_type, values in scope.items():
            scope_col = _SCOPE_TO_COLUMN.get(scope_type)
            if scope_col and scope_col in columns and values:
                param = f"scope_{scope_type.lower()}"
                # Data-scope values are stored as text; LOCATION targets a uuid column, so cast the
                # column (no-op for the text class/department/subsidiary columns). Without this the
                # comparison raises "operator does not exist: uuid = text" for location scopes.
                clauses.append(f"CAST({scope_col} AS text) = ANY(CAST(:{param} AS text[]))")
                params[param] = values
        return clauses, params

    def _parse_fields(self, fields: str | Sequence[str] | None, columns: list[str]) -> list[str]:
        if not fields:
            return list(columns)
        names = [f.strip() for f in (fields.split(",") if isinstance(fields, str) else fields) if f.strip()]
        if not names:
            return list(columns)
        unknown = [name for name in names if name not in columns]
        if unknown:
            raise ReportingError("REPORT_FIELD_NOT_ALLOWED", "unknown or non-allow-listed field(s)",
                                 status_code=422, details={"fields": unknown, "allowed": columns})
        return names

    # ------------------------------------------------------------------ freshness ----------
    async def get_freshness(self, view: str) -> dict[str, Any]:
        """Return freshness metadata for one reporting view (FS-15 §5/§7, DM-RPT-02).

        ``last_refreshed_at`` is derived **only** from a SUCCEEDED ``reporting.refresh_views`` run's
        ``finished_at``; queued/running/failed/cancelled runs never masquerade as a refresh time.
        ``refresh_status`` reports the latest attempt (latest run by ``created_at DESC, id DESC``),
        so a newer retry reports ``QUEUED``/``RUNNING`` while the previous success remains served.
        ``degraded`` for materialised views uses the latest **finished** run outcome (ordered
        ``finished_at DESC, created_at DESC, id DESC``): true when there has been no successful
        refresh, when the latest finished run is FAILED/CANCELLED, or when the last successful
        refresh is older than :data:`MATERIALIZED_MAX_STALENESS_SECONDS` (the previous successful
        snapshot remains served). A fresh success followed by a newer unfinished retry keeps
        ``degraded=false``; a failed/cancelled latest finished run stays degraded even while a new
        retry is queued/running. Plain (non-materialised) views are always fresh
        (``degraded=false``, ``max_staleness_seconds=0``).
        """
        spec = VIEWS_BY_NAME.get(view)
        if spec is None:
            raise ReportingError("REPORT_NOT_FOUND", f"unknown report view {view!r}", status_code=404)
        max_staleness = MATERIALIZED_MAX_STALENESS_SECONDS if spec.materialized else 0
        last_refresh: Any = None
        last_refreshed_at: datetime | None = None
        status = "UNKNOWN"
        latest_finished_status: str | None = None
        try:
            result = await self.session.execute(
                text(
                    "SELECT "
                    "(SELECT r.status FROM platform.job_run r "
                    "JOIN platform.job_definition d ON d.tenant_id = r.tenant_id AND d.id = r.job_definition_id "
                    "WHERE r.tenant_id = CAST(:tenant AS uuid) AND d.name = 'reporting.refresh_views' "
                    "ORDER BY r.created_at DESC, r.id DESC LIMIT 1) AS latest_status, "
                    "(SELECT f.status FROM platform.job_run f "
                    "JOIN platform.job_definition fd ON fd.tenant_id = f.tenant_id AND fd.id = f.job_definition_id "
                    "WHERE f.tenant_id = CAST(:tenant AS uuid) AND fd.name = 'reporting.refresh_views' "
                    "AND f.finished_at IS NOT NULL "
                    "ORDER BY f.finished_at DESC, f.created_at DESC, f.id DESC LIMIT 1) AS latest_finished_status, "
                    "(SELECT max(s.finished_at) FROM platform.job_run s "
                    "JOIN platform.job_definition sd ON sd.tenant_id = s.tenant_id AND sd.id = s.job_definition_id "
                    "WHERE s.tenant_id = CAST(:tenant AS uuid) AND sd.name = 'reporting.refresh_views' "
                    "AND s.status = 'SUCCEEDED') AS last_success"
                ),
                {"tenant": self.tenant_id},
            )
            row = result.first()
            if row and row[0] is not None:
                status = str(row[0])
            if row and row[1] is not None:
                latest_finished_status = str(row[1])
            success_at = row[2] if row else None
            if success_at is not None:
                refreshed_at = (
                    success_at if isinstance(success_at, datetime) else datetime.fromisoformat(str(success_at))
                )
                if refreshed_at.tzinfo is None:
                    refreshed_at = refreshed_at.replace(tzinfo=UTC)
                last_refreshed_at = refreshed_at
                last_refresh = json_safe(success_at)
        except Exception:  # freshness is best-effort; a missing job history must not break reports
            status = "UNKNOWN"
            latest_finished_status = None
            last_refresh = None
            last_refreshed_at = None
        if not spec.materialized:
            degraded = False
        else:
            stale = last_refreshed_at is not None and (
                (datetime.now(UTC) - last_refreshed_at).total_seconds() > max_staleness
            )
            degraded = (
                last_refreshed_at is None
                or latest_finished_status in _DEGRADED_RUN_STATUSES
                or stale
            )
        return {
            "view_name": view,
            "materialized": spec.materialized,
            "last_refreshed_at": last_refresh,
            "refresh_status": status,
            "max_staleness_seconds": max_staleness,
            "degraded": degraded,
        }

    # ------------------------------------------------------------------ catalogue ----------
    async def catalogue(self) -> dict[str, Any]:
        items = []
        for spec in VIEWS:
            items.append({
                "view_name": spec.name, "view_number": spec.number, "slug": REPORT_SLUGS.get(spec.name),
                "purpose": spec.purpose, "materialized": spec.materialized, "cost_visible": spec.cost_visible,
                "order_key": spec.order_key, "freshness": await self.get_freshness(spec.name),
            })
        derived = [
            {
                "path": "/api/v1" + spec.path, "slug": spec.slug, "purpose": spec.purpose,
                "scope": spec.scope, "cost_visible": spec.scope == "reporting.cost.view",
                "filters": list(spec.filters), "required_filters": list(spec.required_filters),
                "exportable": spec.exportable, "export_path": spec.export_path,
            }
            for spec in DERIVED_REPORTS
        ]
        return {"contract": "reporting.readmodels", "version": "1.0.0", "items": items,
                "derived": derived, "total": len(items)}

    # ------------------------------------------------------------------ period summary -----
    async def stock_ledger_summary(self, *, date_from: Any, date_to: Any,
                                   filters: Mapping[str, Any] | None = None,
                                   cursor: str | None = None, limit: int = DEFAULT_PAGE,
                                   max_limit: int = MAX_PAGE) -> Any:
        """D-13 / P4-2 NetSuite-shaped Stock Ledger period summary over ``v_stock_ledger`` facts.

        Read-only: aggregates the tenant/data-scope filtered ON_HAND posting lines for the inclusive
        ``[date_from, date_to]`` period. Returns ``summary.SummaryPage`` (typed by the router's
        ``StockLedgerSummaryPage``). Cost-gated at the router by ``reporting.cost.view``.
        """
        from app.modules.reporting.summary import run_stock_ledger_summary

        scope = await self._data_scope_columns()
        return await run_stock_ledger_summary(
            self.session, tenant_id=self.tenant_id, date_from=date_from, date_to=date_to,
            filters=filters or {}, scope=scope, cursor=cursor, limit=limit,
            freshness=await self.get_freshness("v_stock_ledger"), max_limit=max_limit,
        )

    # ------------------------------------------------------------------ export -------------
    async def export_limits(self) -> ExportLimits:
        """Read the per-tenant ``reporting.export_max_rows`` / ``export_page_size`` settings.

        Resolved through the typed tenant settings chain (tenant row -> global/system row -> seed
        definition default -> FS-15 default 100000/10000), so no seed row is required and a tenant
        setting row stored in ``platform.tenant_setting`` overrides the defaults.
        """
        from app.core.settings import SettingsService

        settings = SettingsService(self.session, cache_enabled=False)
        tenant = UUID(str(self.tenant_id))
        max_rows = await settings.get_value(
            tenant, "reporting", "export_max_rows", default=DEFAULT_EXPORT_MAX_ROWS
        )
        page_size = await settings.get_value(
            tenant, "reporting", "export_page_size", default=DEFAULT_EXPORT_PAGE_SIZE
        )
        return ExportLimits(max_rows=max(1, int(max_rows)), page_size=max(1, int(page_size)))

    async def resolve_export_limit(self, limit: int | None) -> tuple[int, int]:
        """Resolve one export page size: ``(effective_limit, export_max_rows)``.

        With no explicit ``limit`` the default is ``min(export_page_size, export_max_rows)``. An
        explicit ``limit`` must be 1..``export_max_rows``; a larger request is rejected with HTTP 422
        ``REPORT_LIMIT_EXCEEDED`` instead of being silently clamped.
        """
        limits = await self.export_limits()
        if limit is None:
            return min(limits.page_size, limits.max_rows), limits.max_rows
        try:
            requested = int(limit)
        except (TypeError, ValueError) as exc:
            raise ReportingError(
                "REPORT_LIMIT_INVALID", "limit must be a positive integer", status_code=422,
                details={"limit": limit},
            ) from exc
        if requested < 1:
            raise ReportingError(
                "REPORT_LIMIT_INVALID", "limit must be >= 1", status_code=422, details={"limit": requested},
            )
        if requested > limits.max_rows:
            raise ReportingError(
                "REPORT_LIMIT_EXCEEDED",
                f"requested limit {requested} exceeds reporting.export_max_rows ({limits.max_rows})",
                status_code=422,
                details={"limit": requested, "export_max_rows": limits.max_rows},
            )
        return requested, limits.max_rows

    async def export_view_page(self, report_name: str, *, filters: Mapping[str, Any] | None = None,
                               cursor: str | None = None, limit: int | None = None, format: str = "json",
                               fields: str | None = None) -> ExportPage:
        """Build one export page (JSON or CSV) together with its continuation cursor.

        Uses the same single-page export semantics as the period-summary export (D-13): ``limit``
        bounds one page; the JSON envelope carries ``next_cursor``; a truncated CSV page has no
        in-body token; the empty result stays an empty CSV body. The router exposes
        ``next_cursor`` as the ``X-Next-Page-Token`` response header on both formats (absent on the
        final page), so CSV callers can continue with ``?cursor=<token>``.
        """
        view = REPORT_ALIASES.get(report_name)
        if view is None:
            raise ReportingError("REPORT_NOT_FOUND", f"unknown report {report_name!r}", status_code=404)
        effective_limit, max_rows = await self.resolve_export_limit(limit)
        page = await self.query(
            view, filters=filters, cursor=cursor, limit=effective_limit, fields=fields, max_limit=max_rows
        )
        if format == "csv":
            output = io.StringIO()
            rows = page.items
            if rows:
                writer = csv.DictWriter(output, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
            return ExportPage(body=output.getvalue(), media_type="text/csv", next_cursor=page.next_cursor)
        body = json.dumps({"items": page.items, "next_cursor": page.next_cursor, "freshness": page.freshness})
        return ExportPage(body=body, media_type="application/json", next_cursor=page.next_cursor)

    async def export_view(self, report_name: str, *, filters: Mapping[str, Any] | None = None,
                          cursor: str | None = None, limit: int | None = None,
                          format: str = "json", fields: str | None = None) -> tuple[str, str]:
        """Export one page; returns ``(body, media_type)`` (unchanged facade contract)."""
        result = await self.export_view_page(report_name, filters=filters, cursor=cursor, limit=limit,
                                             format=format, fields=fields)
        return result.body, result.media_type


def _is_true(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _coerce_filter_value(public: str, kind: str, raw: Any) -> Any:
    """Bind HTTP string filters with the Python type asyncpg expects for the ``CAST``.

    asyncpg rejects a ``str`` for a date/timestamptz/boolean bind parameter (``CAST(:p AS date)``
    raises ``invalid input ... ('str' object has no attribute 'toordinal')``), so date/timestamp
    filters are parsed here; UUID/text filters accept their string form. Bad date/timestamp input is
    a 422 reporting error rather than a raw DB error.
    """
    if kind == "date":
        try:
            return date.fromisoformat(str(raw).strip())
        except ValueError as exc:
            raise ReportingError(
                "REPORT_FILTER_INVALID", f"filter {public!r} must be an ISO date (YYYY-MM-DD)",
                status_code=422, details={"filter": public, "value": str(raw)},
            ) from exc
    if kind == "timestamptz":
        try:
            parsed = datetime.fromisoformat(str(raw).strip())
        except ValueError as exc:
            raise ReportingError(
                "REPORT_FILTER_INVALID", f"filter {public!r} must be an ISO-8601 timestamp",
                status_code=422, details={"filter": public, "value": str(raw)},
            ) from exc
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    if kind == "bool":
        return _is_true(raw)
    return raw


def _coerce_cursor_value(raw: Any, kind: str) -> Any:
    """Decode a JSON cursor component into the Python type asyncpg binds for the ``CAST``.

    Cursors are JSON (date/timestamp/numeric values come back as strings). uuid/text accept the
    string form; date/timestamp/integer/numeric order keys (e.g. V-04 ``layer_date``, V-18
    ``occurred_at``) need parsing or asyncpg rejects the bind just like a string date filter.
    """
    if raw is None:
        return None
    if kind == "date":
        try:
            return date.fromisoformat(str(raw))
        except ValueError as exc:
            raise ReportingError("REPORT_CURSOR_INVALID", "cursor does not match the report ordering",
                                 details={"cursor_value": str(raw)}) from exc
    if kind == "timestamptz":
        try:
            parsed = datetime.fromisoformat(str(raw))
        except ValueError as exc:
            raise ReportingError("REPORT_CURSOR_INVALID", "cursor does not match the report ordering",
                                 details={"cursor_value": str(raw)}) from exc
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    if kind in {"integer", "bigint"}:
        try:
            return int(raw)
        except (TypeError, ValueError) as exc:
            raise ReportingError("REPORT_CURSOR_INVALID", "cursor does not match the report ordering",
                                 details={"cursor_value": str(raw)}) from exc
    if kind == "numeric":
        try:
            return Decimal(str(raw))
        except Exception as exc:  # noqa: BLE001 - decimal parsing failure -> invalid cursor
            raise ReportingError("REPORT_CURSOR_INVALID", "cursor does not match the report ordering",
                                 details={"cursor_value": str(raw)}) from exc
    return raw


def _sql_type(kind: str | None) -> str:
    return {"uuid": "uuid", "date": "date", "timestamp with time zone": "timestamptz",
            "numeric": "numeric", "integer": "integer", "bigint": "bigint",
            "boolean": "boolean"}.get(kind or "", "text")


__all__ = ["ReportService", "ReportingError", "Page", "ExportPage", "ExportLimits", "decode_cursor",
           "encode_cursor", "json_safe", "allowed_filters", "unenforceable_scope_types", "MAX_PAGE",
           "DEFAULT_PAGE", "DEFAULT_EXPORT_MAX_ROWS", "DEFAULT_EXPORT_PAGE_SIZE"]
