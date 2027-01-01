"""R-11 request-idempotency enforcement for mutating API writes.

Policy (user-approved 2026-12-28):

* Every external **mutating** operation — ``POST``/``PUT``/``PATCH``/``DELETE`` that creates,
  updates, deletes or changes state — requires a client-supplied ``Idempotency-Key`` header.
* Reads (``GET``/``HEAD``) never take a key.
* Read-only ``POST`` commands, auth/session lifecycle, the MCP JSON-RPC endpoint, single-use
  invitation acceptance and pre-tenant operator bootstrap are documented exemptions.

The guard is implemented at the route layer so every write shares exactly the same semantics:
the key is scoped by ``(tenant, endpoint_id, key)``; the request fingerprint covers method,
actual path, query and body; the same key + same fingerprint replays the stored response; the
same key + a different fingerprint raises ``409 IDEMPOTENCY_KEY_REUSED``; a missing key on a
required operation is the stable ``400 IDEMPOTENCY_KEY_REQUIRED`` problem response.

Routes that already carried an ``Idempotency-Key`` declaration are upgraded in place: optional
module-level idempotency is bypassed for the HTTP call and the route-level guard owns replay.
Routes that already enforced a required header are left untouched.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Iterable
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Header, Request, Response
from fastapi.dependencies.utils import get_typed_signature
from fastapi.params import Depends as DependsParam
from fastapi.params import Header as HeaderParam
from fastapi.responses import JSONResponse

from app.api.deps import DbDep, PrincipalDep
from app.core.idempotency_store import IdempotencyStore, build_fingerprint
from app.core.security.idempotency import validate_idempotency_key

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
RAW_PAYLOAD_KEY = "__idempotency_raw_payload__"

#: Writes that are intentionally not idempotency-keyed. Kept as an explicit allowlist so the
#: residual report can prove every other write requires the header.
READ_ONLY_POST_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/costs/reconcile"),
        ("POST", "/api/v1/uom-conversions/resolve"),
        ("POST", "/api/v1/coupons/validate"),
        ("POST", "/api/v1/prices/resolve"),
        ("POST", "/api/v1/price-lists/generate"),
        ("POST", "/api/v1/numbered-inventory/fefo-plan"),
        ("POST", "/api/v1/numbered-inventory/validate"),
        ("POST", "/api/v1/assemblies/{assembly_id}/explode"),
        ("POST", "/api/v1/assemblies/{id}/explode"),
        ("POST", "/api/v1/available-to-build/calculate"),
        ("POST", "/api/v1/manufacturing/attribute-libraries/preview"),
    }
)
AUTH_SESSION_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/auth/refresh"),
        ("POST", "/api/v1/auth/select-tenant"),
        ("POST", "/api/v1/auth/switch-tenant"),
        ("POST", "/api/v1/auth/sso/start"),
    }
)
PROTOCOL_OPERATIONS: frozenset[tuple[str, str]] = frozenset({("POST", "/api/v1/mcp")})
SINGLE_USE_TOKEN_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {("POST", "/api/v1/admin/invitations/{token}/accept")}
)
PRE_TENANT_BOOTSTRAP_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {("POST", "/api/v1/bootstrap/tenants"), ("POST", "/api/v1/bootstrap/users")}
)
IDEMPOTENCY_EXEMPT_OPERATIONS: frozenset[tuple[str, str]] = (
    READ_ONLY_POST_OPERATIONS
    | AUTH_SESSION_OPERATIONS
    | PROTOCOL_OPERATIONS
    | SINGLE_USE_TOKEN_OPERATIONS
    | PRE_TENANT_BOOTSTRAP_OPERATIONS
)

#: Operations whose handlers already own the durable idempotency guard with a required header
#: (platform extras + approval actions + API-key revoke alias); their router annotations are
#: upgraded to required separately and the route layer must not wrap them twice.
MANUAL_IDEMPOTENCY_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/approvals/{request_id}/actions"),
        ("POST", "/api/v1/platform/tenants/{tenant_id}/offboard"),
        ("POST", "/api/v1/platform/tenants/{tenant_id}/bootstrap-admin"),
        ("PUT", "/api/v1/admin/custom-field-values"),
        ("PUT", "/api/v1/admin/users/{user_id}/data-scopes"),
        ("POST", "/api/v1/admin/api-keys/{key_id}/revoke"),
    }
)


async def require_idempotency_key(
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> str:
    """FastAPI dependency: require and validate the ``Idempotency-Key`` header."""

    return validate_idempotency_key(idempotency_key)


#: Required idempotency dependency for module handlers that keep their own durable guard
#: (platform extras, approval actions, API-key revoke alias). The header is required by the
#: dependency; the ``| None`` only accommodates handlers that keep ``= None`` in their signature.
IdempotencyHeader = Annotated[str | None, Depends(require_idempotency_key)]


class IdempotencyReplay(Exception):
    """Replay an already-completed idempotent response without executing the handler again."""

    def __init__(self, *, status: int, body: Any) -> None:
        super().__init__("idempotent replay")
        self.status = int(status)
        self.body = body

    def to_response(self) -> Response:
        if self.status in (204, 205, 304) or self.body is None:
            return Response(status_code=self.status)
        payload = self.body
        if isinstance(payload, dict) and set(payload) == {RAW_PAYLOAD_KEY}:
            payload = payload[RAW_PAYLOAD_KEY]
        return JSONResponse(status_code=self.status, content=payload)


def _header_metadata(param: inspect.Parameter) -> tuple[str, str] | None:
    """Return ``(param_name, kind)`` when this parameter declares the Idempotency-Key header."""

    annotation = param.annotation
    metadata = getattr(annotation, "__metadata__", ())
    for item in metadata:
        if isinstance(item, HeaderParam) and (getattr(item, "alias", None) or "").lower() == "idempotency-key":
            kind = "optional" if param.default is None else "required"
            return param.name, kind
        if isinstance(item, DependsParam) and item.dependency is not None:
            nested = _dependency_header_info(item.dependency)
            if nested is not None:
                return nested
    default = param.default
    if isinstance(default, HeaderParam) and (getattr(default, "alias", None) or "").lower() == "idempotency-key":
        kind = "optional" if getattr(default, "default", ...) is None else "required"
        return param.name, kind
    return None


def _dependency_header_info(fn: Any, seen: set[Any] | None = None) -> tuple[str, str] | None:
    if seen is None:
        seen = set()
    if fn in seen:
        return None
    seen.add(fn)
    try:
        signature = get_typed_signature(fn)
    except Exception:  # noqa: BLE001 - not a callable FastAPI can introspect
        return None
    for param in signature.parameters.values():
        info = _header_metadata(param)
        if info is not None:
            return info
    return None


def idempotency_header_info(endpoint: Any, dependencies: Iterable[Any] | None = None) -> tuple[str, str] | None:
    """Return ``(param_name, 'required'|'optional')`` for an endpoint's Idempotency-Key declaration."""

    try:
        signature = get_typed_signature(endpoint)
    except Exception:  # noqa: BLE001
        return None
    for param in signature.parameters.values():
        info = _header_metadata(param)
        if info is not None:
            return info
    for dependency in dependencies or ():
        fn = getattr(dependency, "dependency", None)
        if fn is not None:
            info = _dependency_header_info(fn)
            if info is not None:
                return info
    return None


