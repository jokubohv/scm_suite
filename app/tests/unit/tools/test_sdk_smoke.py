"""Unit tests for tools/sdk_smoke.py (offline generated-SDK smoke, no database/network)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
MODULE_PATH = ROOT / "tools" / "sdk_smoke.py"
TOOL = ROOT / "tools" / "sdk_smoke.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sdk_smoke_under_test", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sdk = _load_tool()


def _specs() -> tuple[dict, dict]:
    contract = json.loads((ROOT / "contracts" / "openapi" / "openapi.json").read_text(encoding="utf-8"))
    runtime = json.loads((ROOT / "deployment" / "runtime.openapi.json").read_text(encoding="utf-8"))
    return contract, runtime


def test_validate_document_accepts_committed_specs_and_they_match() -> None:
    contract, runtime = _specs()
    for spec, label in ((contract, "contract"), (runtime, "runtime")):
        result = sdk.validate_document(spec, label)
        assert result["problems"] == [], (label, result["problems"][:10])
        assert result["operations"] == result["operation_ids"]
    parity = sdk.parity_report(contract, runtime)
    assert parity["ok"] is True
    assert parity["contract_operations"] == parity["runtime_operations"]
    assert parity["contract_only"] == []
    assert parity["runtime_only"] == []
    assert parity["contract_skeletons"] == []


def test_validate_document_detects_skeleton_and_unresolved_ref() -> None:
    _, runtime = _specs()
    broken = json.loads(json.dumps(runtime))
    operation = broken["paths"]["/api/v1/inventory/balances"]["get"]
    operation["x-skeleton"] = True
    operation["responses"]["200"]["content"]["application/json"]["schema"] = {
        "$ref": "#/components/schemas/NoSuchSchema"
    }
    problems = sdk.validate_document(broken, "broken")["problems"]
    assert any("x-skeleton" in problem for problem in problems)
    assert any("unresolved schema ref" in problem for problem in problems)


def test_parity_report_detects_contract_only_operation() -> None:
    contract, runtime = _specs()
    contract = json.loads(json.dumps(contract))
    contract["paths"]["/api/v1/fake-contract-only"] = {
        "get": {"operationId": "fake", "responses": {"200": {"description": "ok"}}}
    }
    parity = sdk.parity_report(contract, runtime)
    assert parity["ok"] is False
    assert parity["contract_only"] == ["GET /api/v1/fake-contract-only"]


def test_sdk_smoke_cli_validates_and_generates_python_subset(tmp_path: Path) -> None:
    out = tmp_path / "sdk"
    result = subprocess.run(
        [sys.executable, str(TOOL), "--skip-ts", "--out-dir", str(out), "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["network_used"] is False
    assert report["parity"]["ok"] is True
    assert report["parity"]["contract_skeletons"] == []
    assert report["validation"]["contract"]["problems"] == []
    assert report["validation"]["runtime"]["problems"] == []
    assert report["typescript"]["status"] == "skipped_by_flag"
    python = report["python_models"]
    assert python["status"] == "pass"
    assert python["mypy_positive"]["returncode"] == 0
    assert python["mypy_negative"]["returncode"] != 0, "negative consumer must fail mypy"
    assert python["required_keys"]["ok"] is True
    assert {"BalancePage", "StockLedgerPage", "Problem", "TenantCreateIn"} <= set(python["models"])
    assert (out / "report.json").exists()
    assert (out / "python_models.py").exists()
    assert (out / "python_client.py").exists()
    assert (out / "python_consumer.py").exists()


@pytest.mark.skipif(
    not sdk._ts_binaries()["available"],
    reason="vendored openapi-typescript/tsc or node is unavailable",
)
def test_sdk_smoke_typescript_generation_and_typecheck(tmp_path: Path) -> None:
    out = tmp_path / "ts"
    result = subprocess.run(
        [sys.executable, str(TOOL), "--out-dir", str(out), "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    ts = report["typescript"]["runtime"]
    assert ts["status"] == "pass", ts
    assert ts["generation"]["returncode"] == 0
    assert ts["generation"]["bytes"] > 0
    assert ts["generation"]["sha256"]
    assert ts["typecheck"]["positive"]["returncode"] == 0, ts["typecheck"]["positive"]["output"]
    assert ts["typecheck"]["negative"]["returncode"] != 0, "negative consumer must fail tsc"
    assert ts["generation"]["dts_removed_after_typecheck"] is True
    assert not (out / "runtime.d.ts").exists()
    assert (out / "runtime.consumer.ts").exists()
    assert (out / "runtime.negative.ts").exists()
