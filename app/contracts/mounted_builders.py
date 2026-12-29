"""Shared deterministic builder for implementation-backed OpenAPI fragments.

Phase 1 contract hardening: three feature-set surfaces (FS-01 item-master, FS-15 reporting,
FS-04 inventory balances) were mounted at runtime but still declared as ``x-skeleton`` contract
operations (placeholder 200 bodies, no request bodies, no ``security``). Their builders reuse this
module so every operation is derived from the *mounted* FastAPI router:

* request/response schemas from ``app.openapi()`` with component ``$ref``s inlined (the aggregate
  only publishes the ``Problem`` component);
* ``security`` copied verbatim from the runtime operation;
* ``Idempotency-Key`` and other parameters copied verbatim from the runtime operation (this
  builder never invents or tightens a header's ``required`` flag); a pre-existing spec
  ``x-idempotency`` hint is carried over when supplied via ``idempotency_hints``;
* exactly one catalogued scope per operation, from the router's ``ROUTE_SCOPES`` when exported or
  otherwise from the route dependency graph (``require_scope`` closure);
* ``x-implemented: true`` / ``x-skeleton: false``, ``x-feature-set`` and ``x-contract`` markers so
  ``app.contracts.cli generate`` merges the operation over the spec skeleton.

Output is deterministic (sorted keys, no timestamps); ``--check`` fails when the committed
fragment is stale. No database or network access is needed (the OpenAPI document is static).
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault("ENV", "test")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://inventory:inventory-dev-password@localhost:25432/inventory")

METHODS = frozenset({"get", "post", "put", "patch", "delete"})
WRITE_METHODS = frozenset({"post", "put", "patch", "delete"})


def plan_version() -> str:
    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    return str(manifest["plan_version"])


def resolve_ref(obj: Any, components: dict[str, Any], depth: int = 0) -> Any:
    """Inline ``#/components/schemas/*`` refs (the aggregate publishes only ``Problem``)."""
    if depth > 32:
        return obj
    if isinstance(obj, dict):
        ref = obj.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            name = ref.split("/")[-1]
            target = components.get(name)
            if target is None:
                return obj
            merged = resolve_ref(target, components, depth + 1)
            if len(obj) > 1:
                extras = {
                    key: resolve_ref(value, components, depth + 1)
                    for key, value in obj.items()
                    if key != "$ref"
                }
                merged = {**merged, **extras}
            return merged
        return {key: resolve_ref(value, components, depth + 1) for key, value in obj.items()}
    if isinstance(obj, list):
        return [resolve_ref(item, components, depth + 1) for item in obj]
    return obj


def scopes_from_dependency(fn: Any) -> list[str]:
    """Read the catalogued scope captured by ``require_scope(scope)`` closure."""
    if fn is None:
        return []
    try:
        values = inspect.getclosurevars(fn).nonlocals
    except (TypeError, ValueError):
        return []
    scope = values.get("scope")
    return [scope] if isinstance(scope, str) else []


def route_scopes(route: Any) -> list[str]:
    """Resolve the single capability scope enforced by a route's dependency graph."""
    found: list[str] = []

    def add(scope: str) -> None:
        if scope not in found:
            found.append(scope)

    for dependency in getattr(route, "dependencies", []) or []:
        for scope in scopes_from_dependency(getattr(dependency, "dependency", None)):
            add(scope)

    def walk(dependant: Any) -> None:
        for dependency in getattr(dependant, "dependencies", []) or []:
            for scope in scopes_from_dependency(getattr(dependency, "call", None)):
                add(scope)
            walk(dependency)

    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        walk(dependant)
    return found


def _scope_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(item) for item in (value or [])]


def operation_id(prefix: str, method: str, path: str) -> str:
    """Match the existing builder convention, e.g. ``fs04_get_api_v1_inventory_balances``."""
    return f"{prefix}_{method}_{path.strip('/').replace('/', '_').replace('{', '').replace('}', '')}"


