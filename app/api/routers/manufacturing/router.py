"""FS-09 manufacturing REST API (``manufacturing.execution@1.1.0``).

Endpoints are declared from `feature-sets/FS-09.md` §6 (master data, work orders, WIP, build/unbuild
with Δ-REUSE dispositions, outsourced manufacturing, ECOs, scheduling/capacity, available-to-build,
compatibility engine, condition codes and inquiries). Every route declares exactly one catalogued scope
via ``require_scope``; errors render as RFC 9457 problem+json. The integrator registers ``router``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Annotated, Any, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import DbDep, PrincipalDep, require_scope
from app.api.routing import SCMAPIRoute
from app.api.schemas import attribute_libraries as lib_schema
from app.api.schemas.common import PROBLEM_RESPONSES
from app.api.schemas.manufacturing import ManufacturingResponse
from app.modules.manufacturing.attribute_libraries import AttributeLibraries
from app.modules.manufacturing.errors import ManufacturingError, PreconditionInvalid
from app.modules.manufacturing.library_catalog import TEMPLATES, ApplyLibrary, Code, LibrarySelection
from app.modules.manufacturing.library_items import LibraryItems
from app.modules.manufacturing.service import ManufacturingService

router = APIRouter(prefix="/api/v1", responses=PROBLEM_RESPONSES, tags=["manufacturing"], route_class=SCMAPIRoute)

MFG_READ = "manufacturing.read"
MFG_WRITE = "manufacturing.write"
MFG_RELEASE = "manufacturing.release"
MFG_POST = "manufacturing.post"
MFG_APPROVE = "manufacturing.approve"
MFG_COST_VIEW = "manufacturing.cost.view"
MFG_ADMIN = "manufacturing.admin"
COMPAT_MANAGE = "manufacturing.compat.manage"
COMPAT_VALIDATE = "manufacturing.compat.validate"
COMPAT_OVERRIDE = "manufacturing.compat.override"
UNBUILD_DISPOSE = "manufacturing.unbuild.dispose"

#: (method, full path) -> exactly one catalogued scope; asserted by the router contract/coverage checks.
ROUTE_SCOPES: dict[tuple[str, str], str] = {}


def _scoped(method: str, path: str, scope: str):
    ROUTE_SCOPES[(method, path)] = scope
    return Depends(require_scope(scope))


ReadDep = Annotated[object, Depends(require_scope(MFG_READ))]
WriteDep = Annotated[object, Depends(require_scope(MFG_WRITE))]
ReleaseDep = Annotated[object, Depends(require_scope(MFG_RELEASE))]
PostDep = Annotated[object, Depends(require_scope(MFG_POST))]
ApproveDep = Annotated[object, Depends(require_scope(MFG_APPROVE))]
CostDep = Annotated[object, Depends(require_scope(MFG_COST_VIEW))]
AdminDep = Annotated[object, Depends(require_scope(MFG_ADMIN))]
CompatManageDep = Annotated[object, Depends(require_scope(COMPAT_MANAGE))]
CompatValidateDep = Annotated[object, Depends(require_scope(COMPAT_VALIDATE))]
CompatOverrideDep = Annotated[object, Depends(require_scope(COMPAT_OVERRIDE))]
DisposeDep = Annotated[object, Depends(require_scope(UNBUILD_DISPOSE))]

# Register all scopes in ROUTE_SCOPES up-front (decorator registration is below; contract test compares sets).
_SCOPE_DECLARATIONS: tuple[tuple[str, str, str], ...] = (
    ("POST", "/api/v1/assemblies", MFG_WRITE),
    ("GET", "/api/v1/assemblies", MFG_READ),
    ("GET", "/api/v1/assemblies/{assembly_id}", MFG_READ),
    ("PATCH", "/api/v1/assemblies/{assembly_id}", MFG_WRITE),
    ("POST", "/api/v1/boms", MFG_WRITE),
    ("GET", "/api/v1/boms", MFG_READ),
    ("GET", "/api/v1/boms/{bom_id}", MFG_READ),
    ("POST", "/api/v1/boms/{bom_id}/activate", MFG_WRITE),
    ("POST", "/api/v1/boms/{bom_id}/revisions", MFG_WRITE),
    ("GET", "/api/v1/boms/{bom_id}/revisions", MFG_READ),
    ("GET", "/api/v1/bom-revisions/{revision_id}", MFG_READ),
    ("PATCH", "/api/v1/bom-revisions/{revision_id}", MFG_WRITE),
    ("POST", "/api/v1/bom-revisions/{revision_id}/activate", MFG_WRITE),
    ("GET", "/api/v1/bom-revisions/{revision_id}/components", MFG_READ),
    ("POST", "/api/v1/bom-revisions/{revision_id}/components", MFG_WRITE),
    ("PATCH", "/api/v1/bom-components/{component_id}", MFG_WRITE),
    ("DELETE", "/api/v1/bom-components/{component_id}", MFG_WRITE),
    ("PUT", "/api/v1/bom-components/{component_id}/control", MFG_WRITE),
    ("GET", "/api/v1/bom-components/{component_id}/control", MFG_READ),
    ("GET", "/api/v1/assemblies/{assembly_id}/bom-inquiry", MFG_READ),
    ("GET", "/api/v1/assemblies/{assembly_id}/costed-bom-inquiry", MFG_COST_VIEW),
    ("GET", "/api/v1/component-usage/where-used", MFG_READ),
    ("POST", "/api/v1/assemblies/{assembly_id}/explode", MFG_READ),
    ("POST", "/api/v1/routings", MFG_WRITE),
    ("GET", "/api/v1/routings", MFG_READ),
    ("GET", "/api/v1/routings/{routing_id}", MFG_READ),
    ("PATCH", "/api/v1/routings/{routing_id}", MFG_WRITE),
    ("POST", "/api/v1/routings/{routing_id}/activate", MFG_WRITE),
    ("POST", "/api/v1/routings/{routing_id}/steps", MFG_WRITE),
    ("PATCH", "/api/v1/routing-steps/{step_id}", MFG_WRITE),
    ("POST", "/api/v1/routing-steps/{step_id}/charges", MFG_WRITE),
    ("POST", "/api/v1/work-centers", MFG_WRITE),
    ("GET", "/api/v1/work-centers", MFG_READ),
    ("PATCH", "/api/v1/work-centers/{work_center_id}", MFG_WRITE),
    ("POST", "/api/v1/work-center-groups", MFG_WRITE),
    ("GET", "/api/v1/work-center-groups", MFG_READ),
    ("POST", "/api/v1/work-center-calendars", MFG_WRITE),
    ("GET", "/api/v1/work-center-calendars", MFG_READ),
    ("PUT", "/api/v1/work-center-calendars/{calendar_id}/days", MFG_WRITE),
    ("POST", "/api/v1/manufacturing-cost-templates", MFG_WRITE),
    ("GET", "/api/v1/manufacturing-cost-templates", MFG_READ),
    ("POST", "/api/v1/manufacturing-cost-templates/{template_id}/lines", MFG_WRITE),
    ("GET", "/api/v1/manufacturing-preferences", MFG_READ),
    ("PATCH", "/api/v1/manufacturing-preferences", MFG_ADMIN),
    ("POST", "/api/v1/work-orders", MFG_WRITE),
    ("GET", "/api/v1/work-orders", MFG_READ),
    ("GET", "/api/v1/work-orders/{work_order_id}", MFG_READ),
    ("PATCH", "/api/v1/work-orders/{work_order_id}", MFG_WRITE),
    ("POST", "/api/v1/work-orders/{work_order_id}/firm", MFG_WRITE),
    ("POST", "/api/v1/work-orders/{work_order_id}/release", MFG_RELEASE),
    ("POST", "/api/v1/work-orders/{work_order_id}/issue", MFG_POST),
    ("POST", "/api/v1/work-orders/{work_order_id}/complete", MFG_POST),
    ("POST", "/api/v1/work-orders/{work_order_id}/backflush", MFG_POST),
    ("POST", "/api/v1/work-orders/{work_order_id}/close", MFG_POST),
    ("POST", "/api/v1/work-orders/{work_order_id}/void", MFG_WRITE),
    ("POST", "/api/v1/work-orders/{work_order_id}/reopen", MFG_WRITE),
    ("GET", "/api/v1/work-orders/{work_order_id}/components", MFG_READ),
    ("GET", "/api/v1/work-orders/{work_order_id}/components/pick-requirements", MFG_READ),
    ("GET", "/api/v1/work-orders/{work_order_id}/operations", MFG_READ),
    ("POST", "/api/v1/work-order-operations/{operation_id}/complete", MFG_POST),
    ("GET", "/api/v1/work-orders/{work_order_id}/wip-balance", MFG_READ),
    ("GET", "/api/v1/wip-transactions/{wip_transaction_id}", MFG_READ),
    ("POST", "/api/v1/wip-transactions/{wip_transaction_id}/reverse", MFG_POST),
    ("POST", "/api/v1/assembly-builds", MFG_WRITE),
    ("GET", "/api/v1/assembly-builds", MFG_READ),
    ("GET", "/api/v1/assembly-builds/{build_id}", MFG_READ),
    ("POST", "/api/v1/assembly-builds/{build_id}/post", MFG_POST),
    ("POST", "/api/v1/assembly-builds/{build_id}/reverse", MFG_POST),
    ("POST", "/api/v1/assembly-unbuilds", MFG_WRITE),
    ("GET", "/api/v1/assembly-unbuilds", MFG_READ),
    ("GET", "/api/v1/assembly-unbuilds/{unbuild_id}", MFG_READ),
    ("POST", "/api/v1/assembly-unbuilds/{unbuild_id}/post", MFG_POST),
    ("POST", "/api/v1/assembly-unbuilds/{unbuild_id}/reverse", UNBUILD_DISPOSE),
    ("POST", "/api/v1/outsourced-operations", MFG_WRITE),
    ("GET", "/api/v1/outsourced-operations", MFG_READ),
    ("POST", "/api/v1/outsourced-operations/{operation_id}/create-po", MFG_WRITE),
    ("POST", "/api/v1/outsourced-operations/{operation_id}/receive", MFG_POST),
    ("POST", "/api/v1/outsourced-operations/{operation_id}/close", MFG_WRITE),
    ("POST", "/api/v1/outsourced-operations/consolidate", MFG_WRITE),
    ("POST", "/api/v1/ecos", MFG_WRITE),
    ("GET", "/api/v1/ecos", MFG_READ),
    ("GET", "/api/v1/ecos/{eco_id}", MFG_READ),
    ("POST", "/api/v1/ecos/{eco_id}/submit", MFG_WRITE),
    ("POST", "/api/v1/ecos/{eco_id}/approve", MFG_APPROVE),
    ("POST", "/api/v1/ecos/{eco_id}/implement", MFG_APPROVE),
    ("POST", "/api/v1/scheduling-runs", MFG_WRITE),
    ("GET", "/api/v1/scheduling-runs/{run_id}", MFG_READ),
    ("GET", "/api/v1/scheduling-runs/{run_id}/scheduled-operations", MFG_READ),
    ("POST", "/api/v1/scheduling-runs/{run_id}/apply", MFG_WRITE),
    ("GET", "/api/v1/capacity-plans", MFG_READ),
    ("GET", "/api/v1/work-center-loads", MFG_READ),
    ("GET", "/api/v1/available-to-build", MFG_READ),
    ("POST", "/api/v1/available-to-build/calculate", MFG_READ),
    ("GET", "/api/v1/manufacturing/condition-codes", MFG_READ),
    ("POST", "/api/v1/manufacturing/condition-codes", MFG_ADMIN),
    ("PATCH", "/api/v1/manufacturing/condition-codes/{condition_id}", MFG_ADMIN),
    ("GET", "/api/v1/manufacturing/compat/attributes", COMPAT_MANAGE),
    ("POST", "/api/v1/manufacturing/compat/attributes", COMPAT_MANAGE),
    ("PATCH", "/api/v1/manufacturing/compat/attributes/{attribute_id}", COMPAT_MANAGE),
    ("GET", "/api/v1/items/{item_id}/compat-attributes", COMPAT_MANAGE),
    ("PUT", "/api/v1/items/{item_id}/compat-attributes", COMPAT_MANAGE),
    ("GET", "/api/v1/manufacturing/compat/rule-sets", COMPAT_MANAGE),
    ("POST", "/api/v1/manufacturing/compat/rule-sets", COMPAT_MANAGE),
    ("GET", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}", COMPAT_MANAGE),
    ("PATCH", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}", COMPAT_MANAGE),
    ("POST", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/activate", COMPAT_MANAGE),
    ("POST", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/retire", COMPAT_MANAGE),
    ("POST", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/rules", COMPAT_MANAGE),
    ("PATCH", "/api/v1/manufacturing/compat/rules/{rule_id}", COMPAT_MANAGE),
    ("GET", "/api/v1/manufacturing/compat/slots", COMPAT_MANAGE),
    ("POST", "/api/v1/manufacturing/compat/slots", COMPAT_MANAGE),
    ("PATCH", "/api/v1/manufacturing/compat/slots/{slot_id}", COMPAT_MANAGE),
    ("POST", "/api/v1/manufacturing/configurations/validate", COMPAT_VALIDATE),
    ("POST", "/api/v1/manufacturing/configurations/simulate", COMPAT_VALIDATE),
    ("GET", "/api/v1/manufacturing/configurations/{configuration_id}", COMPAT_VALIDATE),
    ("GET", "/api/v1/manufacturing/configurations", COMPAT_VALIDATE),
    ("GET", "/api/v1/manufacturing/compat/report", COMPAT_VALIDATE),
)
ROUTE_SCOPES.update({(method, path): scope for method, path, scope in _SCOPE_DECLARATIONS})


def _svc(db: DbDep, principal: PrincipalDep) -> ManufacturingService:
    return ManufacturingService(db, principal.tenant_id, actor_id=principal.identity_id)


ServiceDep = Annotated[ManufacturingService, Depends(_svc)]


def _raise(exc: ManufacturingError) -> NoReturn:
    raise HTTPException(
        status_code=exc.http_status,
        detail={"code": exc.code, "message": exc.message, "details": exc.details},
    )


#: Optional optimistic-concurrency header (``If-Match: 3`` / ``"3"`` / ``W/"3"``).
IfMatch = Annotated[str | None, Header(alias="If-Match")]


def _parse_if_match(if_match: str | None) -> int | None:
    """Parse an optional ``If-Match`` positive version or (weak) quoted ETag; ``None`` when absent."""
    if if_match is None:
        return None
    raw = if_match.strip()
    if raw.startswith("W/"):
        raw = raw[2:].strip()
    match = re.fullmatch(
        r'"([1-9][0-9]*)(?:-(?:gzip|zstd|br|deflate))?"|([1-9][0-9]*)(?:-(?:gzip|zstd|br|deflate))?', raw
    )
    if match is None:
        raise PreconditionInvalid(
            "If-Match must be a positive integer version or quoted ETag",
            details={"field": "If-Match", "value": if_match},
        )
    return int(match.group(1) or match.group(2))


def _expected_version(if_match: str | None, payload: Mapping[str, Any] | None = None) -> int | None:
    """Resolve the expected version from ``If-Match``; a conflicting body ``version`` is 422."""
    expected = _parse_if_match(if_match)
    if expected is None:
        return None
    body_version = (payload or {}).get("version")
    if body_version is not None:
        try:
            body_value = int(body_version)
        except (TypeError, ValueError) as exc:
            raise PreconditionInvalid(
                "body version must be an integer", details={"field": "version"}
            ) from exc
        if body_value != expected:
            raise PreconditionInvalid(
                "If-Match version does not match the body version",
                details={"if_match": expected, "body_version": body_value},
            )
    return expected


def _versioned(envelope: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Expose the resource row's ``version`` at the top level so GET responses emit an ``ETag``."""
    return {envelope: payload, "version": payload.get("version")}


