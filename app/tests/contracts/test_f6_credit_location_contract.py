"""F6 additive contract checks: vendor-credit line ``location_id`` in fragment, aggregate and runtime."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
FRAGMENT = ROOT / "app/contracts/procurement/openapi.fragment.json"
AGGREGATE = ROOT / "contracts/openapi/openapi.json"
RUNTIME = ROOT / "deployment/runtime.openapi.json"


def _json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve(document: dict[str, Any]) -> dict[str, Any]:
    """Inline ``$ref`` component schemas for simple property assertions."""
    components = document.get("components", {}).get("schemas", {})

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                return walk(components[ref.rsplit("/", 1)[-1]])
            return {key: walk(child) for key, child in value.items()}
        if isinstance(value, list):
            return [walk(child) for child in value]
        return value

    return walk(document)


def _location_id_schema(schema: dict[str, Any]) -> dict[str, Any]:
    prop = schema["properties"]["location_id"]
    if "anyOf" in prop:
        assert {"type": "string", "format": "uuid"} in prop["anyOf"], prop
        assert {"type": "null"} in prop["anyOf"], prop
    else:
        assert prop["type"] == "string" and prop["format"] == "uuid", prop
    return prop


def _line_items(schema: dict[str, Any]) -> dict[str, Any]:
    lines = schema["properties"]["lines"]
    items = next(item for item in lines["anyOf"] if item.get("type") == "array")["items"]
    return items


def test_fragment_create_input_and_output_expose_credit_line_location() -> None:
    fragment = _json(FRAGMENT)
    create = fragment["paths"]["/api/v1/vendor-credits"]["post"]
    request_schema = create["requestBody"]["content"]["application/json"]["schema"]
    line_create = _line_items(request_schema)
    assert line_create["title"] == "VendorCreditLineCreate"
    _location_id_schema(line_create)
    assert "location_id" not in set(line_create.get("required", []))
    assert line_create.get("additionalProperties") is True

    response_schema = create["responses"]["201"]["content"]["application/json"]["schema"]
    line_out = _line_items(response_schema)
    assert line_out["title"] == "VendorCreditLineOut"
    _location_id_schema(line_out)
    assert "lines" not in set(response_schema.get("required", []))

    detail = fragment["paths"]["/api/v1/vendor-credits/{credit_id}"]["get"]
    detail_schema = detail["responses"]["200"]["content"]["application/json"]["schema"]
    assert _line_items(detail_schema)["title"] == "VendorCreditLineOut"
    _location_id_schema(_line_items(detail_schema))


def test_aggregate_and_runtime_expose_credit_line_location() -> None:
    aggregate = _json(AGGREGATE)
    create = aggregate["paths"]["/api/v1/vendor-credits"]["post"]
    req = create["requestBody"]["content"]["application/json"]["schema"]
    assert _line_items(req)["title"] == "VendorCreditLineCreate"
    _location_id_schema(_line_items(req))
    resp = create["responses"]["201"]["content"]["application/json"]["schema"]
    assert _line_items(resp)["title"] == "VendorCreditLineOut"
    _location_id_schema(_line_items(resp))

    runtime = _resolve(_json(RUNTIME))
    components = runtime["components"]["schemas"]
    create_schema = components["VendorCreditLineCreate"]
    out_schema = components["VendorCreditLineOut"]
    _location_id_schema(create_schema)
    _location_id_schema(out_schema)
    assert "location_id" not in set(create_schema.get("required", []))
    assert create_schema.get("additionalProperties") is True
    runtime_create = runtime["paths"]["/api/v1/vendor-credits"]["post"]
    created = runtime_create["responses"]["201"]["content"]["application/json"]["schema"]
    assert "location_id" in _line_items(created)["properties"]
    runtime_get = runtime["paths"]["/api/v1/vendor-credits/{credit_id}"]["get"]
    fetched = runtime_get["responses"]["200"]["content"]["application/json"]["schema"]
    assert "location_id" in _line_items(fetched)["properties"]
