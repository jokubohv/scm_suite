#!/usr/bin/env python3
"""Phase 1 / Phase 4 API residual metrics for the residual register (read-only, offline).

Computes and writes ``verification/evidence/RESIDUALS/api-residuals.json``:

* deprecated alias routes: total, shadowed vs reachable compatibility aliases, canonical mapping;
* ``Idempotency-Key`` write-header matrix (required/optional/absent) by feature set and
  contract/runtime parity, plus the read-only reconciliation command exemption
  (``POST /api/v1/costs/reconcile`` takes no key by design);
* ``If-Match``/``ETag`` coverage: If-Match declarations, versioned GET operations that emit ETag,
  and the gaps in both directions;
* DTO permissiveness and typed-report-row observations from the runtime component schemas.

No network, no database, no writes outside ``--out``. The runtime route order is read from
``app.api.main.app`` so shadowed aliases can be identified.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "openapi" / "openapi.json"
RUNTIME = ROOT / "deployment" / "runtime.openapi.json"
DEFAULT_OUT = ROOT / "verification" / "evidence" / "RESIDUALS" / "api-residuals.json"
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

#: Canonical counterparts whose method/path shape differs from the alias (FS-00 §6 spellings and the
#: FS-05 landed-costs allocation approve compatibility path). All other aliases map by normalized
#: path shape to a non-deprecated operation.
MANUAL_CANONICAL = {
    ("POST", "/api/v1/landed-costs/{id}/allocations/approve"): ("POST", "/api/v1/landed-costs/{landed_cost_id}/approve"),
    ("GET", "/api/v1/admin/feature-flags"): ("GET", "/api/v1/admin/flags"),
    ("PUT", "/api/v1/admin/feature-flags/{flag_key}"): ("PATCH", "/api/v1/admin/flags/{flag_key}"),
    ("GET", "/api/v1/admin/number-sequences"): ("GET", "/api/v1/admin/sequences"),
    ("POST", "/api/v1/admin/api-keys/{key_id}/revoke"): ("DELETE", "/api/v1/admin/api-keys/{key_id}"),
}

#: Item-master item-alias domain endpoints; canonical features, not route aliases.
NON_ROUTE_ALIAS_PATHS = {
    ("GET", "/api/v1/items/resolve/alias"),
    ("GET", "/api/v1/items/{item_id}/aliases"),
    ("POST", "/api/v1/items/{item_id}/aliases"),
}


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _ops(spec: dict[str, Any], methods: tuple[str, ...] = ("get", "post", "put", "patch", "delete")) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (method.upper(), path): operation
        for path, item in (spec.get("paths") or {}).items()
        for method, operation in item.items()
        if method in methods
    }


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _resolve(spec: dict[str, Any], schema: Any) -> Any:
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 12:
        name = str(schema["$ref"]).split("/")[-1]
        schema = (spec.get("components") or {}).get("schemas", {}).get(name, {})
        seen += 1
    return schema


def _unwrap_nullable(schema: Any) -> tuple[Any, bool]:
    """Unwrap a nullable ``anyOf``/``oneOf`` wrapper around a single non-null branch.

    FastAPI emits ``anyOf: [{"$ref": "<Model>"}, {"type": "null"}]`` for an optional (defaulted)
    request body. ``_resolve`` alone only follows a direct ``$ref``, so it classified the wrapper
    itself as a property-less schema ("loose" body) and missed the wrapped model's
    ``additionalProperties: true``. Returns ``(target_schema, was_wrapped)``.
    """
    if isinstance(schema, dict):
        for key in ("anyOf", "oneOf"):
            branches = schema.get(key)
            if not isinstance(branches, list) or len(branches) < 2:
                continue
            non_null = [
                branch
                for branch in branches
                if not (isinstance(branch, dict) and branch.get("type") == "null")
            ]
            has_null = any(isinstance(branch, dict) and branch.get("type") == "null" for branch in branches)
            if has_null and len(non_null) == 1:
                return non_null[0], True
    return schema, False


def _header_state(operation: dict[str, Any], header: str) -> tuple[str, int]:
    found = [
        parameter
        for parameter in operation.get("parameters") or []
        if parameter.get("in") == "header" and parameter.get("name") == header
    ]
    if not found:
        return "absent", 0
    return ("required" if found[0].get("required") else "optional"), len(found)


def _has_integer_version(spec: dict[str, Any], operation: dict[str, Any]) -> bool:
    for code in ("200", "201"):
        response = (operation.get("responses") or {}).get(code) or {}
        schema = _resolve(spec, response.get("content", {}).get("application/json", {}).get("schema"))
        if not isinstance(schema, dict):
            continue
        version = (schema.get("properties") or {}).get("version")
        if isinstance(version, dict) and (
            version.get("type") == "integer" or any(item.get("type") == "integer" for item in version.get("anyOf") or [])
        ):
            return True
    return False


def _app_routes() -> list[dict[str, Any]]:
    sys.path.insert(0, str(ROOT))
    from app.api.main import app

    def walk(routes: list[Any]) -> list[Any]:
        out: list[Any] = []
        for route in routes:
            if type(route).__name__ == "_IncludedRouter":
                out.extend(walk(route.original_router.routes))
            else:
                out.append(route)
        return out

    entries: list[dict[str, Any]] = []
    for route in walk(app.routes):
        path = getattr(route, "path", None)
        if not path:
            continue
        for method in getattr(route, "methods", set()) or set():
            if method.lower() in ("get", "post", "put", "patch", "delete"):
                entries.append(
                    {
                        "method": method.upper(),
                        "path": path,
                        "deprecated": bool(getattr(route, "deprecated", None)),
                        "name": getattr(route, "name", ""),
                    }
                )
    return entries


def build_report() -> dict[str, Any]:
    contract = _load(CONTRACT)
    runtime = _load(RUNTIME)
    contract_ops = _ops(contract)
    runtime_ops = _ops(runtime)
    route_entries = _app_routes()

    # ---- aliases -------------------------------------------------------------------------
    deprecated = sorted(key for key, operation in runtime_ops.items() if operation.get("deprecated"))
    non_deprecated = [key for key, operation in runtime_ops.items() if not operation.get("deprecated")]
    by_shape: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for key in non_deprecated:
        by_shape[(key[0], _norm(key[1]))].append(key)

    shape_index: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, entry in enumerate(route_entries):
        shape_index[(entry["method"], _norm(entry["path"]))].append(index)

    mapping: list[dict[str, Any]] = []
    unmapped: list[str] = []
    ambiguous: list[str] = []
    shadowed = 0
    reachable = 0
    route_lookup: dict[tuple[str, str], int] = {}
    for index, entry in enumerate(route_entries):
        route_lookup.setdefault((entry["method"], entry["path"]), index)
    for method, path in deprecated:
        key = (method, path)
        candidates = list(by_shape.get((method, _norm(path)), []))
        if not candidates and key in MANUAL_CANONICAL:
            candidates = [MANUAL_CANONICAL[key]]
        if not candidates:
            unmapped.append(f"{method} {path}")
        elif len(candidates) > 1:
            ambiguous.append(f"{method} {path} -> {candidates}")
        index = route_lookup.get(key)
        is_shadowed = False
        if index is not None:
            is_shadowed = any(other < index for other in shape_index[(method, _norm(path))])
        if is_shadowed:
            shadowed += 1
        else:
            reachable += 1
        mapping.append(
            {
                "alias": f"{method} {path}",
                "canonical": [f"{m} {p}" for m, p in candidates],
                "shadowed": is_shadowed,
                "reachable_compatibility": not is_shadowed,
            }
        )
    false_positive_paths = sorted(
        f"{method} {path}" for method, path in NON_ROUTE_ALIAS_PATHS if (method, path) in runtime_ops
    )
    aliases = {
        "total_deprecated_operations": len(deprecated),
        "runtime_deprecated_equals_contract": {
            "equal": sorted(key for key, op in contract_ops.items() if op.get("deprecated")) == deprecated,
            "contract_count": sum(1 for op in contract_ops.values() if op.get("deprecated")),
        },
        "shadowed_by_earlier_route": shadowed,
        "reachable_compatibility_aliases": reachable,
        "mapping": {"mapped": len(mapping) - len(unmapped), "unmapped": unmapped, "ambiguous": ambiguous},
        "canonical_map": mapping,
        "non_route_alias_paths_unmarked": [
            {
                "operation": path,
                "deprecated": bool(runtime_ops[(path.split(" ", 1)[0], path.split(" ", 1)[1])].get("deprecated")),
            }
            for path in false_positive_paths
        ],
        "policy": "Keep mounted + deprecated for the compatibility window; remove after a signed deprecation window. Shadowed aliases are unreachable behind the canonical route; reachable compatibility aliases are required by FS-00 contract spellings or kept for compatibility.",
    }

    # ---- Idempotency-Key -----------------------------------------------------------------
    idem_by_fs: dict[str, Counter[str]] = defaultdict(Counter)
    mismatches: list[dict[str, Any]] = []
    duplicate_headers: list[str] = []
    idem_totals: Counter[str] = Counter()
    runtime_idem_totals: Counter[str] = Counter()
    for key, operation in contract_ops.items():
        state, count = _header_state(operation, "Idempotency-Key")
        if count > 1:
            duplicate_headers.append(f"{key[0]} {key[1]}")
        if key[0] in WRITE_METHODS:
            idem_by_fs[str(operation.get("x-feature-set") or "?")][state] += 1
            idem_totals[state] += 1
            runtime_state, _ = _header_state(runtime_ops.get(key, {}), "Idempotency-Key")
            if runtime_state != state:
                mismatches.append({"operation": f"{key[0]} {key[1]}", "contract": state, "runtime": runtime_state})
    for key, operation in runtime_ops.items():
        if key[0] in WRITE_METHODS:
            runtime_idem_totals[_header_state(operation, "Idempotency-Key")[0]] += 1
    writes_without_header = [
        f"{key[0]} {key[1]}"
        for key, operation in sorted(runtime_ops.items())
        if key[0] in WRITE_METHODS and _header_state(operation, "Idempotency-Key")[0] == "absent"
    ]
    # R-11 policy (user-approved 2026-12-28): every mutating external write requires
    # Idempotency-Key; the only writes without a header are the documented exemptions (read-only
    # POST commands, auth/session, MCP JSON-RPC, single-use invitation acceptance and pre-tenant
    # bootstrap). Import the single runtime allowlist so the report cannot drift from the guard.
    from app.api.idempotency import (
        AUTH_SESSION_OPERATIONS,
        IDEMPOTENCY_EXEMPT_OPERATIONS,
        PRE_TENANT_BOOTSTRAP_OPERATIONS,
        PROTOCOL_OPERATIONS,
        READ_ONLY_POST_OPERATIONS,
        SINGLE_USE_TOKEN_OPERATIONS,
    )

    def _ops_list(operations: frozenset[tuple[str, str]]) -> list[str]:
        return [f"{method} {path}" for method, path in sorted(operations, key=lambda item: (item[1], item[0]))]

    deferred_required: list[str] = []
    absent_set = {tuple(item.split(" ", 1)) for item in writes_without_header}
    absent_are_exempt = absent_set <= IDEMPOTENCY_EXEMPT_OPERATIONS
    absent_count = runtime_idem_totals.get("absent", 0)
    idempotency = {
        "write_operations": sum(idem_totals.values()),
        "contract_totals": dict(idem_totals),
        "runtime_totals": dict(runtime_idem_totals),
        "contract_equals_runtime": not mismatches and dict(idem_totals) == dict(runtime_idem_totals),
        "contract_runtime_mismatches": mismatches,
        "duplicate_header_parameters": duplicate_headers,
        "by_feature_set": {fs: dict(counts) for fs, counts in sorted(idem_by_fs.items())},
        "runtime_writes_without_header_count": len(writes_without_header),
        "runtime_writes_without_header": writes_without_header,
        "runtime_writes_without_header_are_exempt": absent_are_exempt,
        "known_required_but_runtime_absent": deferred_required,
        "exempt_write_count": absent_count,
        "exempt_operations": {
            "read_only_post_commands": _ops_list(READ_ONLY_POST_OPERATIONS),
            "auth_session": _ops_list(AUTH_SESSION_OPERATIONS),
            "protocol": _ops_list(PROTOCOL_OPERATIONS),
            "single_use_token": _ops_list(SINGLE_USE_TOKEN_OPERATIONS),
            "pre_tenant_bootstrap": _ops_list(PRE_TENANT_BOOTSTRAP_OPERATIONS),
        },
        "read_only_command_exemptions": _ops_list(READ_ONLY_POST_OPERATIONS),
        "read_only_command_exemption_reason": (
            "Read-only POST commands (costs/reconcile, uom-conversions/resolve, coupons/validate, prices/resolve, "
            "price-lists/generate, numbered-inventory/fefo-plan, numbered-inventory/validate, "
            "assemblies/{assembly_id}/explode (+{id} alias), available-to-build/calculate, attribute-libraries/preview) do not mutate "
            "business state and take no Idempotency-Key. "
            "Auth/session lifecycle, MCP JSON-RPC, single-use invitation acceptance and pre-tenant bootstrap "
            "are also exempt; every other mutating write requires the header."
        ),
        "decision": (
            "R-11 policy (2026-12-28): every mutating external write (POST/PUT/PATCH/DELETE) requires a "
            "client-supplied Idempotency-Key, enforced by the shared route-level guard in app/api/idempotency.py "
            "(replay on same key+fingerprint, 409 on reuse with a different request, 400 "
            "IDEMPOTENCY_KEY_REQUIRED when missing). GET/HEAD reads take no key. The only writes without a "
            "header are the documented exemptions: read-only POST commands, auth/session lifecycle, MCP "
            "JSON-RPC, single-use invitation acceptance and pre-tenant bootstrap. Contract builders copy "
            "runtime declarations verbatim (no fabricated/duplicate headers). Tranche 2 (2026-12-28) adds 5 "
            "required writes: worksheet approve/reject/refresh and the two revenue-feed routes (760 -> 765; "
            "740 required -> 745); exemptions stay 20. Stored replay/409 covers guarded/manual routes; legacy "
            "handler-owned routes keep prior replay semantics (RESIDUAL-REGISTER §14)."
        ),
    }

    # ---- If-Match / ETag -----------------------------------------------------------------
    if_match_ops = sorted(
        key
        for key, operation in runtime_ops.items()
        if _header_state(operation, "If-Match")[0] != "absent"
    )
    if_match_required = [
        key for key in if_match_ops if _header_state(runtime_ops[key], "If-Match")[0] == "required"
    ]
    if_match_by_fs: dict[str, Counter[str]] = defaultdict(Counter)
    for key in if_match_ops:
        fs = str(contract_ops.get(key, {}).get("x-feature-set") or "?")
        if_match_by_fs[fs][_header_state(runtime_ops[key], "If-Match")[0]] += 1
    versioned_gets = sorted(
        key for key, operation in runtime_ops.items() if key[0] == "GET" and _has_integer_version(runtime, operation)
    )
    all_gets = sorted(key for key in runtime_ops if key[0] == "GET")
    if_match_paths = {_norm(key[1]) for key in if_match_ops}
    versioned_get_paths = {_norm(key[1]) for key in versioned_gets}
    if_match_paths_without_versioned_get = sorted(if_match_paths - versioned_get_paths)
    versioned_get_paths_without_if_match = sorted(versioned_get_paths - if_match_paths)
    if_match_etag = {
        "if_match_operations": len(if_match_ops),
        "if_match_required": len(if_match_required),
        "if_match_optional": len(if_match_ops) - len(if_match_required),
        "if_match_by_feature_set": {fs: dict(counts) for fs, counts in sorted(if_match_by_fs.items())},
        "get_operations": len(all_gets),
        "versioned_get_operations_emit_etag": len(versioned_gets),
        "paths_with_versioned_get": len(versioned_get_paths),
        "paths_with_if_match": len(if_match_paths),
        "if_match_paths_without_versioned_get": if_match_paths_without_versioned_get,
        "versioned_get_paths_without_if_match_count": len(versioned_get_paths_without_if_match),
        "decision": "ETag is added automatically for any 200 GET JSON object with an integer top-level version. If-Match stays optional on 141 operations over 107 paths (0 required); making it mandatory would be a client-facing change. Tranche 2 (2026-12-28) enforces optional If-Match with atomic version guards on all spec-promised PATCH routes across FS-05/07/08/09/10/11/12/13/14 (plus FS-04 worksheet refresh, reason-code PATCH and bulk worksheet/transfer/transfer-order PATCHes) and on all remaining FS-00 admin PATCH routes (users, roles, sso-connections, flags, tenant-settings), and closes all 5 R-12 gap paths (single GETs for approval-definitions, number-sequences and item planning-values; tenant detail top-level version). List-only resources expose per-row version; 97 versioned-GET paths still have no If-Match write (read-only or separate-resource surfaces) and 32 If-Match paths have no versioned GET (list-only/action/bulk surfaces).",
    }

    # ---- DTO permissiveness / typed rows --------------------------------------------------
    response_bodies = 0
    response_additional_true = 0
    loose_responses: list[str] = []
    request_bodies = 0
    request_with_properties = 0
    optional_wrapped_request_bodies = 0
    wrapped_permissive_targets = 0
    request_additional_true = 0
    loose_requests: list[str] = []
    reporting_ops: list[dict[str, str]] = []
    for key, operation in sorted(runtime_ops.items()):
        for code, response in (operation.get("responses") or {}).items():
            if not str(code).startswith("2"):
                continue
            schema = (response.get("content") or {}).get("application/json", {}).get("schema")
            if not isinstance(schema, dict):
                continue
            response_bodies += 1
            resolved = _resolve(runtime, schema)
            props = resolved.get("properties") if isinstance(resolved, dict) else None
            additional = resolved.get("additionalProperties") if isinstance(resolved, dict) else None
            if additional is True:
                response_additional_true += 1
            if not isinstance(props, dict) or not props:
                loose_responses.append(f"{key[0]} {key[1]}")
            if key[1].startswith("/api/v1/reports"):
                if isinstance(schema, dict) and "$ref" in schema:
                    shape = str(schema["$ref"]).split("/")[-1]
                elif isinstance(props, dict) and props:
                    shape = "inline-object"
                else:
                    shape = "loose/streaming"
                reporting_ops.append({"operation": f"{key[0]} {key[1]}", "response": shape})
            break
        request_schema = operation.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
        if isinstance(request_schema, dict):
            request_bodies += 1
            target_schema, wrapped = _unwrap_nullable(request_schema)
            if wrapped:
                optional_wrapped_request_bodies += 1
            resolved = _resolve(runtime, target_schema)
            props = resolved.get("properties") if isinstance(resolved, dict) else None
            additional = resolved.get("additionalProperties") if isinstance(resolved, dict) else None
            if additional is True:
                request_additional_true += 1
                if wrapped:
                    wrapped_permissive_targets += 1
            if isinstance(props, dict) and props:
                request_with_properties += 1
            if not isinstance(props, dict) or not props:
                loose_requests.append(f"{key[0]} {key[1]}")

    schemas = (runtime.get("components") or {}).get("schemas") or {}
    object_schemas = 0
    props_total = 0
    required_total = 0
    nullable_props = 0
    schemas_additional_true = 0
    no_prop_schemas: list[str] = []
    for name, schema in schemas.items():
        if not isinstance(schema, dict) or not (schema.get("type") == "object" or "properties" in schema):
            continue
        object_schemas += 1
        props = schema.get("properties") or {}
        props_total += len(props)
        required_total += len(schema.get("required") or [])
        if schema.get("additionalProperties") is True:
            schemas_additional_true += 1
        if not props:
            no_prop_schemas.append(name)
        for prop in props.values():
            if isinstance(prop, dict) and any(item.get("type") == "null" for item in prop.get("anyOf") or []):
                nullable_props += 1
    dto = {
        "success_json_responses": response_bodies,
        "success_responses_with_additional_properties_true": response_additional_true,
        "loose_or_empty_success_responses": loose_responses,
        "json_request_bodies": request_bodies,
        "request_bodies_with_properties": request_with_properties,
        "request_bodies_with_additional_properties_true": request_additional_true,
        "loose_request_bodies_count": len(loose_requests),
        "loose_request_bodies_sample": loose_requests[:20],
        "optional_wrapped_request_bodies": optional_wrapped_request_bodies,
        "wrapped_permissive_targets": wrapped_permissive_targets,
        "runtime_component_schemas": len(schemas),
        "object_component_schemas": object_schemas,
        "object_schema_properties": props_total,
        "object_schema_required_properties": required_total,
        "nullable_properties": nullable_props,
        "component_schemas_with_additional_properties_true": schemas_additional_true,
        "component_schemas_without_properties": no_prop_schemas,
        "reporting_endpoints": reporting_ops,
        "decision": "Request/response dict-typed (additionalProperties:true) payloads remain the largest DTO permissiveness; tightening them is additive schema work for the owning modules, not a residual-sweep change. Typed report pages are delivered by p4-reporting-b (see phase4/reporting.md); export routes are streaming/loose by design.",
    }

    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "tool": "tools/api_residual_report.py",
        "specs": {
            "contract": {"paths": len(contract.get("paths") or {}), "operations": len(contract_ops)},
            "runtime": {"paths": len(runtime.get("paths") or {}), "operations": len(runtime_ops)},
            "contract_equals_runtime": set(contract_ops) == set(runtime_ops),
        },
        "aliases": aliases,
        "idempotency": idempotency,
        "if_match_etag": if_match_etag,
        "dto": dto,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute Phase 1/4 API residual metrics")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    started = time.time()
    report = build_report()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        aliases = report["aliases"]
        idem = report["idempotency"]
        im = report["if_match_etag"]
        dto = report["dto"]
        try:
            shown = args.out.relative_to(ROOT)
        except ValueError:
            shown = args.out
        print(f"wrote {shown} in {time.time() - started:.1f}s")
        print(
            f"aliases: deprecated={aliases['total_deprecated_operations']} shadowed={aliases['shadowed_by_earlier_route']} "
            f"reachable_compat={aliases['reachable_compatibility_aliases']} unmapped={len(aliases['mapping']['unmapped'])}"
        )
        print(
            f"idempotency: writes={idem['write_operations']} contract={idem['contract_totals']} runtime={idem['runtime_totals']} "
            f"mismatches={len(idem['contract_runtime_mismatches'])} duplicates={len(idem['duplicate_header_parameters'])}"
        )
        print(
            f"if-match/etag: if_match={im['if_match_operations']} (required={im['if_match_required']}) "
            f"versioned_gets={im['versioned_get_operations_emit_etag']}/{im['get_operations']} "
            f"if_match_without_versioned_get={len(im['if_match_paths_without_versioned_get'])}"
        )
        print(
            f"dto: success_json={dto['success_json_responses']} addl_true={dto['success_responses_with_additional_properties_true']} "
            f"request_bodies={dto['json_request_bodies']} addl_true={dto['request_bodies_with_additional_properties_true']} "
            f"components={dto['runtime_component_schemas']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