def route_idempotency_mode(
    method: str,
    path: str,
    endpoint: Any,
    dependencies: Iterable[Any] | None = None,
) -> tuple[str, str | None] | None:
    """Return ``(mode, key_param_name)`` for a mutating route, or ``None`` when it is exempt/manual.

    ``mode`` is ``"auto"`` for routes wrapped by this module (absent header or an optional
    module declaration being upgraded) and ``None`` for routes left untouched.
    """

    method = method.upper()
    if method not in WRITE_METHODS:
        return None
    operation = (method, path)
    if operation in IDEMPOTENCY_EXEMPT_OPERATIONS or operation in MANUAL_IDEMPOTENCY_OPERATIONS:
        return None
    info = idempotency_header_info(endpoint, dependencies)
    if info is not None and info[1] == "required":
        return None
    return ("auto", info[0] if info is not None else None)


def route_requires_idempotency_key(
    method: str,
    path: str,
    endpoint: Any,
    dependencies: Iterable[Any] | None = None,
) -> bool:
    """Return True when this route must carry a valid ``Idempotency-Key`` header.

    Covers auto-wrapped routes, manual own-store routes and legacy handler-owned required routes.
    Exempt routes and GET/HEAD reads return False.
    """

    method = method.upper()
    if method not in WRITE_METHODS:
        return False
    if route_idempotency_mode(method, path, endpoint, dependencies=dependencies) is not None:
        return True
    info = idempotency_header_info(endpoint, dependencies=dependencies)
    return bool(info is not None and info[1] == "required")


