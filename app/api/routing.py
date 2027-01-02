"""Route-level OpenAPI metadata for the API surface.

Per-operation security is attached at route construction (``openapi_extra``), not by rewriting the
generated document. Public/auth endpoints get explicit empty or bearer-only requirements.
"""
from __future__ import annotations

import inspect
import json
from collections.abc import Iterable
from typing import Any

from fastapi import Request
from fastapi.dependencies.utils import get_typed_signature
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

from app.api.deps import validate_uuid_request_params
from app.api.idempotency import (
    WRITE_METHODS,
    IdempotencyReplay,
    finalize_route_idempotency,
    route_idempotency_mode,
    route_requires_idempotency_key,
    validate_required_idempotency_key,
    wrap_idempotent_endpoint,
)
from app.core.security.scopes import ScopeRegistry

_REGISTRY = ScopeRegistry()

PUBLIC_PATHS = frozenset({
    "/healthz", "/readyz", "/api/v1/auth/login", "/api/v1/auth/select-tenant",
    "/api/v1/auth/providers", "/api/v1/auth/sso/start", "/api/v1/auth/sso/callback",
})
PUBLIC_PREFIXES = ("/api/v1/admin/invitations/",)
DEFAULT_SECURITY: list[dict[str, list[str]]] = [{"BearerAuth": []}, {"ApiKeyAuth": []}]
#: Function name fragments that look like route aliases but are genuine domain features:
#: item-master's item-alias endpoints (resolve/list/add) are canonical, not duplicates.
_NON_ROUTE_ALIAS_NAMES = frozenset({"resolve_alias", "list_aliases", "add_alias"})


def security_for(method: str, path: str) -> list[dict[str, list[str]]]:
    if path.startswith("/api/v1/bootstrap"):
        return [{"SuperAdminToken": []}]
    if path.startswith("/api/v1/mcp") or path == "/api/v1/openapi.json":
        return [{"ApiKeyAuth": []}]
    if path in PUBLIC_PATHS or _REGISTRY.is_public_route(method, path) or (
        path.startswith(PUBLIC_PREFIXES) and path.endswith("/accept")
    ):
        return []
    if (
        _REGISTRY.is_self_service_route(method, path)
        or path.startswith("/api/v1/auth/")
        or path.startswith("/api/v1/supplier-integrations/")
        or path.startswith("/api/v1/me")
        or path.startswith("/api/v1/platform/")
    ):
        return [{"BearerAuth": []}]
    return DEFAULT_SECURITY


class SCMAPIRoute(APIRoute):
    def __init__(self, path: str, endpoint: Any, **kwargs: Any) -> None:
        # Legacy alias routes (``*_alias`` functions and generated ``*_canonical`` wrappers) stay
        # mounted for compatibility but are deprecated in both runtime and contract OpenAPI so new
        # clients use the canonical path. They are removed after the deprecation window.
        # Item-master's item-alias domain endpoints (``resolve_alias``/``list_aliases``/``add_alias``)
        # are canonical features, not route aliases, and must not be flagged by the name heuristic.
        name = getattr(endpoint, "__name__", "")
        if (
            name not in _NON_ROUTE_ALIAS_NAMES
            and not kwargs.get("deprecated")
            and ("_alias" in name or name.endswith("_canonical"))
        ):
            kwargs["deprecated"] = True
        # R-11: all mutating routes not already enforcing a required Idempotency-Key are wrapped
        # in the shared durable idempotency guard (optional module declarations are upgraded to
        # required here; exempt/manual operations are allowlisted in app.api.idempotency).
        methods = sorted(str(item).upper() for item in (kwargs.get("methods") or ()))
        self._idempotency_required = False
        if len(methods) == 1:
            decision = route_idempotency_mode(
                methods[0], path, endpoint, dependencies=kwargs.get("dependencies") or ()
            )
            self._idempotency_required = route_requires_idempotency_key(
                methods[0], path, endpoint, dependencies=kwargs.get("dependencies") or ()
            )
            if decision is not None:
                endpoint = wrap_idempotent_endpoint(
                    endpoint,
                    method=methods[0],
                    path_template=path,
                    status_code=kwargs.get("status_code"),
                    existing_key_param=decision[1],
                )
        super().__init__(path, endpoint, **kwargs)
        methods = sorted(self.methods or {"GET"})
        extra = dict(self.openapi_extra or {})
        extra.setdefault("security", security_for(methods[0], self.path))
        self.openapi_extra = extra

    def get_route_handler(self):
        """Add a version ETag to successful GET responses that expose an integer ``version``.

        This makes the existing optional ``If-Match`` contract usable without changing any handler
        signature: a client reads ``ETag: "3"`` from a GET and sends it back as ``If-Match`` on the
        next mutation. Endpoints that already set an ETag (e.g. tenant configuration) are left alone.
        Lists/streaming/error responses are untouched.
        """
        original = super().get_route_handler()

        async def _handler(request: Any) -> Any:
            if (
                getattr(self, "_idempotency_required", False)
                and request.method.upper() in WRITE_METHODS
            ):
                # Uniform malformed-key rejection across auto-wrapped, manual and legacy
                # handler-owned required routes (R-11 review 22 MINOR-1).
                validate_required_idempotency_key(request)
            try:
                response = await original(request)
            except IdempotencyReplay as replay:
                return replay.to_response()
            await finalize_route_idempotency(request, response)
            if request.method.upper() == "GET" and getattr(response, "status_code", None) == 200:
                body = getattr(response, "body", None)
                if body:
                    try:
                        payload = json.loads(body)
                    except (TypeError, ValueError):
                        payload = None
                    version = payload.get("version") if isinstance(payload, dict) else None
                    if isinstance(version, int) and not isinstance(version, bool):
                        response.headers.setdefault("ETag", f'"{version}"')
            return response

        return _handler