def build_router_fragment(
    router: Any,
    *,
    feature_set: str,
    contracts: list[str],
    operation_prefix: str,
    title: str,
    description: str,
    generated_by: str,
    include_path: Callable[[str], bool] | None = None,
    declared_scopes: Mapping[tuple[str, str], Any] | None = None,
    idempotency_hints: Mapping[tuple[str, str], str] | None = None,
) -> dict[str, Any]:
    """Build an implementation-backed fragment for one mounted router (or a path subset)."""
    from fastapi import FastAPI

    from app.api.errors import install_error_handlers

    app = FastAPI(title=f"{feature_set} contract builder", openapi_url="/openapi.json")
    install_error_handlers(app)
    app.include_router(router)
    document = app.openapi()
    components: dict[str, Any] = document.get("components", {}).get("schemas", {})

    derived_scopes: dict[tuple[str, str], list[str]] = {}
    for route in getattr(router, "routes", []) or []:
        path = getattr(route, "path", None)
        if not path:
            continue
        for method in getattr(route, "methods", set()) or set():
            if method.lower() in METHODS:
                derived_scopes[(method.lower(), path)] = route_scopes(route)

    declared: dict[tuple[str, str], list[str]] = {}
    for (method, path), value in (declared_scopes or {}).items():
        declared[(method.upper(), path)] = _scope_list(value)

    hints: dict[tuple[str, str], str] = {
        (method.upper(), path): hint
        for (method, path), hint in (idempotency_hints or {}).items()
        if hint
    }

    paths: dict[str, Any] = {}
    for path, item in sorted(document.get("paths", {}).items()):
        if not path.startswith("/api/v1/"):
            continue
        if include_path is not None and not include_path(path):
            continue
        operations: dict[str, Any] = {}
        for method, operation in sorted(item.items()):
            if method not in METHODS:
                continue
            if declared_scopes is not None:
                scopes = declared.get((method.upper(), path), [])
            else:
                scopes = derived_scopes.get((method, path), [])
            if len(scopes) != 1:
                raise SystemExit(
                    f"route {method.upper()} {path}: expected exactly one catalogued scope, got {scopes}"
                )
            resolved = resolve_ref(operation, components)
            resolved["operationId"] = operation_id(operation_prefix, method, path)
            resolved["tags"] = [feature_set, *contracts]
            resolved["x-feature-set"] = feature_set
            resolved["x-contract"] = list(contracts)
            resolved["x-implemented"] = True
            resolved["x-skeleton"] = False
            resolved["x-required-scopes"] = scopes
            hint = hints.get((method.upper(), path))
            if hint:
                has_header = any(
                    parameter.get("in") == "header" and parameter.get("name") == "Idempotency-Key"
                    for parameter in resolved.get("parameters") or []
                )
                if not has_header:
                    raise SystemExit(
                        f"route {method.upper()} {path}: x-idempotency hint {hint!r} without an Idempotency-Key parameter"
                    )
                resolved["x-idempotency"] = hint
            if not resolved.get("security"):
                raise SystemExit(
                    f"route {method.upper()} {path}: runtime operation has no security; refusing to emit it"
                )
            if "TODO(S0-04)" in json.dumps(resolved):
                raise SystemExit(f"route {method.upper()} {path}: runtime operation still carries a TODO marker")
            operations[method] = resolved
        if operations:
            paths[path] = operations

    count = sum(len(operations) for operations in paths.values())
    return {
        "openapi": "3.1.0",
        "info": {
            "title": title,
            "version": plan_version(),
            "description": description,
            "x-contract": contracts[0] if len(contracts) == 1 else list(contracts),
            "x-endpoint-count": count,
            "x-feature-set": feature_set,
            "x-generated-by": generated_by,
            "x-implemented-operations": count,
            "x-status": "implementation-backed",
        },
        "paths": paths,
    }


def run_builder(here: Path, builder: Callable[[], dict[str, Any]], argv: list[str] | None = None) -> int:
    """Write ``openapi.fragment.json`` (or verify it with ``--check``); return a process exit code."""
    parser = argparse.ArgumentParser(description=f"Build the {here.name} implementation-backed OpenAPI fragment")
    parser.add_argument("--check", action="store_true", help="verify the committed fragment is current")
    args = parser.parse_args(argv)
    content = json.dumps(builder(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path = here / "openapi.fragment.json"
    stale = not path.exists() or path.read_text(encoding="utf-8") != content
    if stale and not args.check:
        path.write_text(content, encoding="utf-8")
    print(json.dumps({"path": str(path.relative_to(REPO_ROOT)), "stale": stale, "check": args.check}, sort_keys=True))
    return 1 if args.check and stale else 0