# =================================================================== schemas ==================
class Body(BaseModel):
    model_config = ConfigDict(extra="allow")

    reason: str | None = None
    memo: str | None = None
    comment: str | None = None
    status: str | None = None
    transaction_date: Any | None = None
    effective_from: Any | None = None
    effective_to: Any | None = None
    location_id: str | None = None
    bin_id: str | None = None
    lot_id: str | None = None
    serial_ids: list[str] | None = None
    uom_id: str | None = None
    inventory_status_id: str | None = None
    qty: Any | None = None
    version: int | None = None
    expected_version: int | None = None


class AssemblyCreate(Body):
    item_id: str
    assembly_type: str = "STANDARD"


class BomCreate(Body):
    assembly_item_id: str
    bom_code: str
    name: str


class RevisionCreate(Body):
    revision_code: str
    effective_from: Any
    effective_to: Any | None = None


class ComponentCreate(Body):
    component_item_id: str
    qty_per: Any
    uom_id: str
    line_number: int | None = None


class WorkOrderCreate(Body):
    assembly_item_id: str
    qty_ordered: Any
    start_date: Any | None = None
    end_date: Any | None = None
    uom_id: str | None = None
    wo_type: str | None = None
    bom_revision_id: str | None = None
    routing_id: str | None = None
    wip_location_id: str | None = None
    external_sales_ref: str | None = None
    memo: str | None = None


class BuildCreate(Body):
    assembly_item_id: str
    qty_built: Any
    location_id: str | None = None
    uom_id: str | None = None