def wrap_uuid_validated_endpoint(endpoint: Any, *, query_names: Iterable[str] = ()) -> Any:
    """Wrap an endpoint so UUID parameter validation runs after FastAPI solves its dependencies.

    **BUG-048 ordering fix:** FS-00 requires authenticate → membership/tenant → capability scope
    before request validation. A router-level dependency runs before route/handler auth and scope
    dependencies, which turned unauthenticated/invalid-token malformed-UUID requests into 422
    instead of 401 and readonly scope-denied requests into 422 instead of 403.

    This wrapper preserves the endpoint's signature and appends (or reuses) a keyword-only
    ``Request`` parameter — the same ordering-safe pattern as ``wrap_idempotent_endpoint``. FastAPI
    solves all original route dependencies (including ``dependencies=[Depends(require_scope(...))]``),
    handler parameter dependencies (``principal: ReadDep``), body and path/query params first; only
    then is the wrapper invoked. The wrapper validates raw path/query UUIDs (``query_names`` are the
    router's configured UUID filters) before calling the original endpoint. Unauthenticated/invalid
    callers therefore keep their baseline 401 ``TOKEN_INVALID`` and unauthorised callers keep 403
    ``FORBIDDEN_SCOPE``; authenticated+authorised callers with malformed UUIDs get 422
    ``VALIDATION_FAILED``.
    """
    if getattr(endpoint, "_uuid_validated", False):
        return endpoint
    names = tuple(dict.fromkeys(query_names))
    signature = get_typed_signature(endpoint)
    request_param: str | None = None
    for parameter in signature.parameters.values():
        annotation = parameter.annotation
        if isinstance(annotation, type) and issubclass(annotation, Request):
            request_param = parameter.name
            break
    parameters = list(signature.parameters.values())
    added_request = request_param is None
    if request_param is None:
        request_param = "_uuid_request"
        request_parameter = inspect.Parameter(
            request_param, inspect.Parameter.KEYWORD_ONLY, annotation=Request
        )
        var_keyword_index = next(
            (
                index
                for index, parameter in enumerate(parameters)
                if parameter.kind is inspect.Parameter.VAR_KEYWORD
            ),
            None,
        )
        if var_keyword_index is None:
            parameters.append(request_parameter)
        else:
            parameters.insert(var_keyword_index, request_parameter)
    wrapper_signature = signature.replace(parameters=parameters)

    async def _uuid_validated_endpoint(**kwargs: Any) -> Any:
        request: Request = kwargs.pop(request_param) if added_request else kwargs[request_param]
        validate_uuid_request_params(request, query_names=names)
        if inspect.iscoroutinefunction(endpoint):
            return await endpoint(**kwargs)
        return await run_in_threadpool(endpoint, **kwargs)

    _uuid_validated_endpoint.__name__ = getattr(endpoint, "__name__", "uuid_validated_endpoint")
    _uuid_validated_endpoint.__doc__ = getattr(endpoint, "__doc__", None)
    _uuid_validated_endpoint.__qualname__ = getattr(
        endpoint, "__qualname__", _uuid_validated_endpoint.__name__
    )
    _uuid_validated_endpoint.__module__ = getattr(endpoint, "__module__", __name__)
    _uuid_validated_endpoint.__signature__ = wrapper_signature  # type: ignore[attr-defined]
    _uuid_validated_endpoint._uuid_validated = True  # type: ignore[attr-defined]
    return _uuid_validated_endpoint


def uuid_validated_route_class(query_names: Iterable[str] = ()) -> type[SCMAPIRoute]:
    """Return an ``SCMAPIRoute`` subclass whose endpoints validate UUID params after auth/scope."""
    names = tuple(dict.fromkeys(query_names))

    class _UUIDValidatedSCMAPIRoute(SCMAPIRoute):
        def __init__(self, path: str, endpoint: Any, **kwargs: Any) -> None:
            super().__init__(path, wrap_uuid_validated_endpoint(endpoint, query_names=names), **kwargs)
            self._uuid_validated = True

    return _UUIDValidatedSCMAPIRoute
