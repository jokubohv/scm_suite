"""Phase 1 API-contract hardening for the 88 previously mounted ``x-skeleton`` operations.

At baseline ``8058075`` FS-01 ``item.master`` (59 ops), FS-15 ``reporting.readmodels`` (24 ops) and
the five FS-04 ``inventory.balances`` reads were mounted at runtime but declared in the aggregate as
placeholder skeletons with no response schema, 31 item-master writes without request bodies and no
``security``. These tests pin the implementation-backed result: real bodies, runtime security,
single catalogued scopes and unchanged idempotency-header semantics.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
AGGREGATE = ROOT / "contracts/openapi/openapi.json"
RUNTIME = ROOT / "deployment/runtime.openapi.json"
METHODS = ("get", "post", "put", "patch", "delete")
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
TARGET_FEATURE_SETS = {"FS-01", "FS-15"}
BALANCE_READ_PATHS = frozenset(
    {
        "/api/v1/inventory/availability",
        "/api/v1/inventory/balances",
        "/api/v1/inventory/balances/by-bin",
        "/api/v1/inventory/balances/by-lot",
        "/api/v1/inventory/in-transit",
    }
)


def _ops(document: dict) -> dict[tuple[str, str], dict]:
    return {
        (method.upper(), path): operation
        for path, item in document["paths"].items()
        for method, operation in item.items()
        if method in METHODS
    }


@pytest.fixture(scope="module")
def aggregate() -> dict:
    return json.loads(AGGREGATE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def runtime_ops() -> dict[tuple[str, str], dict]:
    return _ops(json.loads(RUNTIME.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def aggregate_ops(aggregate: dict) -> dict[tuple[str, str], dict]:
    return _ops(aggregate)


def _target_ops(aggregate_ops: dict[tuple[str, str], dict], runtime_ops: dict[tuple[str, str], dict]) -> set[tuple[str, str]]:
    """Mounted operations of the three hardened surfaces (FS-04 restricted to its five reads)."""
    target = {
        key
        for key, operation in aggregate_ops.items()
        if operation.get("x-feature-set") in TARGET_FEATURE_SETS and key in runtime_ops
    }
    target |= {("GET", path) for path in BALANCE_READ_PATHS}
    return target


def test_skeletons_are_gone_and_contract_matches_runtime(
    aggregate: dict, aggregate_ops: dict, runtime_ops: dict
) -> None:
    skeletons = {key for key, operation in aggregate_ops.items() if operation.get("x-skeleton") is True}
    assert skeletons == set(), f"contract-only skeleton operations must be gone: {sorted(skeletons)}"
    assert all(operation.get("x-skeleton") is False for operation in aggregate_ops.values())
    assert all(not operation.get("x-todo") for operation in aggregate_ops.values())
    # The Phase 4 residual sweep removed the 11 contract-only skeleton rows from FS-04/FS-05/FS-00
    # (5 malformed spec-stitching paths, 5 unimplemented action duplicates, GET /openapi.json). The
    # committed aggregate now documents exactly the mounted runtime operations.
    assert set(aggregate_ops) == set(runtime_ops), (
        f"contract/runtime op mismatch: contract-only={sorted(set(aggregate_ops) - set(runtime_ops))}, "
        f"runtime-only={sorted(set(runtime_ops) - set(aggregate_ops))}"
    )
    assert set(aggregate["paths"]) == set(json.loads(RUNTIME.read_text(encoding="utf-8"))["paths"])
    counts = aggregate["x-counts"]
    assert counts["skeleton_operations"] == 0
    assert counts["implemented_operations"] == len(aggregate_ops) == len(runtime_ops)
    assert counts["operations"] == len(aggregate_ops)
    assert counts["paths"] == len(aggregate["paths"])

    target = _target_ops(aggregate_ops, runtime_ops)
    # 69 mounted item-master ops (59 spec + 3 additions + 5 R-12 GETs + 2 planning snapshot GETs)
    # + 27 reporting ops (24 + D-13 period summary + 2 revenue reports) + 1 D-13 export + 5 balance reads.
    assert len(target) == 102
    for key in sorted(target):
        operation = aggregate_ops[key]
        assert operation.get("x-implemented") is True, key
        assert operation.get("x-skeleton") is False, key
        assert not operation.get("x-todo"), key
        assert "TODO(S0-04)" not in json.dumps(operation), key
        assert any(code in operation["responses"] for code in ("200", "201", "202", "204")), key


def test_target_families_carry_runtime_security(
    aggregate_ops: dict, runtime_ops: dict
) -> None:
    for key in sorted(_target_ops(aggregate_ops, runtime_ops)):
        operation = aggregate_ops[key]
        runtime = runtime_ops[key]
        assert operation.get("security"), key
        assert operation.get("security") == runtime.get("security"), key
        assert {"BearerAuth", "ApiKeyAuth"} <= {name for requirement in operation["security"] for name in requirement}, key


def test_item_master_writes_carry_runtime_request_bodies(
    aggregate_ops: dict, runtime_ops: dict
) -> None:
    item_master = {key: operation for key, operation in aggregate_ops.items() if operation.get("x-feature-set") == "FS-01"}
    writes = {key: operation for key, operation in item_master.items() if key[0] in WRITE_METHODS}
    assert len(writes) == 37
    runtime_with_body = {key for key in writes if "requestBody" in runtime_ops[key]}
    assert len(runtime_with_body) == 33, "31 previously missing bodies + the 2 mounted additions with bodies"
    missing = sorted(key for key in runtime_with_body if "requestBody" not in writes[key])
    assert missing == [], f"item-master writes without request body: {missing}"
    for key in runtime_with_body:
        schema = writes[key]["requestBody"]["content"]["application/json"]["schema"]
        assert schema.get("properties"), key


def test_idempotency_header_semantics_are_preserved_from_runtime(
    aggregate_ops: dict, runtime_ops: dict
) -> None:
    """The builder copies the runtime header declaration; it does not invent ``required: true``."""

    def headers(operation: dict) -> dict[str, bool]:
        return {
            parameter["name"]: bool(parameter.get("required"))
            for parameter in operation.get("parameters") or []
            if parameter.get("in") == "header" and parameter.get("name") == "Idempotency-Key"
        }

    for key in sorted(_target_ops(aggregate_ops, runtime_ops)):
        assert headers(aggregate_ops[key]) == headers(runtime_ops[key]), key

    item_master = [operation for operation in aggregate_ops.values() if operation.get("x-feature-set") == "FS-01"]
    optional = sum(1 for operation in item_master if headers(operation) == {"Idempotency-Key": False})
    required = sum(1 for operation in item_master if headers(operation) == {"Idempotency-Key": True})
    assert (optional, required) == (0, 36), "item-master/FS-01 runtime/contract declare all 36 write headers required"
    hinted = sum(1 for operation in item_master if operation.get("x-idempotency"))
    # R-11: the FS-01 spec was aligned so every write declares Idempotency-Key (34 x-idempotency hints;
    # was 24 before the R-11 doc alignment). The builder still copies runtime declarations verbatim.
    assert hinted == 34, "FS-01 spec x-idempotency hints must match the R-11-aligned FS-01 spec (34)"


def test_write_idempotency_headers_match_runtime_and_have_no_duplicates(
    aggregate_ops: dict, runtime_ops: dict
) -> None:
    """Builders copy runtime parameters verbatim; no fabricated or duplicate Idempotency-Key headers."""
    from collections import Counter

    def headers(operation: dict) -> list[tuple[str, bool]]:
        return [
            (parameter["name"], bool(parameter.get("required")))
            for parameter in operation.get("parameters") or []
            if parameter.get("in") == "header" and parameter.get("name") == "Idempotency-Key"
        ]

    for key in sorted(aggregate_ops):
        declared = headers(aggregate_ops[key])
        assert len(declared) <= 1, f"duplicate Idempotency-Key header on {key}: {declared}"
        assert declared == headers(runtime_ops[key]), key

    write_methods = {"POST", "PUT", "PATCH", "DELETE"}
    states = Counter()
    for key, operation in runtime_ops.items():
        if key[0] not in write_methods:
            continue
        declared = headers(operation)
        states["absent" if not declared else ("required" if declared[0][1] else "optional")] += 1
    # 767 write operations: every mutating write requires Idempotency-Key (746); the 21 writes
    # without a header are the documented exemptions (read-only POST commands, auth/session, MCP,
    # single-use invitation acceptance, pre-tenant bootstrap). No optional headers remain.
    # The contract mirrors runtime exactly.
    assert dict(states) == {"required": 746, "absent": 21}


def test_target_scopes_are_single_and_catalogued(aggregate_ops: dict, runtime_ops: dict) -> None:
    permissions = json.loads((ROOT / "design/permissions.json").read_text(encoding="utf-8"))
    catalogue = {entry["scope"] for entry in permissions["catalogue"]}
    for key in sorted(_target_ops(aggregate_ops, runtime_ops)):
        scopes = aggregate_ops[key].get("x-required-scopes") or []
        assert len(scopes) == 1, (key, scopes)
        assert scopes[0] in catalogue, (key, scopes)
    assert aggregate_ops[("GET", "/api/v1/reports/stock-ledger")]["x-required-scopes"] == ["reporting.cost.view"]
    for path in BALANCE_READ_PATHS:
        assert aggregate_ops[("GET", path)]["x-required-scopes"] == ["inventory.balance.read"]


def test_problem_schema_matches_runtime_and_super_admin_scheme_is_defined(aggregate: dict) -> None:
    problem = aggregate["components"]["schemas"]["Problem"]
    assert problem["required"] == ["status", "code", "message"]
    assert {"status", "code", "message", "title", "type", "details", "correlation_id", "trace_id"} <= set(
        problem["properties"]
    )
    schemes = aggregate["components"]["securitySchemes"]
    assert {"BearerAuth", "ApiKeyAuth", "SuperAdminToken"} <= set(schemes)
    assert aggregate["security"] == [{"BearerAuth": []}, {"ApiKeyAuth": []}]
    assert aggregate["paths"]["/api/v1/auth/login"]["post"]["security"] == []
    assert aggregate["paths"]["/api/v1/mcp"]["get"]["security"] == [{"ApiKeyAuth": []}]
    bootstrap = aggregate["paths"]["/api/v1/bootstrap/tenants"]["post"]
    assert bootstrap["security"] == [{"SuperAdminToken": []}]


def test_alias_routes_are_deprecated_in_runtime_and_contract(runtime_ops: dict, aggregate_ops: dict) -> None:
    runtime_deprecated = {key for key, operation in runtime_ops.items() if operation.get("deprecated")}
    contract_deprecated = {key for key, operation in aggregate_ops.items() if operation.get("deprecated")}
    # 276 true route aliases: 271 shadowed legacy spellings + 5 reachable FS-00/FS-05 compatibility
    # aliases. Item-master's item-alias domain endpoints (resolve/list/add) are canonical features and
    # opt out of the name heuristic with deprecated=False (they are not route aliases).
    assert len(runtime_deprecated) == 276
    assert runtime_deprecated == contract_deprecated
    assert ("GET", "/api/v1/inventory/balances") not in runtime_deprecated
    assert ("POST", "/api/v1/inventory-adjustments") not in runtime_deprecated
    for key in (
        ("GET", "/api/v1/items/resolve/alias"),
        ("GET", "/api/v1/items/{item_id}/aliases"),
        ("POST", "/api/v1/items/{item_id}/aliases"),
    ):
        assert key not in runtime_deprecated, key
        assert not runtime_ops[key].get("deprecated"), key


def test_runtime_scope_metadata_matches_contract_for_mounted_operations(
    aggregate_ops: dict, runtime_ops: dict
) -> None:
    checked = 0
    for key, runtime in runtime_ops.items():
        operation = aggregate_ops.get(key)
        if operation is None:
            continue
        scopes = runtime.get("x-required-scopes")
        if scopes:
            assert operation.get("x-required-scopes") == scopes, key
            checked += 1
    assert checked == 1268, "all scoped runtime ops must publish x-required-scopes matching the contract"


def test_runtime_allowlist_metadata_matches_contract_for_mounted_operations(
    aggregate_ops: dict, runtime_ops: dict
) -> None:
    for key, runtime in runtime_ops.items():
        operation = aggregate_ops.get(key)
        if operation is None:
            continue
        assert operation.get("x-allowlist") == runtime.get("x-allowlist"), key
    assert runtime_ops[("GET", "/api/v1/mcp")].get("x-allowlist") == "api-key"
    assert runtime_ops[("POST", "/api/v1/auth/login")].get("x-allowlist") == "public"


def test_commitment_create_omits_previously_ignored_fields(aggregate_ops: dict) -> None:
    operation = aggregate_ops[("POST", "/api/v1/inventory/commitments")]
    payload = json.dumps(operation.get("requestBody") or {})
    assert '"expires_at"' not in payload and '"source_ref"' not in payload


def test_balance_reads_expose_base_uom_and_value_currency(aggregate_ops: dict) -> None:
    balance_item = aggregate_ops[("GET", "/api/v1/inventory/balances")]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["properties"]["items"]["items"]["properties"]
    assert {"base_uom_id", "value_currency"} <= set(balance_item)
    availability = aggregate_ops[("GET", "/api/v1/inventory/availability")]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["properties"]
    assert {"base_uom_id", "value_currency"} <= set(availability)


def test_balance_commitment_and_count_lists_publish_paging_parameters(aggregate_ops: dict) -> None:
    for path in (
        "/api/v1/inventory/balances",
        "/api/v1/inventory/balances/by-bin",
        "/api/v1/inventory/balances/by-lot",
        "/api/v1/inventory/in-transit",
        "/api/v1/inventory/commitments",
        "/api/v1/inventory-counts",
    ):
        names = {parameter.get("name") for parameter in aggregate_ops[("GET", path)].get("parameters", [])}
        assert {"limit", "cursor"} <= names, (path, names)


def test_reporting_catalogue_response_exposes_export_slug(aggregate_ops: dict) -> None:
    operation = aggregate_ops[("GET", "/api/v1/reports")]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    entry = schema["properties"]["items"]["items"]["properties"]
    assert "slug" in entry, "ReportCatalogueEntry must let clients join catalogue rows to export paths"


def test_mcp_gateway_is_declared_with_api_key_allowlist_and_no_runtime_only_ops(
    aggregate_ops: dict, runtime_ops: dict
) -> None:
    """The API-key-only MCP gateway is in the contract; runtime/contract path sets now agree."""
    for key in (("GET", "/api/v1/mcp"), ("POST", "/api/v1/mcp")):
        operation = aggregate_ops[key]
        assert operation.get("x-implemented") is True
        assert operation.get("x-allowlist") == "api-key"
        assert not operation.get("x-required-scopes")
        assert operation.get("security") == runtime_ops[key].get("security")
    runtime_only = sorted(set(runtime_ops) - set(aggregate_ops))
    assert runtime_only == [], f"runtime operations absent from contract: {runtime_only}"


def test_balance_reads_belong_to_inventory_balances_contract(aggregate_ops: dict) -> None:
    for path in BALANCE_READ_PATHS:
        operation = aggregate_ops[("GET", path)]
        assert operation["x-feature-set"] == "FS-04"
        assert operation["x-contract"] == ["inventory.balances"]
        assert operation.get("x-implemented") is True
    # The ledger builder still owns its own FS-04 surface; the balances builder must not overwrite it.
    for path in ("/api/v1/inventory/commitments", "/api/v1/inventory-transactions"):
        assert aggregate_ops[("GET", path)]["x-contract"] == ["inventory.ledger"]


@pytest.mark.parametrize("slug", ["item_master", "reporting", "inventory_balances"])
def test_contract_builders_are_current(slug: str) -> None:
    script = ROOT / "app" / "contracts" / slug / "build_from_app.py"
    result = subprocess.run(
        [sys.executable, str(script), "--check"], cwd=ROOT, capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stdout + result.stderr


R12_NEW_ITEM_MASTER_GETS = (
    "/api/v1/items/{item_id}/barcodes/{barcode_id}",
    "/api/v1/items/{item_id}/kit-members/{member_id}",
    "/api/v1/items/{item_id}/locations/{location_id}",
    "/api/v1/uom-types/{uom_type_id}",
    "/api/v1/uoms/{uom_id}",
)
R12_EXISTING_VERSIONED_GETS = (
    "/api/v1/admin/currencies/{code}",
    "/api/v1/admin/custom-fields/{field_def_id}",
    "/api/v1/price-rules/{price_rule_id}",
)
R12_NESTED_KIT_MEMBERS = "/api/v1/items/{item_id}/kit-members"


def _resolve_schema(document: dict, schema: dict) -> dict:
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 12:
        name = str(schema["$ref"]).split("/")[-1]
        schema = document["components"]["schemas"][name]
        seen += 1
    return schema


def _success_schema(document: dict, operation: dict) -> dict:
    response = operation.get("responses", {}).get("200") or {}
    schema = response["content"]["application/json"]["schema"]
    return _resolve_schema(document, schema)


def _nullable_property_branch(prop: dict) -> dict:
    """Return the single non-null ``anyOf``/``oneOf`` branch of a nullable property schema."""
    for key in ("anyOf", "oneOf"):
        branches = prop.get(key) or []
        non_null = [branch for branch in branches if not (branch.get("type") == "null")]
        if len(non_null) == 1 and len(non_null) != len(branches):
            return non_null[0]
    return prop


def test_r12_implement_now_versioned_gets_are_declared_in_contract_and_runtime(
    aggregate: dict, aggregate_ops: dict, runtime_ops: dict
) -> None:
    runtime = json.loads(RUNTIME.read_text(encoding="utf-8"))
    for path in R12_NEW_ITEM_MASTER_GETS:
        for key in (("GET", path),):
            assert key in runtime_ops and key in aggregate_ops, key
            assert runtime_ops[key].get("x-required-scopes") == ["items.read"], key
            assert aggregate_ops[key].get("x-required-scopes") == ["items.read"], key
    for path in R12_EXISTING_VERSIONED_GETS:
        key = ("GET", path)
        assert key in runtime_ops and key in aggregate_ops, key
    for path in (*R12_NEW_ITEM_MASTER_GETS, *R12_EXISTING_VERSIONED_GETS):
        for document, operations in ((runtime, runtime_ops), (aggregate, aggregate_ops)):
            schema = _success_schema(document, operations[("GET", path)])
            version = schema.get("properties", {}).get("version")
            assert isinstance(version, dict), (path, version)
            assert version.get("type") == "integer" or any(
                branch.get("type") == "integer" for branch in version.get("anyOf") or []
            ), (path, version)
    # Price-rule keeps its nested price_rule.version in addition to the new top-level version.
    price_rule_schema = _success_schema(aggregate, aggregate_ops[("GET", "/api/v1/price-rules/{price_rule_id}")])
    price_rule_prop = _nullable_property_branch(price_rule_schema["properties"]["price_rule"])
    assert "version" in price_rule_prop["properties"]
    # KitMembersOut (list/multi-member envelope) must NOT gain a top-level version.
    kit_list_schema = _success_schema(aggregate, aggregate_ops[("GET", R12_NESTED_KIT_MEMBERS)])
    assert "version" not in kit_list_schema.get("properties", {})