class UnbuildLine(Body):
    component_item_id: str
    disposition: str = "RETURN_TO_STOCK"
    is_used: bool = False
    condition_code_id: str | None = None
    return_status_id: str | None = None
    target_location_id: str | None = None
    target_bin_id: str | None = None
    allow_resale: bool = False
    value_policy: str = "ORIGINAL_COST"
    unit_value: Any | None = None
    unit_cost: Any | None = None


class UnbuildCreate(Body):
    assembly_item_id: str
    qty_unbuilt: Any
    location_id: str | None = None
    uom_id: str | None = None
    original_assembly_build_id: str | None = None
    reason_code_id: str | None = None
    lines: list[UnbuildLine] = Field(default_factory=list)


class ConfigurationValidate(Body):
    assembly_item_id: str
    context: str = "ATB"
    components: list[dict[str, Any]] | None = None
    context_refs: dict[str, Any] = Field(default_factory=dict)
    override: bool = False
    override_reason: str | None = None


# =================================================================== assemblies / BOM ========
@router.post("/assemblies", status_code=201, dependencies=[_scoped("POST", "/api/v1/assemblies", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_assembly(payload: AssemblyCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.create_assembly_item(payload.model_dump(exclude_unset=True))
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/assemblies", dependencies=[_scoped("GET", "/api/v1/assemblies", MFG_READ)], response_model=ManufacturingResponse)
async def list_assemblies(
    svc: ServiceDep, assembly_type: str | None = None, limit: int = Query(100, ge=1, le=500)
) -> dict[str, Any]:
    return {"items": await svc.list_assembly_items(assembly_type=assembly_type, limit=limit)}


@router.get("/assemblies/{assembly_id}", dependencies=[_scoped("GET", "/api/v1/assemblies/{assembly_id}", MFG_READ)], response_model=ManufacturingResponse)
async def get_assembly(assembly_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("assembly", await svc.get_assembly_item(assembly_id))
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/assemblies/{assembly_id}", dependencies=[_scoped("PATCH", "/api/v1/assemblies/{assembly_id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_assembly(
    assembly_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"assembly": await svc.update_assembly_item(assembly_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post("/boms", status_code=201, dependencies=[_scoped("POST", "/api/v1/boms", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_bom(payload: BomCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"bom": await svc.create_bom(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/boms", dependencies=[_scoped("GET", "/api/v1/boms", MFG_READ)], response_model=ManufacturingResponse)
async def list_boms(svc: ServiceDep, assembly_item_id: str | None = None, status: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_boms(assembly_item_id=assembly_item_id, status=status)}


@router.get("/boms/{bom_id}", dependencies=[_scoped("GET", "/api/v1/boms/{bom_id}", MFG_READ)], response_model=ManufacturingResponse)
async def get_bom(bom_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("bom", await svc.get_bom(bom_id))
    except ManufacturingError as exc:
        _raise(exc)


@router.post("/boms/{bom_id}/activate", dependencies=[_scoped("POST", "/api/v1/boms/{bom_id}/activate", MFG_WRITE)], response_model=ManufacturingResponse)
async def activate_bom(bom_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"bom": await svc.activate_bom(bom_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/boms/{bom_id}/revisions",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/boms/{bom_id}/revisions", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_revision(bom_id: str, payload: RevisionCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"revision": await svc.create_bom_revision(bom_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/boms/{bom_id}/revisions", dependencies=[_scoped("GET", "/api/v1/boms/{bom_id}/revisions", MFG_READ)], response_model=ManufacturingResponse)
async def list_revisions(bom_id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_bom_revisions(bom_id)}


@router.get(
    "/bom-revisions/{revision_id}", dependencies=[_scoped("GET", "/api/v1/bom-revisions/{revision_id}", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def get_revision(revision_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("revision", await svc.get_bom_revision(revision_id))
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/bom-revisions/{revision_id}", dependencies=[_scoped("PATCH", "/api/v1/bom-revisions/{revision_id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_revision(
    revision_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"revision": await svc.update_bom_revision(revision_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/bom-revisions/{revision_id}/activate",
    dependencies=[_scoped("POST", "/api/v1/bom-revisions/{revision_id}/activate", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def activate_revision(revision_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"revision": await svc.activate_bom_revision(revision_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/bom-revisions/{revision_id}/components",
    dependencies=[_scoped("GET", "/api/v1/bom-revisions/{revision_id}/components", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def list_components(revision_id: str, svc: ServiceDep, as_of: date | None = None) -> dict[str, Any]:
    return {"items": await svc.list_bom_components(revision_id, as_of=as_of)}


@router.post(
    "/bom-revisions/{revision_id}/components",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/bom-revisions/{revision_id}/components", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def add_component(revision_id: str, payload: ComponentCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"component": await svc.add_bom_component(revision_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/bom-components/{component_id}",
    dependencies=[_scoped("PATCH", "/api/v1/bom-components/{component_id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_component(
    component_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"component": await svc.update_bom_component(component_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.delete(
    "/bom-components/{component_id}",
    status_code=204,
    dependencies=[_scoped("DELETE", "/api/v1/bom-components/{component_id}", MFG_WRITE)],
)
async def delete_component(component_id: str, svc: ServiceDep) -> None:
    try:
        await svc.delete_bom_component(component_id)
    except ManufacturingError as exc:
        _raise(exc)


@router.put(
    "/bom-components/{component_id}/control",
    dependencies=[_scoped("PUT", "/api/v1/bom-components/{component_id}/control", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def put_control(component_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"control": await svc.upsert_component_control(component_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/bom-components/{component_id}/control",
    dependencies=[_scoped("GET", "/api/v1/bom-components/{component_id}/control", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def get_control(component_id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_component_controls(component_id)}


@router.get(
    "/assemblies/{assembly_id}/bom-inquiry",
    dependencies=[_scoped("GET", "/api/v1/assemblies/{assembly_id}/bom-inquiry", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def bom_inquiry(assembly_id: str, svc: ServiceDep, qty: str = "1", as_of: date | None = None) -> dict[str, Any]:
    try:
        return await svc.bom_inquiry(assembly_id, qty=qty, as_of=as_of)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/assemblies/{assembly_id}/costed-bom-inquiry",
    dependencies=[_scoped("GET", "/api/v1/assemblies/{assembly_id}/costed-bom-inquiry", MFG_COST_VIEW)],
    response_model=ManufacturingResponse,
)
async def costed_bom_inquiry(
    assembly_id: str, svc: ServiceDep, qty: str = "1", as_of: date | None = None
) -> dict[str, Any]:
    try:
        return await svc.costed_bom_inquiry(assembly_id, qty=qty, as_of=as_of)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/component-usage/where-used", dependencies=[_scoped("GET", "/api/v1/component-usage/where-used", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def where_used(svc: ServiceDep, component_item_id: str = Query(...)) -> dict[str, Any]:
    try:
        return await svc.where_used(component_item_id)
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assemblies/{assembly_id}/explode",
    dependencies=[_scoped("POST", "/api/v1/assemblies/{assembly_id}/explode", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def explode(assembly_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        lines = await svc.resolve_bom(
            assembly_id, qty_ordered=payload.model_dump(exclude_unset=True).get("qty") or 1, as_of=payload.model_dump(exclude_unset=True).get("as_of")
        )
        return {"lines": lines, "count": len(lines)}
    except ManufacturingError as exc:
        _raise(exc)


# =================================================================== routing / work centres ==
@router.post("/routings", status_code=201, dependencies=[_scoped("POST", "/api/v1/routings", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_routing(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"routing": await svc.create_routing(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/routings", dependencies=[_scoped("GET", "/api/v1/routings", MFG_READ)], response_model=ManufacturingResponse)
async def list_routings(svc: ServiceDep, item_id: str | None = None, status: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_routings(item_id=item_id, status=status)}


@router.get("/routings/{routing_id}", dependencies=[_scoped("GET", "/api/v1/routings/{routing_id}", MFG_READ)], response_model=ManufacturingResponse)
async def get_routing(routing_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("routing", await svc.get_routing(routing_id))
    except ManufacturingError as exc:
        _raise(exc)


@router.patch("/routings/{routing_id}", dependencies=[_scoped("PATCH", "/api/v1/routings/{routing_id}", MFG_WRITE)], response_model=ManufacturingResponse)
async def patch_routing(
    routing_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"routing": await svc.update_routing(routing_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/routings/{routing_id}/activate",
    dependencies=[_scoped("POST", "/api/v1/routings/{routing_id}/activate", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def activate_routing(routing_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"routing": await svc.activate_routing(routing_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/routings/{routing_id}/steps",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/routings/{routing_id}/steps", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def add_routing_step(routing_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"step": await svc.add_routing_step(routing_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch("/routing-steps/{step_id}", dependencies=[_scoped("PATCH", "/api/v1/routing-steps/{step_id}", MFG_WRITE)], response_model=ManufacturingResponse)
async def patch_routing_step(
    step_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"step": await svc.update_routing_step(step_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/routing-steps/{step_id}/charges",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/routing-steps/{step_id}/charges", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def add_step_charge(step_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"charge": await svc.add_routing_step_charge(step_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post("/work-centers", status_code=201, dependencies=[_scoped("POST", "/api/v1/work-centers", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_work_center(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"work_center": await svc.create_work_center(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/work-centers", dependencies=[_scoped("GET", "/api/v1/work-centers", MFG_READ)], response_model=ManufacturingResponse)
async def list_work_centers(svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_work_centers()}


@router.patch(
    "/work-centers/{work_center_id}",
    dependencies=[_scoped("PATCH", "/api/v1/work-centers/{work_center_id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_work_center(
    work_center_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"work_center": await svc.update_work_center(work_center_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-center-groups", status_code=201, dependencies=[_scoped("POST", "/api/v1/work-center-groups", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_work_center_group(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"group": await svc.create_work_center_group(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/work-center-groups", dependencies=[_scoped("GET", "/api/v1/work-center-groups", MFG_READ)], response_model=ManufacturingResponse)
async def list_work_center_groups(svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_work_center_groups()}


@router.post(
    "/work-center-calendars",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/work-center-calendars", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_calendar(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"calendar": await svc.create_work_center_calendar(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/work-center-calendars", dependencies=[_scoped("GET", "/api/v1/work-center-calendars", MFG_READ)], response_model=ManufacturingResponse)
async def list_calendars(svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_work_center_calendars()}


@router.put(
    "/work-center-calendars/{calendar_id}/days",
    dependencies=[_scoped("PUT", "/api/v1/work-center-calendars/{calendar_id}/days", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def put_calendar_days(calendar_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"days": await svc.upsert_calendar_days(calendar_id, payload.model_dump(exclude_unset=True).get("days") or [])}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/manufacturing-cost-templates",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/manufacturing-cost-templates", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_cost_template(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"template": await svc.create_cost_template(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/manufacturing-cost-templates", dependencies=[_scoped("GET", "/api/v1/manufacturing-cost-templates", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def list_cost_templates(svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_cost_templates()}


@router.post(
    "/manufacturing-cost-templates/{template_id}/lines",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/manufacturing-cost-templates/{template_id}/lines", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def add_cost_template_line(template_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"line": await svc.add_cost_template_line(template_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/manufacturing-preferences", dependencies=[_scoped("GET", "/api/v1/manufacturing-preferences", MFG_READ)], response_model=ManufacturingResponse)
async def get_preferences(svc: ServiceDep) -> dict[str, Any]:
    return await svc.get_preferences()


@router.patch(
    "/manufacturing-preferences", dependencies=[_scoped("PATCH", "/api/v1/manufacturing-preferences", MFG_ADMIN)],
    response_model=ManufacturingResponse,
)
async def patch_preferences(
    payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return await svc.update_preferences(body, expected_version=expected)
    except ManufacturingError as exc:
        _raise(exc)


# =================================================================== work orders ============
@router.post("/work-orders", status_code=201, dependencies=[_scoped("POST", "/api/v1/work-orders", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_work_order(payload: WorkOrderCreate, svc: ServiceDep, principal: PrincipalDep) -> dict[str, Any]:
    if payload.model_dump(exclude_unset=True).get("compat_override") and COMPAT_OVERRIDE not in principal.scopes:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "FORBIDDEN_SCOPE",
                "message": "compatibility override requires manufacturing.compat.override",
            },
        )
    try:
        return {"work_order": await svc.create_work_order(payload.model_dump(exclude_none=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/work-orders", dependencies=[_scoped("GET", "/api/v1/work-orders", MFG_READ)], response_model=ManufacturingResponse)
async def list_work_orders(
    svc: ServiceDep,
    status: str | None = None,
    assembly_item_id: str | None = None,
    external_sales_ref: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return {
        "items": await svc.list_work_orders(
            status=status,
            assembly_item_id=assembly_item_id,
            external_sales_ref=external_sales_ref,
            limit=limit,
            offset=offset,
        )
    }


@router.get(
    "/work-orders/{work_order_id}", dependencies=[_scoped("GET", "/api/v1/work-orders/{work_order_id}", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def get_work_order(work_order_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("work_order", await svc.get_work_order(work_order_id))
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/work-orders/{work_order_id}", dependencies=[_scoped("PATCH", "/api/v1/work-orders/{work_order_id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_work_order(
    work_order_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"work_order": await svc.update_work_order(work_order_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/firm",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/firm", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def firm_work_order(work_order_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"work_order": await svc.firm_work_order(work_order_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/release",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/release", MFG_RELEASE)],
    response_model=ManufacturingResponse,
)
async def release_work_order(work_order_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    body = payload.model_dump(exclude_none=True) if payload is not None else {}
    try:
        return {"work_order": await svc.release_work_order(work_order_id, wip_location_id=body.get("wip_location_id"))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/issue",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/issue", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def issue_components(work_order_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.issue_components(work_order_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/complete",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/complete", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def complete_work_order(work_order_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.complete_work_order(work_order_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/backflush",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/backflush", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def backflush_work_order(work_order_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return await svc.backflush_work_order(work_order_id, payload.model_dump(exclude_unset=True) if payload else {})
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/close",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/close", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def close_work_order(work_order_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"work_order": await svc.close_work_order(work_order_id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/void",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/void", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def void_work_order(work_order_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        reason = (payload.reason if payload and payload.reason else "") or ""
        return {"work_order": await svc.void_work_order(work_order_id, reason=reason)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{work_order_id}/reopen",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{work_order_id}/reopen", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def reopen_work_order(work_order_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        reason = (payload.reason if payload and payload.reason else "") or ""
        return {"work_order": await svc.reopen_work_order(work_order_id, reason=reason)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/work-orders/{work_order_id}/components",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{work_order_id}/components", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def work_order_components(work_order_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        work_order = await svc.get_work_order(work_order_id)
    except ManufacturingError as exc:
        _raise(exc)
    return {"items": work_order["components"]}


@router.get(
    "/work-orders/{work_order_id}/components/pick-requirements",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{work_order_id}/components/pick-requirements", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def pick_requirements(work_order_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.pick_requirements(work_order_id)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/work-orders/{work_order_id}/operations",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{work_order_id}/operations", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def work_order_operations(work_order_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        work_order = await svc.get_work_order(work_order_id)
    except ManufacturingError as exc:
        _raise(exc)
    return {"items": work_order["operations"]}


@router.post(
    "/work-order-operations/{operation_id}/complete",
    dependencies=[_scoped("POST", "/api/v1/work-order-operations/{operation_id}/complete", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def complete_operation(operation_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"completion": await svc.add_operation_completion(operation_id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/work-orders/{work_order_id}/wip-balance",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{work_order_id}/wip-balance", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def wip_balance(work_order_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.get_wip_balance(work_order_id)
    except ManufacturingError as exc:
        _raise(exc)


# =================================================================== WIP / build / unbuild ====
@router.get(
    "/wip-transactions/{wip_transaction_id}",
    dependencies=[_scoped("GET", "/api/v1/wip-transactions/{wip_transaction_id}", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def get_wip_transaction(wip_transaction_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.get_wip_transaction(wip_transaction_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/wip-transactions/{wip_transaction_id}/reverse",
    dependencies=[_scoped("POST", "/api/v1/wip-transactions/{wip_transaction_id}/reverse", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def reverse_wip_transaction(
    wip_transaction_id: str, svc: ServiceDep, payload: Body | None = None
) -> dict[str, Any]:
    try:
        return {
            "wip_transaction": await svc.reverse_wip_transaction(
                wip_transaction_id, payload.model_dump(exclude_unset=True) if payload else {}
            )
        }
    except ManufacturingError as exc:
        _raise(exc)


@router.post("/assembly-builds", status_code=201, dependencies=[_scoped("POST", "/api/v1/assembly-builds", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_build(payload: BuildCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"build": await svc.create_build(payload.model_dump(exclude_none=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/assembly-builds", dependencies=[_scoped("GET", "/api/v1/assembly-builds", MFG_READ)], response_model=ManufacturingResponse)
async def list_builds(svc: ServiceDep, assembly_item_id: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_builds(assembly_item_id=assembly_item_id)}


@router.get(
    "/assembly-builds/{build_id}", dependencies=[_scoped("GET", "/api/v1/assembly-builds/{build_id}", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def get_build(build_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"build": await svc.get_build(build_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-builds/{build_id}/post",
    dependencies=[_scoped("POST", "/api/v1/assembly-builds/{build_id}/post", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def post_build(build_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"build": await svc.post_build(build_id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-builds/{build_id}/reverse",
    dependencies=[_scoped("POST", "/api/v1/assembly-builds/{build_id}/reverse", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def reverse_build(build_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"build": await svc.reverse_build(build_id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-unbuilds", status_code=201, dependencies=[_scoped("POST", "/api/v1/assembly-unbuilds", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_unbuild(payload: UnbuildCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.create_unbuild(payload.model_dump(exclude_none=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/assembly-unbuilds", dependencies=[_scoped("GET", "/api/v1/assembly-unbuilds", MFG_READ)], response_model=ManufacturingResponse)
async def list_unbuilds(svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_unbuilds()}


@router.get(
    "/assembly-unbuilds/{unbuild_id}", dependencies=[_scoped("GET", "/api/v1/assembly-unbuilds/{unbuild_id}", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def get_unbuild(unbuild_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.get_unbuild(unbuild_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-unbuilds/{unbuild_id}/post",
    dependencies=[_scoped("POST", "/api/v1/assembly-unbuilds/{unbuild_id}/post", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def post_unbuild(unbuild_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.post_unbuild(unbuild_id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-unbuilds/{unbuild_id}/reverse",
    dependencies=[_scoped("POST", "/api/v1/assembly-unbuilds/{unbuild_id}/reverse", UNBUILD_DISPOSE)],
    response_model=ManufacturingResponse,
)
async def reverse_unbuild(unbuild_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.reverse_unbuild(unbuild_id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


# =================================================================== outsourced =============
@router.post(
    "/outsourced-operations",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_outsourced_operation(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"operation": await svc.create_outsourced_operation(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/outsourced-operations", dependencies=[_scoped("GET", "/api/v1/outsourced-operations", MFG_READ)], response_model=ManufacturingResponse)
async def list_outsourced_operations(svc: ServiceDep, status: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_outsourced_operations(status=status)}


@router.post(
    "/outsourced-operations/{operation_id}/create-po",
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations/{operation_id}/create-po", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_outsourced_po(operation_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.create_outsourced_po(operation_id, payload.model_dump(exclude_unset=True))
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/outsourced-operations/{operation_id}/receive",
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations/{operation_id}/receive", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def receive_outsourced_operation(operation_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.receive_outsourced_operation(operation_id, payload.model_dump(exclude_unset=True))
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/outsourced-operations/{operation_id}/close",
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations/{operation_id}/close", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def close_outsourced_operation(operation_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"operation": await svc.close_outsourced_operation(operation_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/outsourced-operations/consolidate",
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations/consolidate", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def consolidate_outsourced(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.consolidate_outsourced_operations(payload.model_dump(exclude_unset=True))
    except ManufacturingError as exc:
        _raise(exc)


# =================================================================== ECO ====================
@router.post("/ecos", status_code=201, dependencies=[_scoped("POST", "/api/v1/ecos", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_eco(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.create_eco(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/ecos", dependencies=[_scoped("GET", "/api/v1/ecos", MFG_READ)], response_model=ManufacturingResponse)
async def list_ecos(svc: ServiceDep, status: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_ecos(status=status)}


@router.get("/ecos/{eco_id}", dependencies=[_scoped("GET", "/api/v1/ecos/{eco_id}", MFG_READ)], response_model=ManufacturingResponse)
async def get_eco(eco_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.get_eco(eco_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post("/ecos/{eco_id}/submit", dependencies=[_scoped("POST", "/api/v1/ecos/{eco_id}/submit", MFG_WRITE)], response_model=ManufacturingResponse)
async def submit_eco(eco_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.submit_eco(eco_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post("/ecos/{eco_id}/approve", dependencies=[_scoped("POST", "/api/v1/ecos/{eco_id}/approve", MFG_APPROVE)], response_model=ManufacturingResponse)
async def approve_eco(eco_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.approve_eco(eco_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post("/ecos/{eco_id}/implement", dependencies=[_scoped("POST", "/api/v1/ecos/{eco_id}/implement", MFG_APPROVE)], response_model=ManufacturingResponse)
async def implement_eco(eco_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.implement_eco(eco_id)}
    except ManufacturingError as exc:
        _raise(exc)


# =================================================================== scheduling / capacity ==
@router.post("/scheduling-runs", status_code=201, dependencies=[_scoped("POST", "/api/v1/scheduling-runs", MFG_WRITE)], response_model=ManufacturingResponse)
async def create_scheduling_run(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"scheduling_run": await svc.create_scheduling_run(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/scheduling-runs/{run_id}", dependencies=[_scoped("GET", "/api/v1/scheduling-runs/{run_id}", MFG_READ)], response_model=ManufacturingResponse)
async def get_scheduling_run(run_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"scheduling_run": await svc.get_scheduling_run(run_id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/scheduling-runs/{run_id}/scheduled-operations",
    dependencies=[_scoped("GET", "/api/v1/scheduling-runs/{run_id}/scheduled-operations", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def list_scheduled_operations(run_id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_scheduled_operations(run_id)}


@router.post(
    "/scheduling-runs/{run_id}/apply",
    dependencies=[_scoped("POST", "/api/v1/scheduling-runs/{run_id}/apply", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def apply_scheduling_run(run_id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return await svc.apply_scheduling_run(run_id, payload.model_dump(exclude_unset=True) if payload else {})
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/capacity-plans", dependencies=[_scoped("GET", "/api/v1/capacity-plans", MFG_READ)], response_model=ManufacturingResponse)
async def capacity_plans(svc: ServiceDep, work_center_id: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_capacity_plans(work_center_id=work_center_id)}


@router.get("/work-center-loads", dependencies=[_scoped("GET", "/api/v1/work-center-loads", MFG_READ)], response_model=ManufacturingResponse)
async def work_center_loads(svc: ServiceDep) -> dict[str, Any]:
    return {
        "items": await svc._all(
            "SELECT * FROM manufacturing.work_center_load WHERE tenant_id = :tenant_id ORDER BY load_date LIMIT 1000"
        )
    }


# =================================================================== available-to-build ====
@router.get("/available-to-build", dependencies=[_scoped("GET", "/api/v1/available-to-build", MFG_READ)], response_model=ManufacturingResponse)
async def available_to_build(
    svc: ServiceDep,
    item_id: str = Query(...),
    location_id: str | None = None,
    as_of: date | None = None,
    level_mode: str | None = None,
) -> dict[str, Any]:
    try:
        return await svc.available_to_build(item_id, location_id=location_id, as_of=as_of, level_mode=level_mode)
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/available-to-build/calculate", dependencies=[_scoped("POST", "/api/v1/available-to-build/calculate", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def calculate_available_to_build(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    items = body.get("items") or [{"item_id": body.get("item_id")}]
    results = []
    for item in items:
        try:
            results.append(
                await svc.available_to_build(
                    item.get("item_id"), location_id=body.get("location_id"), as_of=body.get("as_of")
                )
            )
        except ManufacturingError as exc:
            results.append({"item_id": item.get("item_id"), "error": exc.message})
    return {"results": results}


# =================================================================== compatibility ==========
@router.get(
    "/manufacturing/condition-codes", dependencies=[_scoped("GET", "/api/v1/manufacturing/condition-codes", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def list_condition_codes(svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_condition_codes()}


@router.post(
    "/manufacturing/condition-codes",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/manufacturing/condition-codes", MFG_ADMIN)],
    response_model=ManufacturingResponse,
)
async def create_condition_code(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    return {"condition": await svc.create_condition_code(payload.model_dump(exclude_unset=True))}


@router.patch(
    "/manufacturing/condition-codes/{condition_id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/condition-codes/{condition_id}", MFG_ADMIN)],
    response_model=ManufacturingResponse,
)
async def patch_condition_code(
    condition_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"condition": await svc.update_condition_code(condition_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


_LIBRARIES = "/manufacturing/attribute-libraries"


def _library_scope(method: str, suffix: str = "") -> list[Any]:
    return [_scoped(method, "/api/v1" + _LIBRARIES + suffix, COMPAT_MANAGE)]


def _libraries(svc: ManufacturingService) -> AttributeLibraries:
    return AttributeLibraries(svc.session, svc.tenant_id, svc.actor_id)


@router.get(_LIBRARIES, dependencies=_library_scope("GET"), response_model=lib_schema.LibraryCatalog)
async def attribute_libraries(svc: ServiceDep) -> dict[str, Any]:
    """List built-in templates and the company's current installations, including private templates."""
    return {
        "templates": [{"code": k, **v.model_dump()} for k, v in TEMPLATES.items()],
        "installed": await _libraries(svc).revisions(),
    }


@router.get(
    _LIBRARIES + "/effective",
    dependencies=_library_scope("GET", "/effective"),
    response_model=lib_schema.EffectiveAttributes,
)
async def effective_attributes(
    svc: ServiceDep, item_id: UUID | None = None, category_id: UUID | None = None, item_type_code: str | None = None
) -> dict[str, Any]:
    """Resolve an item or preview a category before item creation, including inherited field sources."""
    return await LibraryItems(svc.session, svc.tenant_id).effective(
        item_id=item_id, category_id=category_id, item_type_code=item_type_code
    )


@router.get(
    _LIBRARIES + "/{code}/history",
    dependencies=_library_scope("GET", "/{code}/history"),
    response_model=lib_schema.LibraryHistory,
)
async def library_history(code: Code, svc: ServiceDep) -> dict[str, Any]:
    """Return installation history for one library, latest first."""
    return {"items": await _libraries(svc).revisions(code, current=False)}


@router.post(
    _LIBRARIES + "/preview", dependencies=_library_scope("POST", "/preview"), response_model=lib_schema.LibraryPreview
)
async def preview_library(payload: LibrarySelection, svc: ServiceDep) -> dict[str, Any]:
    """Review category impact, new definitions and retained settings without making changes."""
    return await _libraries(svc).preview(payload)


@router.post(
    _LIBRARIES + "/apply", dependencies=_library_scope("POST", "/apply"), response_model=lib_schema.LibraryReceipt
)
async def apply_library(payload: ApplyLibrary, svc: ServiceDep) -> dict[str, Any]:
    """Apply the reviewed selection and preview token atomically. Preview again on HTTP 412."""
    return await _libraries(svc).apply(payload)


@router.get(
    "/manufacturing/compat/attributes",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/attributes", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def list_attributes(svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_attribute_defs()}


@router.post(
    "/manufacturing/compat/attributes",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/attributes", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def create_attribute(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    return {"attribute": await svc.create_attribute_def(payload.model_dump(exclude_unset=True))}


@router.patch(
    "/manufacturing/compat/attributes/{attribute_id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/attributes/{attribute_id}", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def patch_attribute(
    attribute_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"attribute": await svc.update_attribute_def(attribute_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/items/{item_id}/compat-attributes",
    dependencies=[_scoped("GET", "/api/v1/items/{item_id}/compat-attributes", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def get_item_attributes(item_id: str, svc: ServiceDep) -> dict[str, Any]:
    return await svc.get_item_attributes(item_id)


@router.put(
    "/items/{item_id}/compat-attributes",
    dependencies=[_scoped("PUT", "/api/v1/items/{item_id}/compat-attributes", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def put_item_attributes(item_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.set_item_attributes(item_id, payload.model_dump(exclude_unset=True).get("values") or [])}


@router.get(
    "/manufacturing/compat/rule-sets",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/rule-sets", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def list_rule_sets(svc: ServiceDep, status: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_rule_sets(status=status)}


@router.post(
    "/manufacturing/compat/rule-sets",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/rule-sets", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def create_rule_set(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    return {"rule_set": await svc.create_rule_set(payload.model_dump(exclude_unset=True))}


@router.get(
    "/manufacturing/compat/rule-sets/{rule_set_id}",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def get_rule_set(rule_set_id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("rule_set", await svc.get_rule_set(rule_set_id))
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/manufacturing/compat/rule-sets/{rule_set_id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def patch_rule_set(
    rule_set_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"rule_set": await svc.update_rule_set(rule_set_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/manufacturing/compat/rule-sets/{rule_set_id}/activate",
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/activate", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def activate_rule_set(rule_set_id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"rule_set": await svc.activate_rule_set(rule_set_id)}


@router.post(
    "/manufacturing/compat/rule-sets/{rule_set_id}/retire",
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/retire", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def retire_rule_set(rule_set_id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"rule_set": await svc.retire_rule_set(rule_set_id)}


@router.post(
    "/manufacturing/compat/rule-sets/{rule_set_id}/rules",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/rules", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def add_rule(rule_set_id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    return {"rule": await svc.add_rule(rule_set_id, payload.model_dump(exclude_unset=True))}


@router.patch(
    "/manufacturing/compat/rules/{rule_id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/rules/{rule_id}", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def patch_rule(
    rule_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"rule": await svc.update_rule(rule_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/manufacturing/compat/slots", dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/slots", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def list_slots(svc: ServiceDep, assembly_item_id: str | None = None) -> dict[str, Any]:
    return {"items": await svc.list_slots(assembly_item_id=assembly_item_id)}


@router.post(
    "/manufacturing/compat/slots",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/slots", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def create_slot(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    return {"slot": await svc.create_slot(payload.model_dump(exclude_unset=True))}


@router.patch(
    "/manufacturing/compat/slots/{slot_id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/slots/{slot_id}", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def patch_slot(
    slot_id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"slot": await svc.update_slot(slot_id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/manufacturing/configurations/validate",
    dependencies=[_scoped("POST", "/api/v1/manufacturing/configurations/validate", COMPAT_VALIDATE)],
    response_model=ManufacturingResponse,
)
async def validate_configuration(
    payload: ConfigurationValidate, svc: ServiceDep, principal: PrincipalDep
) -> dict[str, Any]:
    if payload.override and COMPAT_OVERRIDE not in principal.scopes:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "FORBIDDEN_SCOPE",
                "message": "compatibility override requires manufacturing.compat.override",
            },
        )
    try:
        return await svc.validate_configuration(payload.model_dump(exclude_none=True))
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/manufacturing/configurations/simulate",
    dependencies=[_scoped("POST", "/api/v1/manufacturing/configurations/simulate", COMPAT_VALIDATE)],
    response_model=ManufacturingResponse,
)
async def simulate_configuration(payload: ConfigurationValidate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.validate_configuration(payload.model_dump(exclude_none=True), simulate=True)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/manufacturing/configurations/{configuration_id}",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/configurations/{configuration_id}", COMPAT_VALIDATE)],
    response_model=ManufacturingResponse,
)
async def get_configuration(configuration_id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"configuration": await svc.get_compat_configuration(configuration_id)}


@router.get(
    "/manufacturing/configurations",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/configurations", COMPAT_VALIDATE)],
    response_model=ManufacturingResponse,
)
async def list_configurations(
    svc: ServiceDep, assembly_item_id: str | None = None, result: str | None = None
) -> dict[str, Any]:
    return {"items": await svc.list_compat_configurations(assembly_item_id=assembly_item_id, result=result)}


@router.get(
    "/manufacturing/compat/report",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/report", COMPAT_VALIDATE)],
    response_model=ManufacturingResponse,
)
async def compat_report(svc: ServiceDep, assembly_item_id: str | None = None) -> dict[str, Any]:
    return await svc.compat_report(assembly_item_id=assembly_item_id)


# =================================================================== canonical surface gaps ====
# Genuine FS-09 declared operations without a legacy spelling (implemented on the existing service;
# no schema changes). Scopes/status codes mirror the declared aggregate contract.
@router.get(
    "/manufacturing/compat/attributes/{id}",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/attributes/{id}", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def get_compat_attribute(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("attribute", await svc.get_attribute_def(id))
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/manufacturing/compat/rule-sets/{id}/rules",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/rule-sets/{id}/rules", COMPAT_MANAGE)],
    response_model=ManufacturingResponse,
)
async def get_compat_rule_set_rules(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"items": await svc.list_rule_set_rules(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.delete(
    "/manufacturing/compat/rule-sets/{id}",
    status_code=204,
    dependencies=[_scoped("DELETE", "/api/v1/manufacturing/compat/rule-sets/{id}", COMPAT_MANAGE)],
)
async def delete_compat_rule_set(id: str, svc: ServiceDep) -> None:
    try:
        await svc.delete_rule_set(id)
    except ManufacturingError as exc:
        _raise(exc)


@router.delete(
    "/manufacturing/compat/rules/{id}",
    status_code=204,
    dependencies=[_scoped("DELETE", "/api/v1/manufacturing/compat/rules/{id}", COMPAT_MANAGE)],
)
async def delete_compat_rule(id: str, svc: ServiceDep) -> None:
    try:
        await svc.delete_rule(id)
    except ManufacturingError as exc:
        _raise(exc)


@router.get("/ecos/{id}/lines", dependencies=[_scoped("GET", "/api/v1/ecos/{id}/lines", MFG_READ)], response_model=ManufacturingResponse)
async def get_eco_lines(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"items": await svc.list_eco_lines(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/work-order-operations/{id}/completions",
    dependencies=[_scoped("GET", "/api/v1/work-order-operations/{id}/completions", MFG_READ)],
    response_model=ManufacturingResponse,
)
async def get_operation_completions(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"items": await svc.list_operation_completions(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch("/boms/{id}", dependencies=[_scoped("PATCH", "/api/v1/boms/{id}", MFG_WRITE)], response_model=ManufacturingResponse)
async def patch_bom(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"bom": await svc.update_bom(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/routing-step-charges/{id}", dependencies=[_scoped("PATCH", "/api/v1/routing-step-charges/{id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_routing_step_charge(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"charge": await svc.update_routing_step_charge(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/work-order-components/{id}", dependencies=[_scoped("PATCH", "/api/v1/work-order-components/{id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_work_order_component(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"component": await svc.update_work_order_component(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/work-order-operations/{id}", dependencies=[_scoped("PATCH", "/api/v1/work-order-operations/{id}", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def patch_work_order_operation(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"operation": await svc.update_work_order_operation(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-builds/{id}/unbuild",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/assembly-builds/{id}/unbuild", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def post_assembly_build_unbuild(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.create_unbuild_from_build(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/wip-transactions", status_code=201, dependencies=[_scoped("POST", "/api/v1/wip-transactions", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def create_wip_transaction(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.create_wip_transaction(payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/wip-transactions/{id}/post", dependencies=[_scoped("POST", "/api/v1/wip-transactions/{id}/post", MFG_POST)],
    response_model=ManufacturingResponse,
)
async def post_wip_transaction(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.post_wip_transaction(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/mass-create",
    status_code=201,
    dependencies=[_scoped("POST", "/api/v1/work-orders/mass-create", MFG_WRITE)],
    response_model=ManufacturingResponse,
)
async def mass_create_work_orders(payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.mass_create_work_orders(payload.model_dump(exclude_unset=True))
    except ManufacturingError as exc:
        _raise(exc)


# =================================================================== canonical {id} aliases ==
# Behaviour-preserving canonical `{id}` spellings of the resource-specific routes above (FS-09
# declared surface); both spellings stay mounted for contract-first/legacy consumers.
@router.delete(
    "/bom-components/{id}",
    dependencies=[_scoped("DELETE", "/api/v1/bom-components/{id}", "manufacturing.write")],
    status_code=204,
)
async def delete_bom_components_id_alias(id: str, svc: ServiceDep) -> None:
    try:
        await svc.delete_bom_component(id)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/assemblies/{id}",
    dependencies=[_scoped("GET", "/api/v1/assemblies/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_assemblies_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("assembly", await svc.get_assembly_item(id))
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/assemblies/{id}/bom-inquiry",
    dependencies=[_scoped("GET", "/api/v1/assemblies/{id}/bom-inquiry", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_assemblies_id_bom_inquiry_alias(
    id: str, svc: ServiceDep, qty: str = "1", as_of: date | None = None
) -> dict[str, Any]:
    try:
        return await svc.bom_inquiry(id, qty=qty, as_of=as_of)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/assemblies/{id}/costed-bom-inquiry",
    dependencies=[_scoped("GET", "/api/v1/assemblies/{id}/costed-bom-inquiry", "manufacturing.cost.view")],
    response_model=ManufacturingResponse,
)
async def get_assemblies_id_costed_bom_inquiry_alias(
    id: str, svc: ServiceDep, qty: str = "1", as_of: date | None = None
) -> dict[str, Any]:
    try:
        return await svc.costed_bom_inquiry(id, qty=qty, as_of=as_of)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/assembly-unbuilds/{id}",
    dependencies=[_scoped("GET", "/api/v1/assembly-unbuilds/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_assembly_unbuilds_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.get_unbuild(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/bom-components/{id}/control",
    dependencies=[_scoped("GET", "/api/v1/bom-components/{id}/control", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_bom_components_id_control_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_component_controls(id)}


@router.get(
    "/bom-revisions/{id}",
    dependencies=[_scoped("GET", "/api/v1/bom-revisions/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_bom_revisions_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("revision", await svc.get_bom_revision(id))
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/bom-revisions/{id}/components",
    dependencies=[_scoped("GET", "/api/v1/bom-revisions/{id}/components", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_bom_revisions_id_components_alias(id: str, svc: ServiceDep, as_of: date | None = None) -> dict[str, Any]:
    return {"items": await svc.list_bom_components(id, as_of=as_of)}


@router.get(
    "/boms/{id}",
    dependencies=[_scoped("GET", "/api/v1/boms/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_boms_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("bom", await svc.get_bom(id))
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/boms/{id}/revisions",
    dependencies=[_scoped("GET", "/api/v1/boms/{id}/revisions", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_boms_id_revisions_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_bom_revisions(id)}


@router.get(
    "/manufacturing/compat/rule-sets/{id}",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/compat/rule-sets/{id}", "manufacturing.compat.manage")],
    response_model=ManufacturingResponse,
)
async def get_manufacturing_compat_rule_sets_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("rule_set", await svc.get_rule_set(id))
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/manufacturing/configurations/{id}",
    dependencies=[_scoped("GET", "/api/v1/manufacturing/configurations/{id}", "manufacturing.compat.validate")],
    response_model=ManufacturingResponse,
)
async def get_manufacturing_configurations_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"configuration": await svc.get_compat_configuration(id)}


@router.get(
    "/routings/{id}",
    dependencies=[_scoped("GET", "/api/v1/routings/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_routings_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("routing", await svc.get_routing(id))
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/scheduling-runs/{id}",
    dependencies=[_scoped("GET", "/api/v1/scheduling-runs/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_scheduling_runs_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"scheduling_run": await svc.get_scheduling_run(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/scheduling-runs/{id}/scheduled-operations",
    dependencies=[_scoped("GET", "/api/v1/scheduling-runs/{id}/scheduled-operations", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_scheduling_runs_id_scheduled_operations_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"items": await svc.list_scheduled_operations(id)}


@router.get(
    "/wip-transactions/{id}",
    dependencies=[_scoped("GET", "/api/v1/wip-transactions/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_wip_transactions_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.get_wip_transaction(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/work-orders/{id}",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{id}", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_work_orders_id_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return _versioned("work_order", await svc.get_work_order(id))
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/work-orders/{id}/components",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{id}/components", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_work_orders_id_components_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        work_order = await svc.get_work_order(id)
    except ManufacturingError as exc:
        _raise(exc)
    return {"items": work_order["components"]}


@router.get(
    "/work-orders/{id}/components/pick-requirements",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{id}/components/pick-requirements", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_work_orders_id_components_pick_requirements_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.pick_requirements(id)
    except ManufacturingError as exc:
        _raise(exc)


@router.get(
    "/work-orders/{id}/operations",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{id}/operations", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_work_orders_id_operations_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        work_order = await svc.get_work_order(id)
    except ManufacturingError as exc:
        _raise(exc)
    return {"items": work_order["operations"]}


@router.get(
    "/work-orders/{id}/wip-balance",
    dependencies=[_scoped("GET", "/api/v1/work-orders/{id}/wip-balance", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def get_work_orders_id_wip_balance_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.get_wip_balance(id)
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/assemblies/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/assemblies/{id}", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def patch_assemblies_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"assembly": await svc.update_assembly_item(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/bom-components/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/bom-components/{id}", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def patch_bom_components_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"component": await svc.update_bom_component(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/bom-revisions/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/bom-revisions/{id}", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def patch_bom_revisions_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"revision": await svc.update_bom_revision(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/manufacturing/compat/attributes/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/attributes/{id}", "manufacturing.compat.manage")],
    response_model=ManufacturingResponse,
)
async def patch_manufacturing_compat_attributes_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"attribute": await svc.update_attribute_def(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/manufacturing/compat/rule-sets/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/rule-sets/{id}", "manufacturing.compat.manage")],
    response_model=ManufacturingResponse,
)
async def patch_manufacturing_compat_rule_sets_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"rule_set": await svc.update_rule_set(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/manufacturing/compat/rules/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/rules/{id}", "manufacturing.compat.manage")],
    response_model=ManufacturingResponse,
)
async def patch_manufacturing_compat_rules_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"rule": await svc.update_rule(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/manufacturing/compat/slots/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/compat/slots/{id}", "manufacturing.compat.manage")],
    response_model=ManufacturingResponse,
)
async def patch_manufacturing_compat_slots_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"slot": await svc.update_slot(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/manufacturing/condition-codes/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/manufacturing/condition-codes/{id}", "manufacturing.unbuild.dispose")],
    response_model=ManufacturingResponse,
)
async def patch_manufacturing_condition_codes_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"condition": await svc.update_condition_code(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/routing-steps/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/routing-steps/{id}", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def patch_routing_steps_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"step": await svc.update_routing_step(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/routings/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/routings/{id}", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def patch_routings_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"routing": await svc.update_routing(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/work-centers/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/work-centers/{id}", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def patch_work_centers_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"work_center": await svc.update_work_center(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.patch(
    "/work-orders/{id}",
    dependencies=[_scoped("PATCH", "/api/v1/work-orders/{id}", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def patch_work_orders_id_alias(
    id: str, payload: Body, svc: ServiceDep, if_match: IfMatch = None
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    try:
        expected = _expected_version(if_match, body)
        return {"work_order": await svc.update_work_order(id, body, expected_version=expected)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assemblies/{id}/explode",
    dependencies=[_scoped("POST", "/api/v1/assemblies/{id}/explode", "manufacturing.read")],
    response_model=ManufacturingResponse,
)
async def post_assemblies_id_explode_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        lines = await svc.resolve_bom(
            id, qty_ordered=payload.model_dump(exclude_unset=True).get("qty") or 1, as_of=payload.model_dump(exclude_unset=True).get("as_of")
        )
        return {"lines": lines, "count": len(lines)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-builds/{id}/post",
    dependencies=[_scoped("POST", "/api/v1/assembly-builds/{id}/post", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_assembly_builds_id_post_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"build": await svc.post_build(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-builds/{id}/reverse",
    dependencies=[_scoped("POST", "/api/v1/assembly-builds/{id}/reverse", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_assembly_builds_id_reverse_alias(
    id: str, svc: ServiceDep, payload: Body | None = None
) -> dict[str, Any]:
    try:
        return {"build": await svc.reverse_build(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-unbuilds/{id}/post",
    dependencies=[_scoped("POST", "/api/v1/assembly-unbuilds/{id}/post", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_assembly_unbuilds_id_post_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.post_unbuild(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/assembly-unbuilds/{id}/reverse",
    dependencies=[_scoped("POST", "/api/v1/assembly-unbuilds/{id}/reverse", "manufacturing.unbuild.dispose")],
    response_model=ManufacturingResponse,
)
async def post_assembly_unbuilds_id_reverse_alias(
    id: str, svc: ServiceDep, payload: Body | None = None
) -> dict[str, Any]:
    try:
        return {"unbuild": await svc.reverse_unbuild(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/bom-revisions/{id}/activate",
    dependencies=[_scoped("POST", "/api/v1/bom-revisions/{id}/activate", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_bom_revisions_id_activate_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"revision": await svc.activate_bom_revision(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/bom-revisions/{id}/components",
    dependencies=[_scoped("POST", "/api/v1/bom-revisions/{id}/components", "manufacturing.write")],
    status_code=201,
    response_model=ManufacturingResponse,
)
async def post_bom_revisions_id_components_alias(id: str, payload: ComponentCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"component": await svc.add_bom_component(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/boms/{id}/revisions",
    dependencies=[_scoped("POST", "/api/v1/boms/{id}/revisions", "manufacturing.write")],
    status_code=201,
    response_model=ManufacturingResponse,
)
async def post_boms_id_revisions_alias(id: str, payload: RevisionCreate, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"revision": await svc.create_bom_revision(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/ecos/{id}/approve",
    dependencies=[_scoped("POST", "/api/v1/ecos/{id}/approve", "manufacturing.approve")],
    response_model=ManufacturingResponse,
)
async def post_ecos_id_approve_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.approve_eco(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/ecos/{id}/implement",
    dependencies=[_scoped("POST", "/api/v1/ecos/{id}/implement", "manufacturing.approve")],
    response_model=ManufacturingResponse,
)
async def post_ecos_id_implement_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.implement_eco(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/ecos/{id}/submit",
    dependencies=[_scoped("POST", "/api/v1/ecos/{id}/submit", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_ecos_id_submit_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"eco": await svc.submit_eco(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/manufacturing-cost-templates/{id}/lines",
    dependencies=[_scoped("POST", "/api/v1/manufacturing-cost-templates/{id}/lines", "manufacturing.write")],
    status_code=201,
    response_model=ManufacturingResponse,
)
async def post_manufacturing_cost_templates_id_lines_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"line": await svc.add_cost_template_line(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/manufacturing/compat/rule-sets/{id}/activate",
    dependencies=[
        _scoped("POST", "/api/v1/manufacturing/compat/rule-sets/{id}/activate", "manufacturing.compat.manage")
    ],
    response_model=ManufacturingResponse,
)
async def post_manufacturing_compat_rule_sets_id_activate_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"rule_set": await svc.activate_rule_set(id)}


@router.post(
    "/manufacturing/compat/rule-sets/{id}/retire",
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/rule-sets/{id}/retire", "manufacturing.compat.manage")],
    response_model=ManufacturingResponse,
)
async def post_manufacturing_compat_rule_sets_id_retire_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    return {"rule_set": await svc.retire_rule_set(id)}


@router.post(
    "/manufacturing/compat/rule-sets/{id}/rules",
    dependencies=[_scoped("POST", "/api/v1/manufacturing/compat/rule-sets/{id}/rules", "manufacturing.compat.manage")],
    status_code=201,
    response_model=ManufacturingResponse,
)
async def post_manufacturing_compat_rule_sets_id_rules_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    return {"rule": await svc.add_rule(id, payload.model_dump(exclude_unset=True))}


@router.post(
    "/outsourced-operations/{id}/close",
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations/{id}/close", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_outsourced_operations_id_close_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"operation": await svc.close_outsourced_operation(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/outsourced-operations/{id}/create-po",
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations/{id}/create-po", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_outsourced_operations_id_create_po_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.create_outsourced_po(id, payload.model_dump(exclude_unset=True))
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/outsourced-operations/{id}/receive",
    dependencies=[_scoped("POST", "/api/v1/outsourced-operations/{id}/receive", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_outsourced_operations_id_receive_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return await svc.receive_outsourced_operation(id, payload.model_dump(exclude_unset=True))
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/routing-steps/{id}/charges",
    dependencies=[_scoped("POST", "/api/v1/routing-steps/{id}/charges", "manufacturing.write")],
    status_code=201,
    response_model=ManufacturingResponse,
)
async def post_routing_steps_id_charges_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"charge": await svc.add_routing_step_charge(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/routings/{id}/activate",
    dependencies=[_scoped("POST", "/api/v1/routings/{id}/activate", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_routings_id_activate_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"routing": await svc.activate_routing(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/routings/{id}/steps",
    dependencies=[_scoped("POST", "/api/v1/routings/{id}/steps", "manufacturing.write")],
    status_code=201,
    response_model=ManufacturingResponse,
)
async def post_routings_id_steps_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"step": await svc.add_routing_step(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/scheduling-runs/{id}/apply",
    dependencies=[_scoped("POST", "/api/v1/scheduling-runs/{id}/apply", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_scheduling_runs_id_apply_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return await svc.apply_scheduling_run(id, payload.model_dump(exclude_unset=True) if payload else {})
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/wip-transactions/{id}/reverse",
    dependencies=[_scoped("POST", "/api/v1/wip-transactions/{id}/reverse", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_wip_transactions_id_reverse_alias(
    id: str, svc: ServiceDep, payload: Body | None = None
) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.reverse_wip_transaction(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-order-operations/{id}/complete",
    dependencies=[_scoped("POST", "/api/v1/work-order-operations/{id}/complete", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_work_order_operations_id_complete_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"completion": await svc.add_operation_completion(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/backflush",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/backflush", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_backflush_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return await svc.backflush_work_order(id, payload.model_dump(exclude_unset=True) if payload else {})
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/close",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/close", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_close_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        return {"work_order": await svc.close_work_order(id, payload.model_dump(exclude_unset=True) if payload else {})}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/complete",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/complete", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_complete_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.complete_work_order(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/firm",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/firm", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_firm_alias(id: str, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"work_order": await svc.firm_work_order(id)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/issue",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/issue", "manufacturing.post")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_issue_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"wip_transaction": await svc.issue_components(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/release",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/release", "manufacturing.release")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_release_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    body = payload.model_dump(exclude_none=True) if payload is not None else {}
    try:
        return {"work_order": await svc.release_work_order(id, wip_location_id=body.get("wip_location_id"))}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/reopen",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/reopen", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_reopen_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        reason = (payload.reason if payload and payload.reason else "") or ""
        return {"work_order": await svc.reopen_work_order(id, reason=reason)}
    except ManufacturingError as exc:
        _raise(exc)


@router.post(
    "/work-orders/{id}/void",
    dependencies=[_scoped("POST", "/api/v1/work-orders/{id}/void", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def post_work_orders_id_void_alias(id: str, svc: ServiceDep, payload: Body | None = None) -> dict[str, Any]:
    try:
        reason = (payload.reason if payload and payload.reason else "") or ""
        return {"work_order": await svc.void_work_order(id, reason=reason)}
    except ManufacturingError as exc:
        _raise(exc)


@router.put(
    "/bom-components/{id}/control",
    dependencies=[_scoped("PUT", "/api/v1/bom-components/{id}/control", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def put_bom_components_id_control_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"control": await svc.upsert_component_control(id, payload.model_dump(exclude_unset=True))}
    except ManufacturingError as exc:
        _raise(exc)


@router.put(
    "/work-center-calendars/{id}/days",
    dependencies=[_scoped("PUT", "/api/v1/work-center-calendars/{id}/days", "manufacturing.write")],
    response_model=ManufacturingResponse,
)
async def put_work_center_calendars_id_days_alias(id: str, payload: Body, svc: ServiceDep) -> dict[str, Any]:
    try:
        return {"days": await svc.upsert_calendar_days(id, payload.model_dump(exclude_unset=True).get("days") or [])}
    except ManufacturingError as exc:
        _raise(exc)


__all__ = ["ROUTE_SCOPES", "router"]
