# ruff: noqa: B008 - explicit Body(default=None) on the dynamic message-action handler.
"""FS-10 replenishment & planning API (`/api/v1`, catalogued scopes, tenant isolated, idempotent).

Thin transport over :class:`app.modules.replenishment.service.PlanningService`; planning never writes
ledger/cost tables (DM-PLAN-01/INV-20). The deploy-dark flag ``replenishment.planning.enabled`` gates
writes; reads remain audit-safe. Router registration is integrator-owned.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DbDep, PrincipalDep, require_scope
from app.api.routing import uuid_validated_route_class
from app.api.schemas.common import PROBLEM_RESPONSES
from app.api.schemas.replenishment import (
    AllocationExceptionPage,
    AllocationResultPage,
    AllocationRunOut,
    AllocationRunPage,
    AllocationStrategyOut,
    AllocationStrategyPage,
    AllocationStrategyRulePage,
    ApprovalIn,
    AtpProjectionOut,
    AtpQueryOut,
    AtpRebuildOut,
    BillOfDistributionLevelPage,
    BillOfDistributionOut,
    BillOfDistributionPage,
    CalculationApplyOut,
    CalculationLinePage,
    ConvertOrdersOut,
    DemandHistoryIngestOut,
    DemandHistoryPage,
    DemandPlanLineOut,
    DemandPlanLinePage,
    DemandPlanOut,
    DemandPlanPage,
    DistributionCategoryMembersOut,
    DistributionCategoryOut,
    DistributionCategoryPage,
    DrpNetworkMemberPage,
    DrpNetworkOut,
    DrpNetworkPage,
    DrpNetworkPatch,
    OrderItemPage,
    PlanningActionIn,
    PlanningActionMessageOut,
    PlanningActionMessagePage,
    PlanningPreferencesOut,
    PlanningRuleOut,
    PlanningRulePage,
    PlanningRulePatch,
    PlanningRuleScopePage,
    ReorderReminderPage,
    ReplenishmentCalculationOut,
    ReplenishmentCalculationPage,
    RuleScopesIn,
    SupplyPlanLinePage,
    SupplyPlanOut,
    SupplyPlanPage,
    SupplyPlanSuggestionOut,
    SupplyPlanSuggestionPage,
    TimeFenceOut,
    TimeFencePage,
    TimeFencePatch,
    WorkbenchOut,
)
from app.core.idempotency_store import IdempotencyStore, build_fingerprint
from app.modules.replenishment.engine import PlanningError
from app.modules.replenishment.service import PlanningService

#: BUG-048: UUID-valued query filters validated at the API boundary. Path params also cover the
#: allocation-strategies rules route whose safe ``_uuid`` error previously escaped without ``_raise``.
UUID_QUERY_PARAMS = frozenset({"item_id", "location_id", "network_id", "plan_id"})
router = APIRouter(
    prefix="/api/v1",
    responses=PROBLEM_RESPONSES,
    tags=["replenishment"],
    route_class=uuid_validated_route_class(UUID_QUERY_PARAMS),
)

READ = "replenishment.read"
WRITE = "replenishment.write"
RUN = "replenishment.run"
APPROVE = "replenishment.approve"
CONVERT = "replenishment.convert"
ADMIN = "replenishment.admin"

ROUTE_SCOPES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/planning-rules"): WRITE,
    ("GET", "/api/v1/planning-rules"): READ,
    ("PATCH", "/api/v1/planning-rules/{rule_id}"): WRITE,
    ("PUT", "/api/v1/planning-rules/{rule_id}/scopes"): WRITE,
    ("GET", "/api/v1/planning-rules/{rule_id}/scopes"): READ,
    ("POST", "/api/v1/time-fences"): WRITE,
    ("GET", "/api/v1/time-fences"): READ,
    ("PATCH", "/api/v1/time-fences/{fence_id}"): WRITE,
    ("DELETE", "/api/v1/time-fences/{fence_id}"): WRITE,
    ("GET", "/api/v1/demand-history"): READ,
    ("POST", "/api/v1/demand-history"): WRITE,
    ("POST", "/api/v1/demand-plans"): WRITE,
    ("GET", "/api/v1/demand-plans"): READ,
    ("GET", "/api/v1/demand-plans/{plan_id}"): READ,
    ("PATCH", "/api/v1/demand-plans/{plan_id}"): WRITE,
    ("POST", "/api/v1/demand-plans/{plan_id}/calculate"): RUN,
    ("GET", "/api/v1/demand-plans/{plan_id}/lines"): READ,
    ("PATCH", "/api/v1/demand-plans/{plan_id}/lines/{line_id}"): WRITE,
    ("POST", "/api/v1/demand-plans/{plan_id}/approve"): APPROVE,
    ("POST", "/api/v1/demand-plans/{plan_id}/archive"): WRITE,
    ("POST", "/api/v1/supply-plans"): WRITE,
    ("GET", "/api/v1/supply-plans"): READ,
    ("GET", "/api/v1/supply-plans/{plan_id}"): READ,
    ("POST", "/api/v1/supply-plans/{plan_id}/run"): RUN,
    ("POST", "/api/v1/supply-plans/{plan_id}/cancel"): WRITE,
    ("POST", "/api/v1/supply-plans/{plan_id}/approve"): APPROVE,
    ("GET", "/api/v1/supply-plans/{plan_id}/lines"): READ,
    ("GET", "/api/v1/supply-plans/{plan_id}/suggestions"): READ,
    ("POST", "/api/v1/supply-plans/{plan_id}/suggestions/{suggestion_id}/dismiss"): WRITE,
    ("POST", "/api/v1/supply-plans/{plan_id}/create-orders"): CONVERT,
    ("GET", "/api/v1/planning-action-messages"): READ,
    ("POST", "/api/v1/planning-action-messages/{message_id}/acknowledge"): WRITE,
    ("POST", "/api/v1/planning-action-messages/{message_id}/resolve"): WRITE,
    ("POST", "/api/v1/planning-action-messages/{message_id}/ignore"): WRITE,
    ("POST", "/api/v1/drp/networks"): WRITE,
    ("GET", "/api/v1/drp/networks"): READ,
    ("GET", "/api/v1/drp/networks/{network_id}"): READ,
    ("PATCH", "/api/v1/drp/networks/{network_id}"): WRITE,
    ("PUT", "/api/v1/drp/networks/{network_id}/members"): WRITE,
    ("GET", "/api/v1/drp/networks/{network_id}/members"): READ,
    ("POST", "/api/v1/bills-of-distribution"): WRITE,
    ("GET", "/api/v1/bills-of-distribution"): READ,
    ("GET", "/api/v1/bills-of-distribution/{bod_id}"): READ,
    ("PUT", "/api/v1/bills-of-distribution/{bod_id}/levels"): WRITE,
    ("GET", "/api/v1/bills-of-distribution/{bod_id}/levels"): READ,
    ("POST", "/api/v1/distribution-categories"): WRITE,
    ("GET", "/api/v1/distribution-categories"): READ,
    ("PUT", "/api/v1/distribution-categories/{category_id}/members"): WRITE,
    ("POST", "/api/v1/allocation-strategies"): WRITE,
    ("GET", "/api/v1/allocation-strategies"): READ,
    ("PATCH", "/api/v1/allocation-strategies/{strategy_id}"): WRITE,
    ("PUT", "/api/v1/allocation-strategies/{strategy_id}/rules"): WRITE,
    ("GET", "/api/v1/allocation-strategies/{strategy_id}/rules"): READ,
    ("POST", "/api/v1/allocation-runs"): RUN,
    ("GET", "/api/v1/allocation-runs"): READ,
    ("GET", "/api/v1/allocation-runs/{run_id}"): READ,
    ("GET", "/api/v1/allocation-runs/{run_id}/results"): READ,
    ("GET", "/api/v1/allocation-runs/{run_id}/exceptions"): READ,
    ("POST", "/api/v1/allocation-runs/{run_id}/cancel"): WRITE,
    ("POST", "/api/v1/replenishment-calculations"): RUN,
    ("GET", "/api/v1/replenishment-calculations"): READ,
    ("GET", "/api/v1/replenishment-calculations/{calculation_id}"): READ,
    ("GET", "/api/v1/replenishment-calculations/{calculation_id}/lines"): READ,
    ("POST", "/api/v1/replenishment-calculations/{calculation_id}/apply"): RUN,
    ("GET", "/api/v1/replenishment/order-items"): READ,
    ("GET", "/api/v1/replenishment/reorder-reminders"): READ,
    ("GET", "/api/v1/atp"): READ,
    ("GET", "/api/v1/atp/projection"): READ,
    ("POST", "/api/v1/atp/rebuild"): RUN,
    ("GET", "/api/v1/planning/preferences"): READ,
    ("PATCH", "/api/v1/planning/preferences"): ADMIN,
    ("GET", "/api/v1/planning/workbench"): READ,
    ("GET", "/api/v1/planning/signals"): READ,
}

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key")]
IfMatch = Annotated[str | None, Header(alias="If-Match")]


class PlanningRuleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    engine: str = "MRP"
    allowed_supply_types: list[str] = Field(default_factory=lambda: ["PURCHASE"])
    lot_sizing: str = "LOT_FOR_LOT"
    fixed_order_qty: str | None = None
    min_order_qty: str | None = None
    max_order_qty: str | None = None
    time_fence_days: int = Field(default=0, ge=0)
    params: dict[str, Any] = Field(default_factory=dict)
    scopes: list[dict[str, Any]] = Field(default_factory=list)


class TimeFenceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_type: str
    scope_id: str | None = None
    fence_days: int = Field(default=0, ge=0)
    behavior: str = "SLUSHED"
    demand_change_threshold: str | None = None


class DemandHistoryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rows: list[dict[str, Any]] = Field(min_length=1, max_length=5000)


class DemandPlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: str = "MOVING_AVERAGE"
    horizon_start: date
    horizon_end: date
    bucket_granularity: str = "WEEK"
    planning_rule_id: str | None = None
    scope: dict[str, Any] = Field(default_factory=dict)
    demand_change_threshold: str | None = None


class DemandPlanPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int | None = None
    method: str | None = None
    horizon_start: date | None = None
    horizon_end: date | None = None
    bucket_granularity: str | None = None
    scope: dict[str, Any] | None = None


class OverrideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    qty_manual_override: str
    reason: str | None = None
    version: int | None = None


class SupplyPlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    planning_rule_id: str | None = None
    horizon_start: date
    horizon_end: date
    scope: dict[str, Any] = Field(default_factory=dict)
    as_of: date | None = None
    bucket_granularity: str = "WEEK"
    run_key: str | None = None


class ConvertIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suggestion_ids: list[str] = Field(default_factory=list)
    dry_run: bool = False
    vendor_id: str | None = None


class NetworkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    status: str = "ACTIVE"
    effective_from: date | None = None
    effective_to: date | None = None
    notes: str | None = None
    members: list[dict[str, Any]] = Field(default_factory=list)


class MembersIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    members: list[dict[str, Any]] = Field(default_factory=list)


class BodCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    drp_network_id: str
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    version: int = 1
    status: str = "DRAFT"
    effective_from: date | None = None
    effective_to: date | None = None
    levels: list[dict[str, Any]] = Field(default_factory=list)


class LevelsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    levels: list[dict[str, Any]] = Field(default_factory=list)


class CategoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    items: list[str] = Field(default_factory=list)


class ItemsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[str] = Field(default_factory=list)


class StrategyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    method: str = "PRIORITY"
    priority: int = 100
    location_scope: dict[str, Any] = Field(default_factory=dict)
    include_assembly: bool = False
    include_kits: bool = False
    fefo_enabled: bool = False
    rules: list[dict[str, Any]] = Field(default_factory=list)


class StrategyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int | None = None
    name: str | None = None
    priority: int | None = None
    location_scope: dict[str, Any] | None = None
    include_assembly: bool | None = None
    include_kits: bool | None = None
    fefo_enabled: bool | None = None
    is_active: bool | None = None


class RulesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rules: list[dict[str, Any]] = Field(default_factory=list)


class AllocationRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allocation_strategy_id: str
    as_of_date: date | None = None
    filters: dict[str, Any] = Field(default_factory=dict)


class CalculationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    calculation_day: date | None = None
    scope: dict[str, Any] = Field(default_factory=dict)
    analysis_interval_days: int | None = Field(default=None, ge=1)
    seasonal_interval_days: int | None = Field(default=None, ge=1)


class ApplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_ids: list[str] = Field(default_factory=list)
    dry_run: bool = False


class AtpRebuildIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: dict[str, Any] = Field(default_factory=dict)
    as_of: date | None = None
    dry_run: bool = False
    method: str | None = None


class PreferencesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: dict[str, Any] = Field(default_factory=dict)
    version: int | None = None


def _precondition_invalid(message: str) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"code": "PRECONDITION_INVALID", "message": message, "details": []},
    )


def _parse_if_match(if_match: str | None) -> int | None:
    """Parse an optional ``If-Match`` header: positive int, ``"n"`` or ``W/"n"``."""
    if if_match is None:
        return None
    raw = if_match.strip()
    if raw[:2].upper() == "W/":
        raw = raw[2:].strip()
    if raw.startswith('"') or raw.endswith('"'):
        if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
            raise _precondition_invalid("If-Match must be a positive version or quoted ETag")
        raw = raw[1:-1]
    from app.core.etag import strip_etag_encoding_suffix

    raw = strip_etag_encoding_suffix(raw)
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise _precondition_invalid("If-Match must be a positive version or quoted ETag")
    return int(raw)


def _expected_version(if_match: str | None, body_version: int | None) -> int | None:
    """Resolve the optional precondition from the header and optional body ``version`` field."""
    header_version = _parse_if_match(if_match)
    if body_version is not None:
        if isinstance(body_version, bool) or body_version < 1:
            raise _precondition_invalid("version must be a positive integer")
        if header_version is not None and header_version != body_version:
            raise _precondition_invalid("If-Match header and body version disagree")
        return header_version if header_version is not None else body_version
    return header_version


def _raise(exc: Exception) -> NoReturn:
    if isinstance(exc, PlanningError):
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message, "details": exc.details}) from exc
    raise exc


def _service(db: AsyncSession, principal: PrincipalDep) -> PlanningService:
    return PlanningService(db, principal.tenant_id)


async def _idempotent(*, db: DbDep, principal: PrincipalDep, endpoint_id: str, key: str, method: str, path: str, body: Any, response: Response) -> tuple[IdempotencyStore, dict[str, Any] | None]:
    store = IdempotencyStore(db)
    fingerprint = build_fingerprint(method=method, path=path, tenant_id=principal.tenant_id, endpoint_id=endpoint_id, body=body)
    decision = await store.guard(tenant_id=principal.tenant_id, endpoint_id=endpoint_id, key=key, request_fingerprint_hash=fingerprint, actor_id=principal.identity_id)
    decision.raise_for_conflict()
    if decision.replay and decision.record is not None:
        response.status_code = int(decision.record.response_status or 200)
        return store, dict(decision.record.response_body or {})
    return store, None


async def _finish(store: IdempotencyStore, *, principal: PrincipalDep, endpoint_id: str, key: str, status: int, body: dict[str, Any], resource_id: Any = None) -> dict[str, Any]:
    await store.complete(tenant_id=principal.tenant_id, endpoint_id=endpoint_id, key=key, response_status=status, response_body=body, resource_id=str(resource_id) if resource_id is not None else None)
    return body


Read = Annotated[object, Depends(require_scope(READ))]
Writer = Annotated[object, Depends(require_scope(WRITE))]
Runner = Annotated[object, Depends(require_scope(RUN))]
Approver = Annotated[object, Depends(require_scope(APPROVE))]
Converter = Annotated[object, Depends(require_scope(CONVERT))]


async def _post_action(*, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: str, endpoint: str, path: str, body: Any, fn: Any, status: int = 200, resource_id: Any = None) -> dict[str, Any]:
    store, replay = await _idempotent(db=db, principal=principal, endpoint_id=endpoint, key=idempotency_key, method="POST", path=path, body=body, response=response)
    if replay is not None:
        return replay
    try:
        result = await fn()
    except Exception as exc:  # noqa: BLE001
        _raise(exc)
    return await _finish(store, principal=principal, endpoint_id=endpoint, key=idempotency_key, status=status, body=result, resource_id=resource_id or result.get("id") if isinstance(result, dict) else resource_id)


async def _patch_action(*, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: str, endpoint: str, path: str, body: Any, fn: Any, status: int = 200, resource_id: Any = None) -> dict[str, Any]:
    store, replay = await _idempotent(db=db, principal=principal, endpoint_id=endpoint, key=idempotency_key, method="PATCH", path=path, body=body, response=response)
    if replay is not None:
        return replay
    try:
        result = await fn()
    except Exception as exc:  # noqa: BLE001
        _raise(exc)
    return await _finish(store, principal=principal, endpoint_id=endpoint, key=idempotency_key, status=status, body=result, resource_id=resource_id if resource_id is not None else (result.get("id") if isinstance(result, dict) else None))


async def _delete_action(*, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: str, endpoint: str, path: str, fn: Any, resource_id: Any = None) -> None:
    # A DELETE returns 204 with no body. The stored replay payload is therefore ``{}`` with status 204;
    # on replay ``_idempotent`` restores ``response.status_code`` and the handler still returns ``None`` so
    # FastAPI emits an empty 204 rather than trying to serialize a JSON body.
    store, replay = await _idempotent(db=db, principal=principal, endpoint_id=endpoint, key=idempotency_key, method="DELETE", path=path, body={}, response=response)
    if replay is not None:
        return None
    try:
        await fn()
    except Exception as exc:  # noqa: BLE001
        _raise(exc)
    await _finish(store, principal=principal, endpoint_id=endpoint, key=idempotency_key, status=204, body={}, resource_id=resource_id)
    return None


# ------------------------------------------------------------------ planning rules ----------
@router.post("/planning-rules", response_model=PlanningRuleOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def create_rule(body: PlanningRuleCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:rules:create", path="/api/v1/planning-rules", body=body.model_dump(), fn=lambda: _service(db, principal).create_rule(body.model_dump()), status=201)


@router.get("/planning-rules", response_model=PlanningRulePage, dependencies=[Depends(require_scope(READ))])
async def list_rules(db: DbDep, principal: PrincipalDep, _: Read, engine: str | None = None, is_active: bool | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_rules(engine=engine, is_active=is_active)


@router.patch("/planning-rules/{rule_id}", response_model=PlanningRuleOut, dependencies=[Depends(require_scope(WRITE))])
async def update_rule(rule_id: str, body: PlanningRulePatch, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, if_match: IfMatch = None) -> dict[str, Any]:
    expected = _expected_version(if_match, body.version)
    payload = body.model_dump(exclude_unset=True)
    payload.pop("version", None)
    fingerprint_body = body.model_dump()
    fingerprint_body.pop("version", None)
    return await _patch_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:rules:update", path=f"/api/v1/planning-rules/{rule_id}", body=fingerprint_body, fn=lambda: _service(db, principal).update_rule(rule_id, payload, expected_version=expected), resource_id=rule_id)


@router.put("/planning-rules/{rule_id}/scopes", response_model=PlanningRuleScopePage, dependencies=[Depends(require_scope(WRITE))])
async def replace_rule_scopes(rule_id: str, body: RuleScopesIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True)
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:rules:scopes", path=f"/api/v1/planning-rules/{rule_id}/scopes", body=payload, fn=lambda: _service(db, principal).replace_rule_scopes(rule_id, payload))


@router.get("/planning-rules/{rule_id}/scopes", response_model=PlanningRuleScopePage, dependencies=[Depends(require_scope(READ))])
async def get_rule_scopes(rule_id: str, db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_rule_scopes(rule_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


# ------------------------------------------------------------------ time fences -------------
@router.post("/time-fences", response_model=TimeFenceOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def upsert_time_fence(body: TimeFenceIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:time-fences:upsert", path="/api/v1/time-fences", body=body.model_dump(), fn=lambda: _service(db, principal).upsert_time_fence(body.model_dump()), status=201)


@router.get("/time-fences", response_model=TimeFencePage, dependencies=[Depends(require_scope(READ))])
async def list_time_fences(db: DbDep, principal: PrincipalDep, _: Read, scope_type: str | None = None, is_active: bool | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_time_fences(scope_type=scope_type, is_active=is_active)


@router.patch("/time-fences/{fence_id}", response_model=TimeFenceOut, dependencies=[Depends(require_scope(WRITE))])
async def update_time_fence(fence_id: str, body: TimeFencePatch, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, if_match: IfMatch = None) -> dict[str, Any]:
    expected = _expected_version(if_match, body.version)
    payload = body.model_dump(exclude_unset=True)
    payload.pop("version", None)
    fingerprint_body = body.model_dump()
    fingerprint_body.pop("version", None)
    return await _patch_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:time-fences:update", path=f"/api/v1/time-fences/{fence_id}", body=fingerprint_body, fn=lambda: _service(db, principal).update_time_fence(fence_id, payload, expected_version=expected), resource_id=fence_id)


@router.delete("/time-fences/{fence_id}", status_code=204, dependencies=[Depends(require_scope(WRITE))])
async def delete_time_fence(fence_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> None:
    await _delete_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:time-fences:delete", path=f"/api/v1/time-fences/{fence_id}", fn=lambda: _service(db, principal).delete_time_fence(fence_id), resource_id=fence_id)


# ------------------------------------------------------------------ demand history ----------
@router.get("/demand-history", response_model=DemandHistoryPage, dependencies=[Depends(require_scope(READ))])
async def list_demand_history(db: DbDep, principal: PrincipalDep, _: Read, item_id: str | None = None, location_id: str | None = None, date_from: date | None = None, date_to: date | None = None, granularity: str | None = None, source: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_demand_history(item_id=item_id, location_id=location_id, date_from=date_from, date_to=date_to, granularity=granularity, source=source)


@router.post("/demand-history", response_model=DemandHistoryIngestOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def ingest_demand_history(body: DemandHistoryIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:demand-history:ingest", path="/api/v1/demand-history", body=payload, fn=lambda: _service(db, principal).ingest_demand_history(payload), status=201)


# ------------------------------------------------------------------ demand plans ------------
@router.post("/demand-plans", response_model=DemandPlanOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def create_demand_plan(body: DemandPlanCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:demand-plans:create", path="/api/v1/demand-plans", body=payload, fn=lambda: _service(db, principal).create_demand_plan(payload), status=201)


@router.get("/demand-plans", response_model=DemandPlanPage, dependencies=[Depends(require_scope(READ))])
async def list_demand_plans(db: DbDep, principal: PrincipalDep, _: Read, status: str | None = None, method: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_demand_plans(status=status, method=method)


@router.get("/demand-plans/{plan_id}", response_model=DemandPlanOut, dependencies=[Depends(require_scope(READ))])
async def get_demand_plan(plan_id: str, db: DbDep, principal: PrincipalDep, _: Read, include: str | None = None) -> dict[str, Any]:
    try:
        return await _service(db, principal).get_demand_plan(plan_id, include_lines="lines" in (include or ""))
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.patch("/demand-plans/{plan_id}", response_model=DemandPlanOut, dependencies=[Depends(require_scope(WRITE))])
async def update_demand_plan(plan_id: str, body: DemandPlanPatch, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, if_match: IfMatch = None) -> dict[str, Any]:
    expected = _expected_version(if_match, body.version)
    payload = body.model_dump(exclude_unset=True)
    payload.pop("version", None)
    fingerprint_body = body.model_dump()
    fingerprint_body.pop("version", None)
    return await _patch_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:demand-plans:update", path=f"/api/v1/demand-plans/{plan_id}", body=fingerprint_body, fn=lambda: _service(db, principal).update_demand_plan(plan_id, payload, expected_version=expected), resource_id=plan_id)


@router.post("/demand-plans/{plan_id}/calculate", response_model=DemandPlanOut, dependencies=[Depends(require_scope(RUN))])
async def calculate_demand_plan(plan_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: PlanningActionIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:demand-plans:calculate", path=f"/api/v1/demand-plans/{plan_id}/calculate", body=payload or {}, fn=lambda: _service(db, principal).calculate_demand_plan(plan_id, payload or {}))


@router.get("/demand-plans/{plan_id}/lines", response_model=DemandPlanLinePage, dependencies=[Depends(require_scope(READ))])
async def list_demand_plan_lines(plan_id: str, db: DbDep, principal: PrincipalDep, _: Read, item_id: str | None = None, location_id: str | None = None) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_demand_plan_lines(plan_id, item_id=item_id, location_id=location_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.patch("/demand-plans/{plan_id}/lines/{line_id}", response_model=DemandPlanLineOut, dependencies=[Depends(require_scope(WRITE))])
async def override_demand_line(plan_id: str, line_id: str, body: OverrideIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, if_match: IfMatch = None) -> dict[str, Any]:
    expected = _expected_version(if_match, body.version)
    payload = body.model_dump()
    payload.pop("version", None)

    async def _override() -> dict[str, Any]:
        result = await _service(db, principal).override_demand_line(plan_id, line_id, payload, expected_version=expected)
        # The service returns {"line": updated, "fence": decision}; the HTTP contract (DemandPlanLineOut)
        # is the updated demand-plan line, which is also what the idempotency record stores for replay.
        return result["line"]

    return await _patch_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:demand-plans:override-line", path=f"/api/v1/demand-plans/{plan_id}/lines/{line_id}", body=payload, fn=_override, resource_id=line_id)


@router.post("/demand-plans/{plan_id}/approve", response_model=DemandPlanOut, dependencies=[Depends(require_scope(APPROVE))])
async def approve_demand_plan(plan_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: ApprovalIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:demand-plans:approve", path=f"/api/v1/demand-plans/{plan_id}/approve", body=payload or {}, fn=lambda: _service(db, principal).approve_demand_plan(plan_id, payload or {}))


@router.post("/demand-plans/{plan_id}/archive", response_model=DemandPlanOut, dependencies=[Depends(require_scope(WRITE))])
async def archive_demand_plan(plan_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: PlanningActionIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:demand-plans:archive", path=f"/api/v1/demand-plans/{plan_id}/archive", body=payload or {}, fn=lambda: _service(db, principal).archive_demand_plan(plan_id, payload or {}))


# ------------------------------------------------------------------ supply plans ------------
@router.post("/supply-plans", response_model=SupplyPlanOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def create_supply_plan(body: SupplyPlanCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:supply-plans:create", path="/api/v1/supply-plans", body=payload, fn=lambda: _service(db, principal).create_supply_plan(payload), status=201)


@router.get("/supply-plans", response_model=SupplyPlanPage, dependencies=[Depends(require_scope(READ))])
async def list_supply_plans(db: DbDep, principal: PrincipalDep, _: Read, status: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_supply_plans(status=status)


@router.get("/supply-plans/{plan_id}", response_model=SupplyPlanOut, dependencies=[Depends(require_scope(READ))])
async def get_supply_plan(plan_id: str, db: DbDep, principal: PrincipalDep, _: Read, include: str | None = None) -> dict[str, Any]:
    include_value = include or ""
    try:
        return await _service(db, principal).get_supply_plan(plan_id, include_lines="lines" in include_value, include_suggestions="suggestions" in include_value)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.post("/supply-plans/{plan_id}/run", response_model=SupplyPlanOut, dependencies=[Depends(require_scope(RUN))])
async def run_supply_plan(plan_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: PlanningActionIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:supply-plans:run", path=f"/api/v1/supply-plans/{plan_id}/run", body=payload or {}, fn=lambda: _service(db, principal).run_supply_plan(plan_id, payload or {}))


@router.post("/supply-plans/{plan_id}/cancel", response_model=SupplyPlanOut, dependencies=[Depends(require_scope(WRITE))])
async def cancel_supply_plan(plan_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: PlanningActionIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:supply-plans:cancel", path=f"/api/v1/supply-plans/{plan_id}/cancel", body=payload or {}, fn=lambda: _service(db, principal).cancel_supply_plan(plan_id, payload or {}))


@router.post("/supply-plans/{plan_id}/approve", response_model=SupplyPlanOut, dependencies=[Depends(require_scope(APPROVE))])
async def approve_supply_plan(plan_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: ApprovalIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:supply-plans:approve", path=f"/api/v1/supply-plans/{plan_id}/approve", body=payload or {}, fn=lambda: _service(db, principal).approve_supply_plan(plan_id, payload or {}))


@router.get("/supply-plans/{plan_id}/lines", response_model=SupplyPlanLinePage, dependencies=[Depends(require_scope(READ))])
async def list_supply_plan_lines(plan_id: str, db: DbDep, principal: PrincipalDep, _: Read, item_id: str | None = None, location_id: str | None = None, shortage_only: bool = False) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_supply_plan_lines(plan_id, item_id=item_id, location_id=location_id, shortage_only=shortage_only)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.get("/supply-plans/{plan_id}/suggestions", response_model=SupplyPlanSuggestionPage, dependencies=[Depends(require_scope(READ))])
async def list_suggestions(plan_id: str, db: DbDep, principal: PrincipalDep, _: Read, action_type: str | None = None, status: str | None = None, item_id: str | None = None) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_suggestions(plan_id, action_type=action_type, status=status, item_id=item_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.post("/supply-plans/{plan_id}/suggestions/{suggestion_id}/dismiss", response_model=SupplyPlanSuggestionOut, dependencies=[Depends(require_scope(WRITE))])
async def dismiss_suggestion(plan_id: str, suggestion_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: PlanningActionIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:suggestions:dismiss", path=f"/api/v1/supply-plans/{plan_id}/suggestions/{suggestion_id}/dismiss", body=payload or {}, fn=lambda: _service(db, principal).dismiss_suggestion(plan_id, suggestion_id, payload or {}))


@router.post("/supply-plans/{plan_id}/create-orders", response_model=ConvertOrdersOut, dependencies=[Depends(require_scope(CONVERT))])
async def create_orders(plan_id: str, body: ConvertIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:supply-plans:create-orders", path=f"/api/v1/supply-plans/{plan_id}/create-orders", body=payload, fn=lambda: _service(db, principal).convert_suggestions(plan_id, payload))


# ------------------------------------------------------------------ action messages --------
@router.get("/planning-action-messages", response_model=PlanningActionMessagePage, dependencies=[Depends(require_scope(READ))])
async def list_action_messages(db: DbDep, principal: PrincipalDep, _: Read, status: str | None = None, severity: str | None = None, message_type: str | None = None, plan_id: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_action_messages(status=status, severity=severity, message_type=message_type, plan_id=plan_id)


def _message_action(target: str) -> Any:
    async def handler(message_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: PlanningActionIn | None = Body(default=None)) -> dict[str, Any]:
        payload = body.model_dump(exclude_unset=True) if body is not None else {}
        return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint=f"planning:messages:{target}", path=f"/api/v1/planning-action-messages/{{id}}/{target}", body=payload, fn=lambda: _service(db, principal).transition_message(message_id, target.upper()), resource_id=message_id)
    return handler


for _target in ("acknowledge", "resolve", "ignore"):
    router.add_api_route(
        f"/planning-action-messages/{{message_id}}/{_target}", _message_action(_target),
        methods=["POST"], status_code=200, response_model=PlanningActionMessageOut,
        dependencies=[Depends(require_scope(WRITE))],
    )


# ------------------------------------------------------------------ DRP --------------------
@router.post("/drp/networks", response_model=DrpNetworkOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def create_network(body: NetworkCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:networks:create", path="/api/v1/drp/networks", body=payload, fn=lambda: _service(db, principal).create_network(payload), status=201)


@router.get("/drp/networks", response_model=DrpNetworkPage, dependencies=[Depends(require_scope(READ))])
async def list_networks(db: DbDep, principal: PrincipalDep, _: Read, status: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_networks(status=status)


@router.get("/drp/networks/{network_id}", response_model=DrpNetworkOut, dependencies=[Depends(require_scope(READ))])
async def get_network(network_id: str, db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    try:
        return await _service(db, principal).get_network(network_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.patch("/drp/networks/{network_id}", response_model=DrpNetworkOut, dependencies=[Depends(require_scope(WRITE))])
async def update_network(network_id: str, body: DrpNetworkPatch, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, if_match: IfMatch = None) -> dict[str, Any]:
    expected = _expected_version(if_match, body.version)
    payload = body.model_dump(exclude_unset=True)
    payload.pop("version", None)
    fingerprint_body = body.model_dump()
    fingerprint_body.pop("version", None)
    return await _patch_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:networks:update", path=f"/api/v1/drp/networks/{network_id}", body=fingerprint_body, fn=lambda: _service(db, principal).update_network(network_id, payload, expected_version=expected), resource_id=network_id)


@router.put("/drp/networks/{network_id}/members", response_model=DrpNetworkMemberPage, dependencies=[Depends(require_scope(WRITE))])
async def replace_network_members(network_id: str, body: MembersIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:networks:members", path=f"/api/v1/drp/networks/{network_id}/members", body=payload, fn=lambda: _service(db, principal).replace_network_members(network_id, payload))


@router.get("/drp/networks/{network_id}/members", response_model=DrpNetworkMemberPage, dependencies=[Depends(require_scope(READ))])
async def list_network_members(network_id: str, db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_network_members(network_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.post("/bills-of-distribution", response_model=BillOfDistributionOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def create_bod(body: BodCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:bod:create", path="/api/v1/bills-of-distribution", body=payload, fn=lambda: _service(db, principal).create_bod(payload), status=201)


@router.get("/bills-of-distribution", response_model=BillOfDistributionPage, dependencies=[Depends(require_scope(READ))])
async def list_bods(db: DbDep, principal: PrincipalDep, _: Read, network_id: str | None = None, status: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_bods(network_id=network_id, status=status)


@router.get("/bills-of-distribution/{bod_id}", response_model=BillOfDistributionOut, dependencies=[Depends(require_scope(READ))])
async def get_bod(bod_id: str, db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    try:
        return await _service(db, principal).get_bod(bod_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.put("/bills-of-distribution/{bod_id}/levels", response_model=BillOfDistributionLevelPage, dependencies=[Depends(require_scope(WRITE))])
async def replace_bod_levels(bod_id: str, body: LevelsIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:bod:levels", path=f"/api/v1/bills-of-distribution/{bod_id}/levels", body=payload, fn=lambda: _service(db, principal).replace_bod_levels(bod_id, payload))


@router.get("/bills-of-distribution/{bod_id}/levels", response_model=BillOfDistributionLevelPage, dependencies=[Depends(require_scope(READ))])
async def list_bod_levels(bod_id: str, db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_bod_levels(bod_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.post("/distribution-categories", response_model=DistributionCategoryOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def create_distribution_category(body: CategoryCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:distribution-categories:create", path="/api/v1/distribution-categories", body=payload, fn=lambda: _service(db, principal).create_distribution_category(payload), status=201)


@router.get("/distribution-categories", response_model=DistributionCategoryPage, dependencies=[Depends(require_scope(READ))])
async def list_distribution_categories(db: DbDep, principal: PrincipalDep, _: Read, is_active: bool | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_distribution_categories(is_active=is_active)


@router.put("/distribution-categories/{category_id}/members", response_model=DistributionCategoryMembersOut, dependencies=[Depends(require_scope(WRITE))])
async def replace_distribution_members(category_id: str, body: ItemsIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:distribution-categories:members", path=f"/api/v1/distribution-categories/{category_id}/members", body=payload, fn=lambda: _service(db, principal).replace_distribution_members(category_id, payload))


# ------------------------------------------------------------------ allocation -------------
@router.post("/allocation-strategies", response_model=AllocationStrategyOut, status_code=201, dependencies=[Depends(require_scope(WRITE))])
async def create_strategy(body: StrategyCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:strategies:create", path="/api/v1/allocation-strategies", body=payload, fn=lambda: _service(db, principal).create_strategy(payload), status=201)


@router.get("/allocation-strategies", response_model=AllocationStrategyPage, dependencies=[Depends(require_scope(READ))])
async def list_strategies(db: DbDep, principal: PrincipalDep, _: Read, is_active: bool | None = None, method: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_strategies(is_active=is_active, method=method)


@router.patch("/allocation-strategies/{strategy_id}", response_model=AllocationStrategyOut, dependencies=[Depends(require_scope(WRITE))])
async def update_strategy(strategy_id: str, body: StrategyUpdate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, if_match: IfMatch = None) -> dict[str, Any]:
    expected = _expected_version(if_match, body.version)
    payload = body.model_dump(exclude_unset=True)
    payload.pop("version", None)
    fingerprint_body = body.model_dump()
    fingerprint_body.pop("version", None)
    return await _patch_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:strategies:update", path=f"/api/v1/allocation-strategies/{strategy_id}", body=fingerprint_body, fn=lambda: _service(db, principal).update_strategy(strategy_id, payload, expected_version=expected), resource_id=strategy_id)


@router.put("/allocation-strategies/{strategy_id}/rules", response_model=AllocationStrategyRulePage, dependencies=[Depends(require_scope(WRITE))])
async def replace_strategy_rules(strategy_id: str, body: RulesIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:strategies:rules", path=f"/api/v1/allocation-strategies/{strategy_id}/rules", body=payload, fn=lambda: _service(db, principal).replace_strategy_rules(strategy_id, payload))


@router.get("/allocation-strategies/{strategy_id}/rules", response_model=AllocationStrategyRulePage, dependencies=[Depends(require_scope(READ))])
async def list_strategy_rules(strategy_id: str, db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    return await _service(db, principal).list_strategy_rules(strategy_id)


@router.post("/allocation-runs", response_model=AllocationRunOut, status_code=201, dependencies=[Depends(require_scope(RUN))])
async def create_allocation_run(body: AllocationRunCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:allocation-runs:create", path="/api/v1/allocation-runs", body=payload, fn=lambda: _service(db, principal).execute_allocation_run(payload), status=201)


@router.get("/allocation-runs", response_model=AllocationRunPage, dependencies=[Depends(require_scope(READ))])
async def list_allocation_runs(db: DbDep, principal: PrincipalDep, _: Read, status: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_allocation_runs(status=status)


@router.get("/allocation-runs/{run_id}", response_model=AllocationRunOut, dependencies=[Depends(require_scope(READ))])
async def get_allocation_run(run_id: str, db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    try:
        return await _service(db, principal).get_allocation_run(run_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.get("/allocation-runs/{run_id}/results", response_model=AllocationResultPage, dependencies=[Depends(require_scope(READ))])
async def list_allocation_results(run_id: str, db: DbDep, principal: PrincipalDep, _: Read, item_id: str | None = None) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_allocation_results(run_id, item_id=item_id)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.get("/allocation-runs/{run_id}/exceptions", response_model=AllocationExceptionPage, dependencies=[Depends(require_scope(READ))])
async def list_allocation_exceptions(run_id: str, db: DbDep, principal: PrincipalDep, _: Read, status: str | None = None) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_allocation_exceptions(run_id, status=status)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.post("/allocation-runs/{run_id}/cancel", response_model=AllocationRunOut, dependencies=[Depends(require_scope(WRITE))])
async def cancel_allocation_run(run_id: str, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, body: PlanningActionIn | None = None) -> dict[str, Any]:
    payload = body.model_dump(exclude_unset=True) if body is not None else {}
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:allocation-runs:cancel", path=f"/api/v1/allocation-runs/{run_id}/cancel", body=payload or {}, fn=lambda: _service(db, principal).cancel_allocation_run(run_id, payload or {}))


# ------------------------------------------------------------------ AIM --------------------
@router.post("/replenishment-calculations", response_model=ReplenishmentCalculationOut, status_code=201, dependencies=[Depends(require_scope(RUN))])
async def create_calculation(body: CalculationCreate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:calculations:create", path="/api/v1/replenishment-calculations", body=payload, fn=lambda: _service(db, principal).create_calculation(payload), status=201)


@router.get("/replenishment-calculations", response_model=ReplenishmentCalculationPage, dependencies=[Depends(require_scope(READ))])
async def list_calculations(db: DbDep, principal: PrincipalDep, _: Read, status: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).list_calculations(status=status)


@router.get("/replenishment-calculations/{calculation_id}", response_model=ReplenishmentCalculationOut, dependencies=[Depends(require_scope(READ))])
async def get_calculation(calculation_id: str, db: DbDep, principal: PrincipalDep, _: Read, include: str | None = None) -> dict[str, Any]:
    try:
        return await _service(db, principal).get_calculation(calculation_id, include_lines="lines" in (include or ""))
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.get("/replenishment-calculations/{calculation_id}/lines", response_model=CalculationLinePage, dependencies=[Depends(require_scope(READ))])
async def list_calculation_lines(calculation_id: str, db: DbDep, principal: PrincipalDep, _: Read, item_id: str | None = None, action: str | None = None) -> dict[str, Any]:
    try:
        return await _service(db, principal).list_calculation_lines(calculation_id, item_id=item_id, action=action)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.post("/replenishment-calculations/{calculation_id}/apply", response_model=CalculationApplyOut, dependencies=[Depends(require_scope(RUN))])
async def apply_calculation(calculation_id: str, body: ApplyIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:calculations:apply", path=f"/api/v1/replenishment-calculations/{calculation_id}/apply", body=payload, fn=lambda: _service(db, principal).apply_calculation(calculation_id, payload))


@router.get("/replenishment/order-items", response_model=OrderItemPage, dependencies=[Depends(require_scope(READ))])
async def order_items(db: DbDep, principal: PrincipalDep, _: Read, item_id: str | None = None, location_id: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).order_items(item_id=item_id, location_id=location_id)


@router.get("/replenishment/reorder-reminders", response_model=ReorderReminderPage, dependencies=[Depends(require_scope(READ))])
async def reorder_reminders(db: DbDep, principal: PrincipalDep, _: Read, item_id: str | None = None, location_id: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).reorder_reminders(item_id=item_id, location_id=location_id)


# ------------------------------------------------------------------ ATP --------------------
@router.get("/atp", response_model=AtpQueryOut, dependencies=[Depends(require_scope(READ))])
async def atp_query(db: DbDep, principal: PrincipalDep, _: Read, item_id: str, location_id: str, qty: str | None = None, required_by: date | None = None, method: str | None = None) -> dict[str, Any]:
    try:
        if qty is None or str(qty).strip() == "":
            parsed_qty = None
        else:
            try:
                parsed_qty = Decimal(str(qty))
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise PlanningError(
                    "qty must be a numeric decimal value", code="VALIDATION_FAILED",
                    details={"field": "qty"},
                ) from exc
            if not parsed_qty.is_finite():
                raise PlanningError(
                    "qty must be a finite decimal value", code="VALIDATION_FAILED",
                    details={"field": "qty"},
                )
        return await _service(db, principal).atp_query(item_id=item_id, location_id=location_id, qty=parsed_qty, required_by=required_by, method=method)
    except Exception as exc:  # noqa: BLE001
        _raise(exc)


@router.get("/atp/projection", response_model=AtpProjectionOut, dependencies=[Depends(require_scope(READ))])
async def atp_projection(db: DbDep, principal: PrincipalDep, _: Read, item_id: str, location_id: str, date_from: date | None = None, date_to: date | None = None, method: str | None = None) -> dict[str, Any]:
    return await _service(db, principal).atp_projection(item_id=item_id, location_id=location_id, date_from=date_from, date_to=date_to, method=method)


@router.post("/atp/rebuild", response_model=AtpRebuildOut, status_code=202, dependencies=[Depends(require_scope(RUN))])
async def rebuild_atp(body: AtpRebuildIn, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey) -> dict[str, Any]:
    payload = body.model_dump()
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:atp:rebuild", path="/api/v1/atp/rebuild", body=payload, fn=lambda: _service(db, principal).rebuild_atp(payload), status=202)


# ------------------------------------------------------------------ preferences/workbench --
@router.get("/planning/preferences", response_model=PlanningPreferencesOut, dependencies=[Depends(require_scope(READ))])
async def list_preferences(db: DbDep, principal: PrincipalDep, _: Read) -> dict[str, Any]:
    return await _service(db, principal).list_preferences()


@router.patch("/planning/preferences", response_model=PlanningPreferencesOut, dependencies=[Depends(require_scope(ADMIN))])
async def update_preferences(body: PreferencesUpdate, db: DbDep, principal: PrincipalDep, response: Response, idempotency_key: IdempotencyKey, if_match: IfMatch = None) -> dict[str, Any]:
    expected = _expected_version(if_match, body.version)
    fingerprint_body = body.model_dump()
    fingerprint_body.pop("version", None)

    async def _update() -> dict[str, Any]:
        return await _service(db, principal).update_preferences(body.model_dump(), expected_version=expected)
    return await _post_action(db=db, principal=principal, response=response, idempotency_key=idempotency_key, endpoint="planning:preferences:update", path="/api/v1/planning/preferences", body=fingerprint_body, fn=_update)


@router.get("/planning/workbench", response_model=WorkbenchOut, dependencies=[Depends(require_scope(READ))])
async def workbench(db: DbDep, principal: PrincipalDep, _: Read, horizon: int | None = None, location_id: str | None = None) -> dict[str, Any]:
    del horizon, location_id
    return await _service(db, principal).workbench()


@router.get("/planning/signals", response_model=PlanningActionMessagePage, dependencies=[Depends(require_scope(READ))])
async def signals(db: DbDep, principal: PrincipalDep, _: Read, severity: str | None = None, type: str | None = None) -> dict[str, Any]:
    del severity, type
    return await _service(db, principal).signals()


# ---------------------------------------------------------------- canonical contract aliases -----
# Residual route closure: the contract declares canonical ``{id}`` operations while handlers use
# resource-specific path parameters. These behaviour-preserving aliases delegate to the same handler
# (same signature/deps/scope/status) and only rebind ``id`` -> implementation parameter.
import inspect as _inspect  # noqa: E402
import re as _re  # noqa: E402

_CANONICAL_ALIASES: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "/api/v1/allocation-runs/{id}", "/allocation-runs/{id}", "run_id"),
    ("POST", "/api/v1/allocation-runs/{id}/cancel", "/allocation-runs/{id}/cancel", "run_id"),
    ("GET", "/api/v1/allocation-runs/{id}/exceptions", "/allocation-runs/{id}/exceptions", "run_id"),
    ("GET", "/api/v1/allocation-runs/{id}/results", "/allocation-runs/{id}/results", "run_id"),
    ("PATCH", "/api/v1/allocation-strategies/{id}", "/allocation-strategies/{id}", "strategy_id"),
    ("GET", "/api/v1/allocation-strategies/{id}/rules", "/allocation-strategies/{id}/rules", "strategy_id"),
    ("PUT", "/api/v1/allocation-strategies/{id}/rules", "/allocation-strategies/{id}/rules", "strategy_id"),
    ("GET", "/api/v1/bills-of-distribution/{id}/levels", "/bills-of-distribution/{id}/levels", "bod_id"),
    ("PUT", "/api/v1/bills-of-distribution/{id}/levels", "/bills-of-distribution/{id}/levels", "bod_id"),
    ("GET", "/api/v1/demand-plans/{id}", "/demand-plans/{id}", "plan_id"),
    ("PATCH", "/api/v1/demand-plans/{id}", "/demand-plans/{id}", "plan_id"),
    ("POST", "/api/v1/demand-plans/{id}/approve", "/demand-plans/{id}/approve", "plan_id"),
    ("POST", "/api/v1/demand-plans/{id}/archive", "/demand-plans/{id}/archive", "plan_id"),
    ("POST", "/api/v1/demand-plans/{id}/calculate", "/demand-plans/{id}/calculate", "plan_id"),
    ("GET", "/api/v1/demand-plans/{id}/lines", "/demand-plans/{id}/lines", "plan_id"),
    ("PATCH", "/api/v1/demand-plans/{id}/lines/{line_id}", "/demand-plans/{id}/lines/{line_id}", "plan_id"),
    ("PUT", "/api/v1/distribution-categories/{id}/members", "/distribution-categories/{id}/members", "category_id"),
    ("GET", "/api/v1/drp/networks/{id}", "/drp/networks/{id}", "network_id"),
    ("PATCH", "/api/v1/drp/networks/{id}", "/drp/networks/{id}", "network_id"),
    ("GET", "/api/v1/drp/networks/{id}/members", "/drp/networks/{id}/members", "network_id"),
    ("PUT", "/api/v1/drp/networks/{id}/members", "/drp/networks/{id}/members", "network_id"),
    ("POST", "/api/v1/planning-action-messages/{id}/acknowledge", "/planning-action-messages/{id}/acknowledge", "message_id"),
    ("POST", "/api/v1/planning-action-messages/{id}/ignore", "/planning-action-messages/{id}/ignore", "message_id"),
    ("POST", "/api/v1/planning-action-messages/{id}/resolve", "/planning-action-messages/{id}/resolve", "message_id"),
    ("PATCH", "/api/v1/planning-rules/{id}", "/planning-rules/{id}", "rule_id"),
    ("GET", "/api/v1/planning-rules/{id}/scopes", "/planning-rules/{id}/scopes", "rule_id"),
    ("PUT", "/api/v1/planning-rules/{id}/scopes", "/planning-rules/{id}/scopes", "rule_id"),
    ("GET", "/api/v1/replenishment-calculations/{id}", "/replenishment-calculations/{id}", "calculation_id"),
    ("POST", "/api/v1/replenishment-calculations/{id}/apply", "/replenishment-calculations/{id}/apply", "calculation_id"),
    ("GET", "/api/v1/replenishment-calculations/{id}/lines", "/replenishment-calculations/{id}/lines", "calculation_id"),
    ("GET", "/api/v1/supply-plans/{id}", "/supply-plans/{id}", "plan_id"),
    ("POST", "/api/v1/supply-plans/{id}/approve", "/supply-plans/{id}/approve", "plan_id"),
    ("POST", "/api/v1/supply-plans/{id}/cancel", "/supply-plans/{id}/cancel", "plan_id"),
    ("POST", "/api/v1/supply-plans/{id}/create-orders", "/supply-plans/{id}/create-orders", "plan_id"),
    ("GET", "/api/v1/supply-plans/{id}/lines", "/supply-plans/{id}/lines", "plan_id"),
    ("POST", "/api/v1/supply-plans/{id}/run", "/supply-plans/{id}/run", "plan_id"),
    ("GET", "/api/v1/supply-plans/{id}/suggestions", "/supply-plans/{id}/suggestions", "plan_id"),
    ("POST", "/api/v1/supply-plans/{id}/suggestions/{suggestion_id}/dismiss", "/supply-plans/{id}/suggestions/{suggestion_id}/dismiss", "plan_id"),
    ("DELETE", "/api/v1/time-fences/{id}", "/time-fences/{id}", "fence_id"),
    ("PATCH", "/api/v1/time-fences/{id}", "/time-fences/{id}", "fence_id"),
)


def _alias_endpoint(endpoint: Any, implementation_param: str) -> Any:
    signature = _inspect.signature(endpoint)
    parameters = [
        parameter.replace(name="id") if parameter.name == implementation_param else parameter
        for parameter in signature.parameters.values()
    ]

    async def _alias(**kwargs: Any) -> Any:
        kwargs[implementation_param] = kwargs.pop("id")
        return await endpoint(**kwargs)

    _alias.__signature__ = signature.replace(parameters=parameters)  # type: ignore[attr-defined]
    _alias.__name__ = f"{endpoint.__name__}_canonical"
    return _alias


def _canonical_norm(path: str) -> str:
    return _re.sub(r"\{[^}]+\}", "{}", path)


def _register_canonical_aliases() -> None:
    routes_by_path: dict[tuple[str, str], Any] = {}
    for registered in router.routes:
        methods = getattr(registered, "methods", None) or set()
        for method in methods:
            routes_by_path[(method.upper(), getattr(registered, "path", ""))] = registered
    for method, declared_path, relative_path, implementation_param in _CANONICAL_ALIASES:
        implementation_path: str | None = next(
            (path for (candidate_method, path) in ROUTE_SCOPES if candidate_method == method and path.endswith(relative_path.split("{id}")[-1]) and _canonical_norm(path) == _canonical_norm(declared_path)),
            None,
        )
        alias_route: Any = routes_by_path.get((method, implementation_path)) if implementation_path else None
        if alias_route is None or implementation_path is None:
            continue
        alias = _alias_endpoint(alias_route.endpoint, implementation_param)
        router.add_api_route(
            relative_path,
            alias,
            methods=[method],
            status_code=int(getattr(alias_route, "status_code", None) or 200),
            response_model=getattr(alias_route, "response_model", None),
            dependencies=[Depends(require_scope(ROUTE_SCOPES[(method, implementation_path)]))],
        )
        ROUTE_SCOPES[(method, "/api/v1" + relative_path)] = ROUTE_SCOPES[(method, implementation_path)]


_register_canonical_aliases()
