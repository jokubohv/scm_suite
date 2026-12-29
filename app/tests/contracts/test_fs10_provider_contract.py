"""FS-10 `replenishment.planning@1.0.0` provider contract (implementation-backed builder artefacts)."""

from __future__ import annotations

import json
from pathlib import Path

from app.api.routers.replenishment import ROUTE_SCOPES, router
from app.contracts.replenishment import CONTRACT_VERSION, ReplenishmentPort, schemas

CONTRACT_DIR = Path(__file__).resolve().parents[2] / "contracts" / "replenishment"
KNOWN_SCOPES = {
    "replenishment.read", "replenishment.write", "replenishment.run",
    "replenishment.approve", "replenishment.convert", "replenishment.admin",
}
#: The 7 canonical FS-10 PATCH/DELETE operations (plus their 7 ``{id}`` aliases) enforce
#: Idempotency-Key via the durable IdempotencyStore. The contract copies the runtime declaration
#: verbatim, so these 14 operations must be required in both fragment and runtime OpenAPI.
IDEMPOTENT_FS10_WRITES = {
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


def _fragment() -> dict:
    return json.loads((CONTRACT_DIR / "openapi.fragment.json").read_text(encoding="utf-8"))


def test_contract_version() -> None:
    assert CONTRACT_VERSION == "1.0.0"


def test_fragment_is_implementation_backed() -> None:
    fragment = _fragment()
    assert fragment["paths"]
    seen: set[str] = set()
    for path, operations in fragment["paths"].items():
        assert path.startswith("/api/v1/")
        for method, operation in operations.items():
            key = (method.upper(), path)
            assert key in ROUTE_SCOPES, f"{key} missing declared scope"
            assert operation["x-implemented"] is True
            assert operation["x-skeleton"] is False
            assert operation["x-feature-set"] == "FS-10"
            assert operation["x-contract"] == ["replenishment.planning"]
            assert operation["x-required-scopes"] == [ROUTE_SCOPES[key]]
            assert operation["operationId"] not in seen
            seen.add(operation["operationId"])
            if method in {"post", "patch", "put", "delete"}:
                names = {parameter["name"] for parameter in operation.get("parameters", [])}
                assert "Idempotency-Key" in names, f"{method.upper()} {path} must declare Idempotency-Key"
                header = next(
                    parameter
                    for parameter in operation.get("parameters", [])
                    if parameter.get("name") == "Idempotency-Key"
                )
                assert header.get("required") is True, f"{method.upper()} {path} must require Idempotency-Key"


def test_idempotent_fs10_patch_delete_operations_are_required_in_runtime() -> None:
    """Regression pin: all 14 FS-10 PATCH/DELETE spellings require Idempotency-Key at runtime."""
    runtime = json.loads(
        (Path(__file__).resolve().parents[3] / "deployment" / "runtime.openapi.json").read_text(encoding="utf-8")
    )
    required_ops: set[tuple[str, str]] = set()
    for path, operations in runtime["paths"].items():
        for method, operation in operations.items():
            if method not in {"post", "put", "patch", "delete"}:
                continue
            headers = [
                parameter
                for parameter in operation.get("parameters", [])
                if parameter.get("in") == "header" and parameter.get("name") == "Idempotency-Key"
            ]
            if headers and headers[0].get("required"):
                required_ops.add((method.upper(), path))
    assert IDEMPOTENT_FS10_WRITES <= required_ops, sorted(IDEMPOTENT_FS10_WRITES - required_ops)

    fragment = _fragment()
    fs10_writes = [
        operation
        for operations in fragment["paths"].values()
        for method, operation in operations.items()
        if method in {"post", "put", "patch", "delete"}
    ]
    assert len(fs10_writes) == 63
    for operation in fs10_writes:
        headers = [
            parameter
            for parameter in operation.get("parameters", [])
            if parameter.get("in") == "header" and parameter.get("name") == "Idempotency-Key"
        ]
        assert len(headers) == 1 and headers[0].get("required") is True


def test_id_aliases_inherit_required_idempotency_signature() -> None:
    """The auto-registered ``{id}`` aliases keep the canonical handler signature and 204/200 status."""
    import inspect
    from typing import Any

    routes: dict[tuple[str, str], Any] = {}
    for route in router.routes:
        path = getattr(route, "path", "")
        for method in getattr(route, "methods", set()) or set():
            routes[(method, path)] = route
    pairs = (
        (("PATCH", "/api/v1/planning-rules/{rule_id}"), ("PATCH", "/api/v1/planning-rules/{id}")),
        (("PATCH", "/api/v1/time-fences/{fence_id}"), ("PATCH", "/api/v1/time-fences/{id}")),
        (("DELETE", "/api/v1/time-fences/{fence_id}"), ("DELETE", "/api/v1/time-fences/{id}")),
        (("PATCH", "/api/v1/demand-plans/{plan_id}"), ("PATCH", "/api/v1/demand-plans/{id}")),
        (
            ("PATCH", "/api/v1/demand-plans/{plan_id}/lines/{line_id}"),
            ("PATCH", "/api/v1/demand-plans/{id}/lines/{line_id}"),
        ),
        (("PATCH", "/api/v1/drp/networks/{network_id}"), ("PATCH", "/api/v1/drp/networks/{id}")),
        (
            ("PATCH", "/api/v1/allocation-strategies/{strategy_id}"),
            ("PATCH", "/api/v1/allocation-strategies/{id}"),
        ),
    )
    for canonical_key, alias_key in pairs:
        canonical = routes[canonical_key]
        alias = routes[alias_key]
        assert (alias.status_code or 200) == (canonical.status_code or 200), alias_key
        assert alias.response_model == canonical.response_model, alias_key
        assert "idempotency_key" in inspect.signature(alias.endpoint).parameters, alias_key
        assert [field.alias for field in alias.dependant.header_params].count("Idempotency-Key") == 1, alias_key
        assert [field.alias for field in canonical.dependant.header_params].count("Idempotency-Key") == 1


def test_router_operations_all_declared() -> None:
    fragment = _fragment()
    declared = {(method.upper(), path) for path, item in fragment["paths"].items() for method in item}
    for route in router.routes:
        path = getattr(route, "path", "")
        for method in getattr(route, "methods", set()):
            if path.startswith("/api/v1/"):
                assert (method, path) in ROUTE_SCOPES
                assert (method, path) in declared


def test_scopes_are_catalogued() -> None:
    assert set(ROUTE_SCOPES.values()) <= KNOWN_SCOPES


def test_event_payload_schemas_exist() -> None:
    contract = json.loads((CONTRACT_DIR / "contract.json").read_text(encoding="utf-8"))
    events = contract["contracts"][0]["events"]
    event_names = {event["event"] for event in events}
    assert event_names <= set(schemas.EVENT_MODELS)
    assert len(schemas.EVENT_MODELS) == 15
    for event in events:
        schema = schemas.event_payload_schema(event["event"])
        assert "properties" in schema
        on_disk = json.loads((CONTRACT_DIR / "events" / f"{event['event']}.schema.json").read_text(encoding="utf-8"))
        assert on_disk == schema


def test_port_surface_is_importable_without_db() -> None:
    methods = {
        "planning_preferences", "atp_query", "atp_projection", "list_supply_plans",
        "list_demand_plans", "supply_plan", "supply_plan_lines", "suggestions",
        "action_messages", "order_items", "workbench", "signals",
    }
    assert methods <= set(dir(ReplenishmentPort))