def validate_required_idempotency_key(request: Request) -> None:
    """Validate a supplied key on any required route (uniform 422 for malformed keys).

    Absent or empty headers are left to the route's required-header dependency so the long-standing
    400 ``IDEMPOTENCY_KEY_REQUIRED`` mapping is preserved for both wrapped and legacy routes. A
    whitespace-only or otherwise malformed non-empty key is rejected here with 422
    ``INVALID_IDEMPOTENCY_KEY``.
    """

    key = request.headers.get("Idempotency-Key")
    if key:
        validate_idempotency_key(key)


def _request_body_for_fingerprint(request: Request, raw: bytes) -> Any:
    if not raw:
        return {}
    content_type = (request.headers.get("content-type") or "").lower()
    if "json" in content_type or content_type.endswith("+json"):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            pass
    return {"_sha256": hashlib.sha256(raw).hexdigest()}


def _query_for_fingerprint(request: Request) -> dict[str, list[str]] | None:
    params = request.query_params
    if not params:
        return None
    return {key: params.getlist(key) for key in sorted(set(params.keys()))}


def _stored_response_body(response: Response) -> dict[str, Any]:
    """Return the stored body from the final serialized HTTP response (response_model applied)."""

    status = int(getattr(response, "status_code", 200))
    raw = bytes(getattr(response, "body", b"") or b"")
    if status in (204, 205, 304) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {RAW_PAYLOAD_KEY: raw.decode("utf-8", errors="replace")}
    if isinstance(parsed, dict):
        return parsed
    return {RAW_PAYLOAD_KEY: parsed}


async def finalize_route_idempotency(request: Request, response: Response) -> None:
    """Complete or release the route idempotency reservation with the serialized response.

    Called by ``SCMAPIRoute.get_route_handler`` after FastAPI has built the final response, so the
    stored replay payload matches the first response's JSON payload (including response_model
    defaults and Decimal serialization). JSON object key order is not preserved through the JSONB
    round-trip; HTTP JSON key order is not semantically significant. The request DB session is
    still open here: dependencies close after the response is sent.
    """

    pending = getattr(request.state, "idempotency_pending", None)
    if not pending:
        return
    try:
        delattr(request.state, "idempotency_pending")
    except AttributeError:
        pass
    store: IdempotencyStore = pending["store"]
    status = int(getattr(response, "status_code", 500))
    if status < 400:
        body = _stored_response_body(response)
        await store.complete(
            tenant_id=pending["tenant_id"],
            endpoint_id=pending["endpoint_id"],
            key=pending["key"],
            response_status=status,
            response_body=body,
            resource_id=_resource_id(body),
        )
    else:
        await store.abort(
            tenant_id=pending["tenant_id"],
            endpoint_id=pending["endpoint_id"],
            key=pending["key"],
        )


def _resource_id(body: dict[str, Any]) -> str | None:
    for key in ("id", "transaction_id", "request_id"):
        value = body.get(key)
        if value is not None:
            try:
                return str(UUID(str(value)))
            except (TypeError, ValueError):
                continue
    return None


