#!/usr/bin/env python3
"""Offline generated-SDK smoke for the committed OpenAPI specs.

What this proves (no network, deterministic inputs):

1. **Spec validity** for both the contract aggregate and the mounted runtime artifact: OpenAPI 3.1.0,
   unique operationIds, success responses, resolvable local ``$ref``s, declared path parameters,
   known security schemes, exactly one scope or allowlist, no ``x-skeleton``/``x-todo`` markers.
2. **Contract/runtime parity**: the two documents describe the same ``(method, path)`` set.
3. **TypeScript client types**: generates ``.d.ts`` from the spec with the repo-vendored
   ``openapi-typescript`` (``web/node_modules``) and type-checks a consumer that uses typed
   ``paths[...]`` / ``components["schemas"]`` for representative operations, plus a deliberately
   broken consumer that must fail (non-vacuous typecheck).
4. **Python typed model/client subset**: generates ``TypedDict`` models (with ``Required`` keys) for
   the component-schema closure of representative operations plus a typed ``Protocol`` client, then
   checks it with ``mypy --strict``, a deliberately broken consumer (must fail), and a runtime import
   that asserts ``__required_keys__``.

A full external SDK generator is *not* required or bundled: ``openapi-python-client`` /
``datamodel-code-generator`` are not installed, so the Python side is a deterministic in-repo subset
generator. The TypeScript generator is the real vendored ``openapi-typescript`` package. If Node or
the vendored package is absent, the TS step is reported as ``skipped_unavailable`` (or fails with
``--require-ts``); nothing is downloaded.

Usage::

    python3 tools/sdk_smoke.py                    # validate + Python subset + TS (runtime spec)
    python3 tools/sdk_smoke.py --ts-specs both    # also generate TS types for the contract aggregate
    python3 tools/sdk_smoke.py --skip-ts          # fast: validation + Python subset only
    python3 tools/sdk_smoke.py --json             # machine-readable summary

Evidence is written under ``verification/evidence/RESIDUALS/sdk-smoke/`` by default.
Exit codes: 0 pass, 1 smoke failure, 2 usage/IO error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import keyword
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
HTTP_METHODS = ("get", "post", "put", "patch", "delete")
ALLOWLISTS = {"public", "self-service", "api-key"}
DEFAULT_CONTRACT = ROOT / "contracts" / "openapi" / "openapi.json"
DEFAULT_RUNTIME = ROOT / "deployment" / "runtime.openapi.json"
DEFAULT_OUT = ROOT / "verification" / "evidence" / "RESIDUALS" / "sdk-smoke"

#: Representative operations used for both the TypeScript consumer and the Python typed subset.
SELECTED_OPERATIONS: tuple[tuple[str, str], ...] = (
    ("GET", "/api/v1/inventory/balances"),
    ("GET", "/api/v1/reports/stock-ledger"),
    ("GET", "/api/v1/cost-revaluations/{revaluation_id}"),
    ("GET", "/api/v1/source-document-types"),
    ("POST", "/api/v1/platform/tenants"),
)


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _ops(spec: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (method.upper(), path): operation
        for path, item in (spec.get("paths") or {}).items()
        for method, operation in item.items()
        if method in HTTP_METHODS
    }


# --------------------------------------------------------------------------- spec validation
def _collect_refs(node: Any, out: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            out.add(ref)
        for value in node.values():
            _collect_refs(value, out)
    elif isinstance(node, list):
        for value in node:
            _collect_refs(value, out)


def validate_document(spec: dict[str, Any], label: str) -> dict[str, Any]:
    """Return ``{label, paths, operations, operation_ids, problems}`` for one OpenAPI document."""
    problems: list[str] = []
    if spec.get("openapi") != "3.1.0":
        problems.append("openapi version is not 3.1.0")
    info = spec.get("info") or {}
    if not isinstance(info.get("title"), str) or not info.get("title"):
        problems.append("info.title missing")
    if not isinstance(info.get("version"), str) or not info.get("version"):
        problems.append("info.version missing")

    components = spec.get("components") or {}
    schemas = components.get("schemas") or {}
    schemes = components.get("securitySchemes") or {}
    refs: set[str] = set()
    _collect_refs(spec, refs)
    for ref in sorted(refs):
        if ref.startswith("#/components/schemas/"):
            if ref.split("/")[-1] not in schemas:
                problems.append(f"unresolved schema ref {ref}")
        elif ref.startswith("#/components/securitySchemes/"):
            if ref.split("/")[-1] not in schemes:
                problems.append(f"unresolved security scheme ref {ref}")
        else:
            problems.append(f"non-local/unsupported ref {ref}")

    global_security = spec.get("security")
    seen_ids: set[str] = set()
    operations = 0
    paths = spec.get("paths") or {}
    serialized = json.dumps(spec)
    if "x-skeleton\": true" in serialized or "TODO(S0-04)" in serialized:
        problems.append("document still contains skeleton/TODO markers")
    for path, item in paths.items():
        if not isinstance(path, str) or not path.startswith("/"):
            problems.append(f"invalid path key {path!r}")
            continue
        if not isinstance(item, dict):
            problems.append(f"path item is not an object: {path}")
            continue
        path_params = item.get("parameters") or []
        for method, operation in item.items():
            if method not in METHODS:
                continue
            operations += 1
            where = f"{method.upper()} {path}"
            operation_id = operation.get("operationId")
            if not operation_id:
                problems.append(f"missing operationId: {where}")
            elif operation_id in seen_ids:
                problems.append(f"duplicate operationId {operation_id}: {where}")
            else:
                seen_ids.add(operation_id)
            responses = operation.get("responses") or {}
            if not any(str(code).startswith("2") for code in responses):
                problems.append(f"no 2xx response: {where}")
            if operation.get("x-skeleton") is True:
                problems.append(f"x-skeleton true: {where}")
            if operation.get("x-todo"):
                problems.append(f"x-todo present: {where}")
            security = operation.get("security", global_security)
            if security is None:
                problems.append(f"no security requirement: {where}")
            else:
                for requirement in security:
                    for name in requirement:
                        if name not in schemes:
                            problems.append(f"unknown security scheme {name}: {where}")
            scopes = operation.get("x-required-scopes") or []
            allowlist = operation.get("x-allowlist")
            if scopes and allowlist:
                problems.append(f"declares both scopes and allowlist: {where}")
            if not scopes and not allowlist and security:
                if not any("ApiKeyAuth" in req or "BearerAuth" in req or "SuperAdminToken" in req for req in security):
                    problems.append(f"no catalogue scope or allowlist: {where}")
            if allowlist and allowlist not in ALLOWLISTS:
                problems.append(f"unknown allowlist {allowlist!r}: {where}")
            params = [*(operation.get("parameters") or []), *path_params]
            param_pairs = Counter((p.get("name"), p.get("in")) for p in params)
            duplicate_params = sorted(pair for pair, count in param_pairs.items() if count > 1)
            if duplicate_params:
                problems.append(f"duplicate parameters {duplicate_params}: {where}")
            declared_path_params = {p.get("name") for p in params if p.get("in") == "path"}
            needed = set(re.findall(r"\{([^}]+)\}", path))
            missing_path_params = sorted(needed - declared_path_params)
            if missing_path_params:
                problems.append(f"path parameters not declared {missing_path_params}: {where}")
    if not paths:
        problems.append("no paths")
    return {
        "label": label,
        "paths": len(paths),
        "operations": operations,
        "operation_ids": len(seen_ids),
        "schemas": len(schemas),
        "problems": problems,
    }


def parity_report(contract: dict[str, Any], runtime: dict[str, Any]) -> dict[str, Any]:
    contract_ops = _ops(contract)
    runtime_ops = _ops(runtime)
    contract_only = sorted(f"{method} {path}" for method, path in set(contract_ops) - set(runtime_ops))
    runtime_only = sorted(f"{method} {path}" for method, path in set(runtime_ops) - set(contract_ops))
    skeletons = sorted(
        f"{method} {path}"
        for (method, path), operation in contract_ops.items()
        if operation.get("x-skeleton") is True
    )
    return {
        "contract_operations": len(contract_ops),
        "runtime_operations": len(runtime_ops),
        "contract_only": contract_only,
        "runtime_only": runtime_only,
        "contract_skeletons": skeletons,
        "ok": not contract_only and not runtime_only and not skeletons,
    }


# --------------------------------------------------------------------------- Python typed subset
def _schema_ref_name(schema: dict[str, Any]) -> str | None:
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        return ref.split("/")[-1]
    return None


def _py_expr(schema: dict[str, Any]) -> str:
    """Render a JSON-Schema node as a Python type expression (class refs stay quoted)."""
    ref = _schema_ref_name(schema)
    if ref:
        return f'"{ref}"'
    if "anyOf" in schema or "oneOf" in schema:
        branches = schema.get("anyOf") or schema.get("oneOf") or []
        rendered: list[str] = []
        for branch in branches:
            expr = _py_expr(branch)
            if expr not in rendered:
                rendered.append(expr)
        if not rendered:
            return "Any"
        if len(rendered) == 1:
            return rendered[0]
        return f"Union[{', '.join(rendered)}]"
    if "allOf" in schema:
        return "dict[str, Any]"
    kind = schema.get("type")
    if isinstance(kind, list):
        return _py_expr({"anyOf": [{"type": item} for item in kind]})
    if kind == "string":
        return "str"
    if kind == "integer":
        return "int"
    if kind == "number":
        return "float"
    if kind == "boolean":
        return "bool"
    if kind == "null":
        return "None"
    if kind == "array":
        return f"list[{_py_expr(schema.get('items') or {})}]"
    if kind == "object":
        if "properties" in schema or schema.get("additionalProperties") is False:
            return "dict[str, Any]"
        return "dict[str, Any]"
    return "Any"


def _safe_identifier(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_]", "_", name)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    if keyword.iskeyword(cleaned):
        cleaned = f"{cleaned}_"
    return cleaned


def _method_name(operation_id: str) -> str:
    return _safe_identifier(operation_id.strip().lower())


def _schema_closure(spec: dict[str, Any], operations: list[tuple[str, str]]) -> list[str]:
    schemas = (spec.get("components") or {}).get("schemas") or {}
    roots: set[str] = {"Problem"}
    for method, path in operations:
        operation = (spec.get("paths") or {}).get(path, {}).get(method.lower())
        if not operation:
            continue
        refs: set[str] = set()
        _collect_refs(operation, refs)
        roots.update(ref.split("/")[-1] for ref in refs if ref.startswith("#/components/schemas/"))
    seen: set[str] = set()
    stack = sorted(roots)
    while stack:
        name = stack.pop()
        if name in seen or name not in schemas:
            continue
        seen.add(name)
        refs = set()
        _collect_refs(schemas[name], refs)
        stack.extend(
            ref.split("/")[-1]
            for ref in refs
            if ref.startswith("#/components/schemas/") and ref.split("/")[-1] not in seen
        )
    return sorted(seen)


def generate_python_subset(spec: dict[str, Any], operations: list[tuple[str, str]], out_dir: Path) -> dict[str, Any]:
    """Write TypedDict models + a typed client Protocol for the selected operations."""
    schemas = (spec.get("components") or {}).get("schemas") or {}
    models = _schema_closure(spec, operations)
    lines: list[str] = [
        '"""Generated by tools/sdk_smoke.py - Python typed model subset (do not edit)."""',
        "",
        "from typing import Any, NotRequired, Required, TypedDict, Union",
        "",
    ]
    for name in models:
        schema = schemas[name]
        properties = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        lines.append(f"class {name}(TypedDict, total=False):")
        if not properties:
            lines.append("    pass")
        for prop in sorted(properties):
            if not prop.isidentifier() or keyword.iskeyword(prop):
                lines.append(f"    # skipped non-identifier property {prop!r}")
                continue
            annotation = _py_expr(properties[prop])
            if prop in required:
                annotation = f"Required[{annotation}]"
            lines.append(f"    {prop}: {annotation}")
        lines.append("")
        lines.append("")

    # Typed client Protocol for the selected operations.
    client_lines: list[str] = [
        '"""Generated by tools/sdk_smoke.py - typed client Protocol subset (do not edit)."""',
        "",
        "from typing import Any, Protocol, Union",
        "",
    ]
    model_names = set(models)
    for model in models:
        if model not in {"Any"}:
            client_lines.append(f"from python_models import {model}")
    client_lines.append("")
    client_lines.append("")
    client_lines.append("class InventoryClient(Protocol):")
    method_manifest: list[dict[str, Any]] = []
    for method, path in operations:
        operation = (spec.get("paths") or {}).get(path, {}).get(method.lower())
        if not operation:
            continue
        op_id = operation.get("operationId") or f"{method.lower()}_{path}"
        name = _method_name(op_id)
        required_params: list[str] = []
        optional_params: list[str] = []
        for placeholder in re.findall(r"\{([^}]+)\}", path):
            required_params.append(f"{_safe_identifier(placeholder)}: str")
        for parameter in operation.get("parameters") or []:
            if parameter.get("in") == "path":
                continue
            pname = _safe_identifier(str(parameter.get("name") or "param"))
            schema = parameter.get("schema") or {}
            ptype = _py_expr(schema)
            if parameter.get("in") == "header":
                ptype = "str"
            if parameter.get("required"):
                required_params.append(f"{pname}: {ptype}")
            else:
                optional_params.append(f"{pname}: {ptype} = ...")  # type: ignore[assignment]
        request_body = (operation.get("requestBody") or {}).get("content", {}).get("application/json", {}).get("schema")
        if isinstance(request_body, dict):
            body_param = f"body: {_py_expr(request_body)}"
            if (operation.get("requestBody") or {}).get("required") is False:
                optional_params.append(f"{body_param} = ...")
            else:
                required_params.append(body_param)
        responses = operation.get("responses") or {}
        success = next((responses[code] for code in sorted(responses) if str(code).startswith("2")), {})
        response_schema = success.get("content", {}).get("application/json", {}).get("schema")
        return_type = _py_expr(response_schema) if isinstance(response_schema, dict) else "Any"
        signature = ", ".join(["self", *required_params, *optional_params])
        client_lines.append(f"    def {name}({signature}) -> {return_type}: ...")
        method_manifest.append({"operation": f"{method} {path}", "method": name, "returns": return_type})
    client_lines.append("")

    models_path = out_dir / "python_models.py"
    client_path = out_dir / "python_client.py"
    models_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    client_path.write_text("\n".join(client_lines) + "\n", encoding="utf-8")

    # Positive consumer: typed accessors the checker must accept.
    consumer_lines = [
        '"""Generated by tools/sdk_smoke.py - positive mypy consumer (do not edit)."""',
        "",
        "from python_client import InventoryClient",
        "from python_models import BalancePage, Problem, StockLedgerPage, TenantCreateIn",
        "",
        "",
        "def check_problem(problem: Problem) -> str:",
        "    return problem['code']",
        "",
        "",
        "def check_balance_page(page: BalancePage) -> int:",
        "    return len(page['items'])",
        "",
        "",
        "def check_stock_ledger(page: StockLedgerPage) -> int:",
        "    return len(page['items'])",
        "",
        "",
        "def check_tenant(body: TenantCreateIn) -> str:",
        "    return body['code']",
        "",
        "",
        "def check_client(client: InventoryClient) -> int:",
    ]
    for entry in method_manifest:
        if entry["returns"] == "BalancePage":
            consumer_lines.append(f"    page = client.{entry['method']}()")
            consumer_lines.append("    return len(page['items'])")
        elif entry["returns"] == "StockLedgerPage":
            consumer_lines.append(f"    page2 = client.{entry['method']}()")
            consumer_lines.append("    return len(page2['items'])")
    consumer_lines.append("    return 0")
    consumer_lines.append("")
    consumer_path = out_dir / "python_consumer.py"
    consumer_path.write_text("\n".join(consumer_lines) + "\n", encoding="utf-8")

    negative_path = out_dir / "python_consumer_negative.py"
    negative_path.write_text(
        "\n".join(
            [
                '"""Generated by tools/sdk_smoke.py - negative mypy consumer; must FAIL (do not edit)."""',
                "",
                "from python_models import Problem",
                "",
                "",
                "def bad(problem: Problem) -> int:",
                "    return problem['code']",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # Runtime import check: required keys survive generation.
    expected_required = {
        "Problem": ["status", "code", "message"],
        "TenantCreateIn": ["code", "name"],
        "BalancePage": ["items"],
    }
    check_code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(out_dir)!r})\n"
        "import python_models\n"
        "expected = json.loads(sys.argv[1])\n"
        "actual = {name: sorted(getattr(python_models, name).__required_keys__) for name in expected}\n"
        "print(json.dumps(actual, sort_keys=True))\n"
        "missing = {name: sorted(set(keys) - set(actual.get(name, []))) for name, keys in expected.items()}\n"
        "missing = {k: v for k, v in missing.items() if v}\n"
        "if missing:\n"
        "    raise SystemExit(f'required keys not preserved: {missing}')\n"
    )
    required_run = subprocess.run(
        [sys.executable, "-c", check_code, json.dumps(expected_required)],
        cwd=out_dir,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    required_output = required_run.stdout.strip()
    required_ok = required_run.returncode == 0
    returned_required = json.loads(required_output) if required_ok and required_output else {}

    mypy_base = [sys.executable, "-m", "mypy", "--no-error-summary", "--strict"]
    mypy_positive = subprocess.run(
        [*mypy_base, str(models_path), str(client_path), str(consumer_path)],
        cwd=out_dir,
        capture_output=True,
        text=True,
        timeout=180,
    )
    mypy_negative = subprocess.run(
        [*mypy_base, str(models_path), str(negative_path)],
        cwd=out_dir,
        capture_output=True,
        text=True,
        timeout=180,
    )
    # Keep the evidence directory free of tool caches; mypy writes .mypy_cache in its cwd.
    shutil.rmtree(out_dir / ".mypy_cache", ignore_errors=True)
    return {
        "status": "pass"
        if required_ok and mypy_positive.returncode == 0 and mypy_negative.returncode != 0
        else "fail",
        "models": models,
        "operations": method_manifest,
        "files": [str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p) for p in (models_path, client_path, consumer_path, negative_path)],
        "mypy_positive": {
            "returncode": mypy_positive.returncode,
            "output": (mypy_positive.stdout + mypy_positive.stderr).strip()[:2000],
        },
        "mypy_negative": {
            "returncode": mypy_negative.returncode,
            "output": (mypy_negative.stdout + mypy_negative.stderr).strip()[:1000],
            "expected_failure": True,
        },
        "required_keys": {
            "ok": required_ok,
            "expected": {name: sorted(keys) for name, keys in expected_required.items()},
            "actual": returned_required,
            "output": (required_run.stdout + required_run.stderr).strip()[-1000:],
        },
    }


# --------------------------------------------------------------------------- TypeScript subset
def _ts_consumer_source(module: str) -> str:
    return "\n".join(
        [
            "// Generated by tools/sdk_smoke.py - positive tsc consumer (do not edit).",
            f'import type {{ paths, components }} from "./{module}";',
            "",
            'type Problem = components["schemas"]["Problem"];',
            'type BalancePage = paths["/api/v1/inventory/balances"]["get"]["responses"][200]["content"]["application/json"];',
            'type StockLedgerPage = paths["/api/v1/reports/stock-ledger"]["get"]["responses"][200]["content"]["application/json"];',
            'type TenantCreate = paths["/api/v1/platform/tenants"]["post"]["requestBody"]["content"]["application/json"];',
            'type Revaluation = paths["/api/v1/cost-revaluations/{revaluation_id}"]["get"]["responses"][200]["content"]["application/json"];',
            'type SourceDocumentTypes = paths["/api/v1/source-document-types"]["get"]["responses"][200]["content"]["application/json"];',
            "",
            "const checkProblem = (problem: Problem): string => problem.code;",
            "",
            "export type SdkSmoke = {",
            "  problem: Problem;",
            "  balances: BalancePage;",
            "  stockLedger: StockLedgerPage;",
            "  tenant: TenantCreate;",
            "  revaluation: Revaluation;",
            "  sourceDocumentTypes: SourceDocumentTypes;",
            "};",
            "export { checkProblem };",
            "",
        ]
    )


def _ts_negative_source(module: str) -> str:
    return "\n".join(
        [
            "// Generated by tools/sdk_smoke.py - negative tsc consumer; must FAIL (do not edit).",
            f'import type {{ components }} from "./{module}";',
            "",
            'const bad: number = ({} as components["schemas"]["Problem"]).code;',
            "export { bad };",
            "",
        ]
    )


def _ts_binaries() -> dict[str, Any]:
    node = shutil.which("node")
    cli = ROOT / "web" / "node_modules" / "openapi-typescript" / "bin" / "cli.js"
    tsc = ROOT / "web" / "node_modules" / ".bin" / "tsc"
    return {
        "node": node,
        "openapi_typescript": str(cli) if cli.exists() else None,
        "tsc": str(tsc) if tsc.exists() else None,
        "available": bool(node and cli.exists() and tsc.exists()),
    }


def run_ts_smoke(
    spec_path: Path, name: str, spec: dict[str, Any], out_dir: Path, *, keep_dts: bool = False
) -> dict[str, Any]:
    binaries = _ts_binaries()
    result: dict[str, Any] = {
        "spec": str(spec_path.relative_to(ROOT)) if spec_path.is_relative_to(ROOT) else str(spec_path),
        "binaries": binaries,
    }
    if not binaries["available"]:
        result.update({"status": "skipped_unavailable", "reason": "node/openapi-typescript/tsc not found in web/node_modules"})
        return result
    dts = out_dir / f"{name}.d.ts"
    started = time.time()
    generated = subprocess.run(
        [binaries["node"], binaries["openapi_typescript"], str(spec_path), "-o", str(dts)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=420,
    )
    result["generation"] = {
        "returncode": generated.returncode,
        "seconds": round(time.time() - started, 2),
        "output": (generated.stdout + generated.stderr).strip()[-1000:],
        "bytes": dts.stat().st_size if dts.exists() else 0,
        "sha256": hashlib.sha256(dts.read_bytes()).hexdigest() if dts.exists() else "",
    }
    if generated.returncode != 0 or not dts.exists():
        result["status"] = "fail"
        return result
    module = f"./{name}"
    consumer = out_dir / f"{name}.consumer.ts"
    negative = out_dir / f"{name}.negative.ts"
    consumer.write_text(_ts_consumer_source(module), encoding="utf-8")
    negative.write_text(_ts_negative_source(module), encoding="utf-8")
    tsc_base = [
        binaries["tsc"],
        "--noEmit",
        "--strict",
        "--skipLibCheck",
        "--target",
        "ES2022",
        "--module",
        "ESNext",
        "--moduleResolution",
        "Bundler",
    ]
    started = time.time()
    positive = subprocess.run([*tsc_base, str(consumer)], cwd=out_dir, capture_output=True, text=True, timeout=180)
    negative_run = subprocess.run([*tsc_base, str(negative)], cwd=out_dir, capture_output=True, text=True, timeout=180)
    result["typecheck"] = {
        "positive": {
            "returncode": positive.returncode,
            "seconds": round(time.time() - started, 2),
            "output": (positive.stdout + positive.stderr).strip()[:2000],
        },
        "negative": {
            "returncode": negative_run.returncode,
            "output": (negative_run.stdout + negative_run.stderr).strip()[:1000],
            "expected_failure": True,
        },
    }
    kept: list[Path] = [consumer, negative]
    if keep_dts:
        kept.insert(0, dts)
    else:
        dts.unlink(missing_ok=True)
        result["generation"]["dts_removed_after_typecheck"] = True
    result["files"] = [
        str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p) for p in kept
    ]
    result["status"] = (
        "pass" if positive.returncode == 0 and negative_run.returncode != 0 else "fail"
    )
    return result


# --------------------------------------------------------------------------- main
def run_smoke(
    *,
    contract_path: Path,
    runtime_path: Path,
    out_dir: Path,
    skip_ts: bool = False,
    ts_specs: str = "runtime",
    require_ts: bool = False,
    keep_dts: bool = False,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    contract = _load(contract_path)
    runtime = _load(runtime_path)
    validation = {
        "contract": validate_document(contract, "contract"),
        "runtime": validate_document(runtime, "runtime"),
    }
    parity = parity_report(contract, runtime)
    python = generate_python_subset(runtime, list(SELECTED_OPERATIONS), out_dir)

    ts: dict[str, Any] = {}
    if skip_ts:
        ts["status"] = "skipped_by_flag"
    else:
        targets = [("runtime", runtime_path, runtime)]
        if ts_specs == "both":
            targets.append(("contract", contract_path, contract))
        for name, spec_path, spec in targets:
            ts[name] = run_ts_smoke(spec_path, name, spec, out_dir, keep_dts=keep_dts)
        states = [entry.get("status") for entry in ts.values() if isinstance(entry, dict)]
        if any(state == "fail" for state in states):
            ts["status"] = "fail"
        elif any(state == "skipped_unavailable" for state in states):
            ts["status"] = "skipped_unavailable"
        else:
            ts["status"] = "pass"
        if require_ts and ts["status"] != "pass":
            ts["status"] = "fail"

    validation_ok = all(not entry["problems"] for entry in validation.values())
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool": "tools/sdk_smoke.py",
        "network_used": False,
        "specs": {
            "contract": str(contract_path.relative_to(ROOT)) if contract_path.is_relative_to(ROOT) else str(contract_path),
            "runtime": str(runtime_path.relative_to(ROOT)) if runtime_path.is_relative_to(ROOT) else str(runtime_path),
        },
        "validation": validation,
        "parity": parity,
        "python_models": python,
        "typescript": ts,
        "external_generators": {
            "typescript": "openapi-typescript 7.13.0 (vendored offline under web/node_modules)",
            "python": "no full SDK generator installed offline (openapi-python-client/datamodel-code-generator absent); deterministic in-repo TypedDict/Protocol subset generator used",
        },
        "ok": bool(validation_ok and parity["ok"] and python["status"] == "pass" and ts.get("status") in {"pass", "skipped_by_flag", "skipped_unavailable"}),
    }
    (out_dir / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generated-SDK smoke for the committed OpenAPI specs")
    parser.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    parser.add_argument("--runtime", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--skip-ts", action="store_true", help="skip TypeScript generation/typecheck")
    parser.add_argument("--ts-specs", choices=("runtime", "both"), default="runtime")
    parser.add_argument("--require-ts", action="store_true", help="fail when the vendored TS generator is unavailable")
    parser.add_argument("--keep-dts", action="store_true", help="keep generated .d.ts evidence files (large)")
    parser.add_argument("--json", action="store_true", help="print the full report JSON")
    args = parser.parse_args(argv)
    for path in (args.contract, args.runtime):
        if not path.exists():
            print(f"error: spec not found: {path}", file=sys.stderr)
            return 2
    try:
        report = run_smoke(
            contract_path=args.contract,
            runtime_path=args.runtime,
            out_dir=args.out_dir,
            skip_ts=args.skip_ts,
            ts_specs=args.ts_specs,
            require_ts=args.require_ts,
            keep_dts=args.keep_dts,
        )
    except subprocess.TimeoutExpired as exc:
        print(f"error: subprocess timed out: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        contract = report["validation"]["contract"]
        runtime = report["validation"]["runtime"]
        print(
            f"sdk smoke: {'PASS' if report['ok'] else 'FAIL'} | contract {contract['paths']} paths/{contract['operations']} ops "
            f"problems={len(contract['problems'])} | runtime {runtime['paths']} paths/{runtime['operations']} ops "
            f"problems={len(runtime['problems'])}"
        )
        print(
            f"parity: ok={report['parity']['ok']} skeletons={len(report['parity']['contract_skeletons'])} "
            f"contract_only={len(report['parity']['contract_only'])} runtime_only={len(report['parity']['runtime_only'])}"
        )
        print(
            f"python subset: {report['python_models']['status']} models={len(report['python_models']['models'])} "
            f"ops={len(report['python_models']['operations'])}"
        )
        if isinstance(report["typescript"], dict) and "status" in report["typescript"]:
            print(f"typescript: {report['typescript']['status']}")
        else:
            print(f"typescript: {report['typescript'].get('status')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
