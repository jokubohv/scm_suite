"""Global OpenAPI security definitions.

Per-operation security requirements are attached natively by ``app.api.routing.SCMAPIRoute``.
FastAPI generates security schemes only from visible ``Security`` dependencies; because this API
uses alternative JWT/API-key requirements, the three scheme definitions and the default global
requirement are assembled here once.
"""
from __future__ import annotations

import inspect
from typing import Any

SECURITY_SCHEMES = {
    "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
    "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
    "SuperAdminToken": {"type": "apiKey", "in": "header", "name": "X-Super-Admin-Token"},
}


def apply_security_schemes(spec: dict[str, Any]) -> None:
    components = spec.setdefault("components", {})
    components["securitySchemes"] = SECURITY_SCHEMES
    spec["security"] = [{"BearerAuth": []}, {"ApiKeyAuth": []}]


def _scope_from_dependency(fn: Any) -> list[str]:
    """Read a catalogued scope captured by a ``require_scope(scope)`` dependency closure."""
    if fn is None:
        return []
    try:
        values = inspect.getclosurevars(fn).nonlocals
    except (TypeError, ValueError):
        return []
    scope = values.get("scope")
    return [scope] if isinstance(scope, str) else []


def route_scopes(route: Any) -> list[str]:
    """Resolve the single capability scope enforced by a mounted route's dependency graph."""
    found: list[str] = []

    def add(scope: str) -> None:
        if scope not in found:
            found.append(scope)

    for dependency in getattr(route, "dependencies", []) or []:
        for scope in _scope_from_dependency(getattr(dependency, "dependency", None)):
            add(scope)

    def walk(dependant: Any) -> None:
        for dependency in getattr(dependant, "dependencies", []) or []:
            for scope in _scope_from_dependency(getattr(dependency, "call", None)):
                add(scope)
            walk(dependency)

    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        walk(dependant)
    return found


def apply_scope_metadata(app: Any, spec: dict[str, Any]) -> None:
    """Publish the runtime's enforced ``x-required-scopes`` on mounted OpenAPI operations.

    The contract carries this governance metadata already; the running spec should too, so a
    generated client/spec diff sees the same single catalogued scope. Public/allowlisted operations
    legitimately have no ``x-required-scopes`` (they keep no scope). No scopes are invented; only
    the ``require_scope(scope)`` closure actually present in each route's dependency graph is
    emitted.
    """
    paths = spec.get("paths") or {}
    # FastAPI 0.138 mounts routers as lazy ``_IncludedRouter`` wrappers; flatten to the real
    # ``SCMAPIRoute`` objects so the same scope-closure walk used by the contract builders applies.
    routes: list[Any] = []
    for route in getattr(app, "routes", []) or []:
        original = getattr(route, "original_router", None)
        if original is not None:
            routes.extend(getattr(original, "routes", []) or [])
        else:
            routes.append(route)
    for route in routes:
        path = getattr(route, "path", None)
        if not path or path not in paths:
            continue
        scopes = route_scopes(route)
        from app.core.security.scopes import ScopeRegistry

        registry = ScopeRegistry()
        for method in getattr(route, "methods", set()) or set():
            operation = paths[path].get(method.lower())
            if not isinstance(operation, dict):
                continue
            if len(scopes) == 1:
                operation["x-required-scopes"] = scopes
            elif path == "/api/v1/mcp":
                operation["x-allowlist"] = "api-key"
            elif registry.is_public_route(method.lower(), path):
                operation["x-allowlist"] = "public"
            elif registry.is_self_service_route(method.lower(), path):
                operation["x-allowlist"] = "self-service"
