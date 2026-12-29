"""Regression pin for R-11: every mutating write requires Idempotency-Key; exempt writes allowlisted."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "deployment" / "runtime.openapi.json"
CONTRACT = ROOT / "contracts" / "openapi" / "openapi.json"
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

FS10_IDEMPOTENT_WRITES = {
    ("DELETE", "/api/v1/time-fences/{fence_id}"),
    ("DELETE", "/api/v1/time-fences/{id}"),
    ("PATCH", "/api/v1/allocation-strategies/{id}"),
    ("PATCH", "/api/v1/allocation-strategies/{strategy_id}"),
    ("PATCH", "/api/v1/demand-plans/{id}"),
    ("PATCH", "/api/v1/demand-plans/{id}/lines/{line_id}"),
    ("PATCH", "/api/v1/demand-plans/{plan_id}"),
    ("PATCH", "/api/v1/demand-plans/{plan_id}/lines/{line_id}"),
    ("PATCH", "/api/v1/drp/networks/{id}"),
    ("PATCH", "/api/v1/drp/networks/{network_id}"),
    ("PATCH", "/api/v1/planning-rules/{id}"),
    ("PATCH", "/api/v1/planning-rules/{rule_id}"),
    ("PATCH", "/api/v1/time-fences/{fence_id}"),
    ("PATCH", "/api/v1/time-fences/{id}"),
}


def _ops(spec: dict) -> dict[tuple[str, str], dict]:
    return {
        (method.upper(), path): operation
        for path, item in spec["paths"].items()
        for method, operation in item.items()
        if method in {"get", "post", "put", "patch", "delete"}
    }


def _header_state(operation: dict) -> str:
    headers = [
        parameter
        for parameter in operation.get("parameters") or []
        if parameter.get("in") == "header" and parameter.get("name") == "Idempotency-Key"
    ]
    if not headers:
        return "absent"
    return "required" if headers[0].get("required") else "optional"


def test_runtime_write_idempotency_counts_drop_absent_by_14() -> None:
    runtime = json.loads(RUNTIME.read_text(encoding="utf-8"))
    ops = _ops(runtime)
    contract_ops = _ops(json.loads(CONTRACT.read_text(encoding="utf-8")))
    assert len(runtime["paths"]) == 995 and len(ops) == 1282
    states: Counter[str] = Counter()
    fs_states: dict[str, Counter[str]] = {}
    required_ops = set()
    for key, operation in ops.items():
        if key[0] not in WRITE_METHODS:
            continue
        state = _header_state(operation)
        states[state] += 1
        feature_set = str(contract_ops[key].get("x-feature-set") or "?")
        fs_states.setdefault(feature_set, Counter())[state] += 1
        if state == "required":
            required_ops.add(key)
    assert dict(states) == {"required": 745, "absent": 20}
    assert FS10_IDEMPOTENT_WRITES <= required_ops
    assert fs_states["FS-10"] == {"required": 63}
    assert fs_states["FS-05"] == {"required": 54, "absent": 1}
    assert fs_states["FS-08"] == {"required": 101}
    assert fs_states["FS-09"] == {"required": 125, "absent": 3}
    assert fs_states["FS-11"] == {"required": 64}
    assert fs_states["FS-00"] == {"required": 68, "absent": 10}
    assert fs_states["FS-04"] == {"required": 49}
    assert _header_state(ops[("POST", "/api/v1/admin/sso-connections/{connection_id}/test")]) == "required"
    reconcile = contract_ops[("POST", "/api/v1/costs/reconcile")]
    assert reconcile["x-feature-set"] == "FS-05"
    assert _header_state(ops[("POST", "/api/v1/costs/reconcile")]) == "absent", (
        "read-only reconcile command takes no Idempotency-Key"
    )


def test_contract_runtime_idempotency_declarations_match() -> None:
    runtime_ops = _ops(json.loads(RUNTIME.read_text(encoding="utf-8")))
    contract_ops = _ops(json.loads(CONTRACT.read_text(encoding="utf-8")))
    assert set(contract_ops) == set(runtime_ops)
    assert all(_header_state(contract_ops[key]) == _header_state(runtime_ops[key]) for key in runtime_ops)
    assert all(
        {param["name"] for param in contract_ops[key].get("parameters") or []}
        == {param["name"] for param in runtime_ops[key].get("parameters") or []}
        for key in FS10_IDEMPOTENT_WRITES
    )


def test_api_residual_report_classifies_reconcile_and_clears_known_required(tmp_path: Path) -> None:
    out = tmp_path / "api-residuals.json"
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "api_residual_report.py"), "--out", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    idem = report["idempotency"]
    assert report["specs"]["contract_equals_runtime"] is True
    assert idem["contract_equals_runtime"] is True
    assert idem["contract_runtime_mismatches"] == []
    assert idem["duplicate_header_parameters"] == []
    assert idem["write_operations"] == 765
    assert idem["contract_totals"] == idem["runtime_totals"] == {"required": 745, "absent": 20}
    assert idem["by_feature_set"]["FS-10"] == {"required": 63}
    assert idem["by_feature_set"]["FS-05"] == {"required": 54, "absent": 1}
    assert idem["known_required_but_runtime_absent"] == []
    assert idem["runtime_writes_without_header_are_exempt"] is True
    assert len(idem["runtime_writes_without_header"]) == 20
    assert idem["exempt_write_count"] == 20
    assert idem["read_only_command_exemptions"] == [
        "POST /api/v1/assemblies/{assembly_id}/explode",
        "POST /api/v1/assemblies/{id}/explode",
        "POST /api/v1/available-to-build/calculate",
        "POST /api/v1/costs/reconcile",
        "POST /api/v1/coupons/validate",
        "POST /api/v1/numbered-inventory/fefo-plan",
        "POST /api/v1/numbered-inventory/validate",
        "POST /api/v1/price-lists/generate",
        "POST /api/v1/prices/resolve",
        "POST /api/v1/uom-conversions/resolve",
    ]
    assert "Read-only" in idem["read_only_command_exemption_reason"]
    assert "reconcile" in idem["read_only_command_exemption_reason"]
    assert idem["runtime_writes_without_header_are_exempt"] is True
    assert idem["exempt_operations"]["read_only_post_commands"] == idem["read_only_command_exemptions"]
    assert len(idem["exempt_operations"]["auth_session"]) == 6
    assert idem["exempt_operations"]["protocol"] == ["POST /api/v1/mcp"]
    assert len(idem["exempt_operations"]["single_use_token"]) == 1
    assert len(idem["exempt_operations"]["pre_tenant_bootstrap"]) == 2
    assert "every mutating external write" in idem["decision"]
    assert "Idempotency-Key" in idem["decision"]
    # Tranche 2: R-12 full If-Match enforcement + remaining gap paths, worksheet approval/refresh,
    # reporting revenue/feed: 995 paths / 1,282 ops (GET 517). All new writes are required.
    assert report["specs"]["runtime"] == {"paths": 995, "operations": 1282}
    etag = report["if_match_etag"]
    assert etag["get_operations"] == 517
    assert etag["versioned_get_operations_emit_etag"] == 232
    assert etag["paths_with_versioned_get"] == 172
    assert etag["if_match_operations"] == 141
    assert etag["if_match_optional"] == 141 and etag["if_match_required"] == 0
    assert etag["paths_with_if_match"] == 107
    # R-12 gap paths are closed (approval-definitions/number-sequences/tenant + planning-values GETs).
    gap_paths = {
        "/api/v1/admin/approval-definitions/{}",
        "/api/v1/admin/number-sequences/{}",
        "/api/v1/items/{}/locations/{}/planning-values",
        "/api/v1/items/{}/planning-values",
        "/api/v1/platform/tenants/{}",
    }
    assert gap_paths.isdisjoint(set(etag["if_match_paths_without_versioned_get"]))
    assert len(etag["if_match_paths_without_versioned_get"]) == 32
    assert etag["versioned_get_paths_without_if_match_count"] == 97
    assert etag["if_match_by_feature_set"]["FS-00"] == {"optional": 14}
    assert etag["if_match_by_feature_set"]["FS-04"] == {"optional": 9}
    assert etag["if_match_by_feature_set"]["FS-05"] == {"optional": 7}
    assert etag["if_match_by_feature_set"]["FS-07"] == {"optional": 2}
    assert etag["if_match_by_feature_set"]["FS-08"] == {"optional": 16}
    assert etag["if_match_by_feature_set"]["FS-09"] == {"optional": 29}
    assert etag["if_match_by_feature_set"]["FS-10"] == {"optional": 13}
    assert etag["if_match_by_feature_set"]["FS-11"] == {"optional": 7}
    assert etag["if_match_by_feature_set"]["FS-12"] == {"optional": 6}
    assert etag["if_match_by_feature_set"]["FS-13"] == {"optional": 4}
    assert etag["if_match_by_feature_set"]["FS-14"] == {"optional": 5}
    # R-13 T0 corrected request-body classification: optional nullable wrappers are typed models,
    # not loose bodies; 27 wrap permissive (extra="allow") targets; tranche 2 adds 4 request bodies
    # (worksheet approve/reject/refresh + revenue feed) -> 651 request bodies / 102 wrapped.
    dto = report["dto"]
    assert dto["json_request_bodies"] == 651
    assert dto["request_bodies_with_properties"] == 651
    assert dto["request_bodies_with_additional_properties_true"] == 319
    assert dto["loose_request_bodies_count"] == 0
    assert dto["loose_request_bodies_sample"] == []
    assert dto["optional_wrapped_request_bodies"] == 102
    assert dto["wrapped_permissive_targets"] == 27