def wrap_idempotent_endpoint(
    endpoint: Any,
    *,
    method: str,
    path_template: str,
    status_code: int | None,
    existing_key_param: str | None,
) -> Any:
    """Wrap ``endpoint`` with the R-11 durable idempotency guard.

    The wrapper reserves/replays the key and stores the pending completion context on
    ``request.state``; ``SCMAPIRoute`` completes it with the final serialized response.
    """

    method = method.upper()
    default_status = int(status_code or 200)
    signature = get_typed_signature(endpoint)
    key_param_name = existing_key_param or "idempotency_key"
    required_header = Annotated[str, Header(alias="Idempotency-Key")]

    parameters: list[inspect.Parameter] = []
    replaced = False
    for parameter in signature.parameters.values():
        if existing_key_param is not None and parameter.name == existing_key_param:
            replaced = True
            continue
        parameters.append(parameter)
    if existing_key_param is not None and not replaced:
        existing_key_param = None
        key_param_name = "idempotency_key"

    # FastAPI passes at most one ``Request`` object per endpoint (``dependant.request_param_name``).
    # Reuse the handler's own parameter when present instead of shadowing it with a second injection.
    original_request_param: str | None = None
    for parameter in signature.parameters.values():
        annotation = parameter.annotation
        if isinstance(annotation, type) and issubclass(annotation, Request):
            original_request_param = parameter.name

    # Keyword-only guard parameters are appended at the end (or before a ``**kwargs`` catch-all)
    # so upgrading an optional header default to required never creates a non-default parameter
    # after a defaulted positional parameter.
    extra = [
        inspect.Parameter(
            key_param_name,
            inspect.Parameter.KEYWORD_ONLY,
            annotation=required_header,
            default=inspect.Parameter.empty,
        ),
    ]
    if original_request_param is None:
        extra.append(inspect.Parameter("_idem_request", inspect.Parameter.KEYWORD_ONLY, annotation=Request))
    extra.extend(
        [
            inspect.Parameter("_idem_db", inspect.Parameter.KEYWORD_ONLY, annotation=DbDep),
            inspect.Parameter("_idem_principal", inspect.Parameter.KEYWORD_ONLY, annotation=PrincipalDep),
        ]
    )
    # Insert keyword-only guard parameters before a ``**kwargs`` catch-all if one exists.
    var_keyword_index = next(
        (index for index, parameter in enumerate(parameters) if parameter.kind is inspect.Parameter.VAR_KEYWORD),
        None,
    )
    if var_keyword_index is None:
        parameters.extend(extra)
    else:
        parameters[var_keyword_index:var_keyword_index] = extra
    wrapper_signature = signature.replace(parameters=parameters)

    async def _idempotent_endpoint(**kwargs: Any) -> Any:
        key = kwargs.pop(key_param_name)
        request: Request = (
            kwargs.pop("_idem_request") if original_request_param is None else kwargs[original_request_param]
        )
        db = kwargs.pop("_idem_db")
        principal = kwargs.pop("_idem_principal")
        endpoint_id = f"{method} {path_template}"
        raw_body = await request.body()
        fingerprint = build_fingerprint(
            method=method,
            path=request.url.path,
            tenant_id=principal.tenant_id,
            endpoint_id=endpoint_id,
            body=_request_body_for_fingerprint(request, raw_body),
            query=_query_for_fingerprint(request),
        )
        store = IdempotencyStore(db)
        decision = await store.guard(
            tenant_id=principal.tenant_id,
            endpoint_id=endpoint_id,
            key=key,
            request_fingerprint_hash=fingerprint,
            actor_id=principal.identity_id,
        )
        decision.raise_for_conflict()
        if decision.replay and decision.record is not None:
            raise IdempotencyReplay(
                status=int(decision.record.response_status or default_status),
                body=decision.record.response_body,
            )
        request.state.idempotency_pending = {
            "store": store,
            "tenant_id": principal.tenant_id,
            "endpoint_id": endpoint_id,
            "key": key,
        }
        if existing_key_param is not None:
            # The route-level guard owns replay; module-level optional stores stay dormant.
            kwargs[existing_key_param] = None
        return await endpoint(**kwargs)

    _idempotent_endpoint.__name__ = getattr(endpoint, "__name__", "idempotent_endpoint")
    _idempotent_endpoint.__doc__ = getattr(endpoint, "__doc__", None)
    _idempotent_endpoint.__qualname__ = getattr(endpoint, "__qualname__", _idempotent_endpoint.__name__)
    _idempotent_endpoint.__module__ = getattr(endpoint, "__module__", __name__)
    _idempotent_endpoint.__signature__ = wrapper_signature  # type: ignore[attr-defined]
    return _idempotent_endpoint


__all__ = [
    "AUTH_SESSION_OPERATIONS",
    "IDEMPOTENCY_EXEMPT_OPERATIONS",
    "IdempotencyHeader",
    "IdempotencyReplay",
    "MANUAL_IDEMPOTENCY_OPERATIONS",
    "PRE_TENANT_BOOTSTRAP_OPERATIONS",
    "PROTOCOL_OPERATIONS",
    "RAW_PAYLOAD_KEY",
    "READ_ONLY_POST_OPERATIONS",
    "SINGLE_USE_TOKEN_OPERATIONS",
    "WRITE_METHODS",
    "finalize_route_idempotency",
    "idempotency_header_info",
    "require_idempotency_key",
    "route_idempotency_mode",
    "route_requires_idempotency_key",
    "validate_required_idempotency_key",
    "wrap_idempotent_endpoint",
]
