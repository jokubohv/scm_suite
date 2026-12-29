"""No-DB unit tests for the P4-3b provenance CI wiring (``.github/workflows``).

Verifies offline that:

* every workflow YAML is valid and keeps the existing job conventions;
* ``ci.yml`` has a dedicated ``provenance-gates`` job (Postgres service, fresh migration) with
  explicit steps for ``tools/provenance_backfill.py`` (dry-run only), ``tools/provenance_checks.py``
  and the offline ``tools/sdk_smoke.py``;
* ``deploy-vps.yml``'s ``verify`` job runs the same three provenance/SDK steps on the fresh
  migrated database before the test suite;
* every ``python tools/*.py`` referenced by any workflow exists in the repo, the referenced CLIs are
  runnable offline (``--help`` / ``provenance_checks.py --list --json``), and no new step performs a
  network fetch, an ``--apply`` repair, or requires the unavailable vendored TS generator.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
CI = WORKFLOWS_DIR / "ci.yml"
DEPLOY = WORKFLOWS_DIR / "deploy-vps.yml"
PROVENANCE_CHECKS = ROOT / "tools" / "provenance_checks.py"
PROVENANCE_BACKFILL = ROOT / "tools" / "provenance_backfill.py"
SDK_SMOKE = ROOT / "tools" / "sdk_smoke.py"

_NETWORK_COMMAND = re.compile(
    r"(?:^|[;&|]\s*|\s)(?:curl|wget|npm\s+(?:install|ci)|pnpm\s+install|yarn\s+install|"
    r"pip\s+install|apt-get|apt\s+install|docker\s+pull|git\s+clone)\b",
    re.IGNORECASE,
)


def _load_workflow(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{path.name} is not a YAML mapping"
    assert "jobs" in document and isinstance(document["jobs"], dict), path.name
    return document


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps")
    assert isinstance(steps, list) and steps, "job has no steps"
    return [step for step in steps if isinstance(step, dict)]


def _run(step: dict[str, Any]) -> str:
    return str(step.get("run") or "")


def _iter_steps(workflow: dict[str, Any]) -> list[tuple[str, dict[str, Any], int, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any], int, dict[str, Any]]] = []
    for job_name, job in workflow["jobs"].items():
        assert isinstance(job, dict), job_name
        for index, step in enumerate(_steps(job)):
            out.append((str(job_name), job, index, step))
    return out


def _job_step_index(job: dict[str, Any], needle: str) -> int:
    for index, step in enumerate(_steps(job)):
        if needle in _run(step):
            return index
    raise AssertionError(f"job has no step containing {needle!r}")


# --------------------------------------------------------------------------- workflow validity
@pytest.mark.parametrize("path", sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(WORKFLOWS_DIR.glob("*.yaml")))
def test_every_workflow_is_valid_yaml_with_jobs_and_runnable_steps(path: Path) -> None:
    document = _load_workflow(path)
    for job_name, job in document["jobs"].items():
        assert isinstance(job, dict), (path.name, job_name)
        assert job.get("runs-on"), (path.name, job_name)
        for step in _steps(job):
            assert "uses" in step or "run" in step, (path.name, job_name, step)
    # YAML 1.1 parses the ``on:`` key as boolean True; the raw file still declares triggers.
    assert re.search(r"^on:\s*$", path.read_text(encoding="utf-8"), re.MULTILINE), path.name


def test_existing_ci_jobs_and_conventions_are_preserved() -> None:
    ci = _load_workflow(CI)
    assert {"plan-gates", "provenance-gates", "test"} <= set(ci["jobs"])
    plan = ci["jobs"]["plan-gates"]
    assert any("feature_sets.py validate" in _run(step) for step in _steps(plan))
    test_job = ci["jobs"]["test"]
    test_steps = _steps(test_job)
    assert any("ruff check app" in _run(step) for step in test_steps)
    assert any("mypy app" in _run(step) for step in test_steps)
    assert any("alembic upgrade head" in _run(step) for step in test_steps)
    assert any("pytest -q" in _run(step) for step in test_steps)
    assert "postgres" in test_job.get("services", {})
    assert "redis" in test_job.get("services", {})
    assert {"plan-gates", "test"} <= set(_load_workflow(CI)["jobs"])
    deploy = _load_workflow(DEPLOY)
    assert "verify" in deploy["jobs"]
    assert {"build-push", "deploy"} <= set(deploy["jobs"])


# --------------------------------------------------------------------------- CI provenance wiring
def test_ci_has_dedicated_provenance_gates_job_with_fresh_postgres_and_offline_steps() -> None:
    ci = _load_workflow(CI)
    job = ci["jobs"]["provenance-gates"]
    assert job["runs-on"] == "ubuntu-latest"
    postgres = job["services"]["postgres"]
    assert postgres["image"].startswith("postgres:16")
    assert postgres["env"]["POSTGRES_DB"] == "inventory"
    env = job["env"]
    assert env["DATABASE_URL"].startswith("postgresql+asyncpg://inventory:inventory@localhost:5432/")
    assert env["TEST_DATABASE_URL"].startswith("postgresql+asyncpg://inventory:inventory@localhost:5432/")
    steps = _steps(job)
    runs = [_run(step) for step in steps]
    assert any('python -m pip install -e ".[dev]"' in run for run in runs)
    assert any("python -m alembic upgrade head" in run for run in runs)
    migrate = _job_step_index(job, "alembic upgrade head")
    install = _job_step_index(job, 'pip install -e ".[dev]"')

    backfill_index = _job_step_index(job, "tools/provenance_backfill.py")
    checks_index = _job_step_index(job, "tools/provenance_checks.py")
    sdk_index = _job_step_index(job, "tools/sdk_smoke.py")
    assert install < backfill_index and install < checks_index and install < sdk_index
    assert migrate < backfill_index and migrate < checks_index
    assert backfill_index < checks_index  # dry-run first, then the gate on the same fresh DB

    # Backfill step: explicit read-only default (no --apply), JSON evidence under RUNNER_TEMP.
    backfill_run = _run(steps[backfill_index])
    assert "--apply" not in backfill_run
    assert '--dsn "$DATABASE_URL"' in backfill_run
    assert "--json" in backfill_run and "--label ci-fresh" in backfill_run
    assert "--output \"$RUNNER_TEMP/provenance-backfill.json\"" in backfill_run
    assert "|" not in backfill_run  # no pipe masking the tool exit code

    # Gate step: default cutover, JSON evidence under RUNNER_TEMP, no override/apply.
    checks_run = _run(steps[checks_index])
    assert "--dsn \"$DATABASE_URL\"" in checks_run
    assert "--json" in checks_run and "--label ci-fresh" in checks_run
    assert "--output \"$RUNNER_TEMP/provenance-gates.json\"" in checks_run
    assert "--legacy-before" not in checks_run  # default 2026-12-27 cutover
    assert "--apply" not in checks_run

    # SDK smoke step: offline, no vendored-TS requirement, evidence under RUNNER_TEMP.
    sdk_run = _run(steps[sdk_index])
    assert "--out-dir \"$RUNNER_TEMP/sdk-smoke\"" in sdk_run
    assert "--require-ts" not in sdk_run
    assert "--ts-specs both" not in sdk_run  # runtime spec only; fast/offline
    for run in (backfill_run, checks_run, sdk_run):
        assert not _NETWORK_COMMAND.search(run), run


def test_deploy_verify_job_runs_provenance_and_sdk_steps_before_tests() -> None:
    deploy = _load_workflow(DEPLOY)
    job = deploy["jobs"]["verify"]
    assert "postgres" in job.get("services", {})
    steps = _steps(job)
    runs = [_run(step) for step in steps]
    assert any("alembic upgrade head" in run for run in runs)
    assert any("pytest -q" in run for run in runs)
    migrate = _job_step_index(job, "alembic upgrade head")
    backfill_index = _job_step_index(job, "tools/provenance_backfill.py")
    checks_index = _job_step_index(job, "tools/provenance_checks.py")
    sdk_index = _job_step_index(job, "tools/sdk_smoke.py")
    tests_index = _job_step_index(job, "pytest -q")
    assert migrate < backfill_index < tests_index
    assert migrate < checks_index < tests_index
    assert migrate < sdk_index < tests_index
    backfill_run = _run(steps[backfill_index])
    checks_run = _run(steps[checks_index])
    sdk_run = _run(steps[sdk_index])
    assert "--apply" not in backfill_run
    assert '--dsn "$DATABASE_URL"' in backfill_run
    assert "--label release-verify" in backfill_run
    assert '--dsn "$DATABASE_URL"' in checks_run
    assert "--label release-verify" in checks_run
    assert "--legacy-before" not in checks_run
    assert "--require-ts" not in sdk_run
    assert '--out-dir "$RUNNER_TEMP/sdk-smoke"' in sdk_run
    for run in (backfill_run, checks_run, sdk_run):
        assert not _NETWORK_COMMAND.search(run), run


def test_all_workflow_referenced_tools_exist_and_no_workflow_applies_backfill() -> None:
    pattern = re.compile(r"\bpython3?\s+(?:-m\s+)?(tools/[A-Za-z0-9_.-]+\.py)")
    referenced: set[str] = set()
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        workflow = _load_workflow(path)
        for job_name, job in workflow["jobs"].items():
            for step in _steps(job):
                run = _run(step)
                for match in pattern.findall(run):
                    referenced.add(match)
                    assert (ROOT / match).is_file(), f"{path.name}:{job_name} references missing {match}"
                if "tools/provenance_backfill.py" in run:
                    assert "--apply" not in run, f"{path.name}:{job_name} must not auto-apply provenance repair"
    assert {"tools/provenance_checks.py", "tools/provenance_backfill.py", "tools/sdk_smoke.py"} <= referenced


# --------------------------------------------------------------------------- offline runnable checks
def test_referenced_tools_are_runnable_offline() -> None:
    for tool in (PROVENANCE_CHECKS, PROVENANCE_BACKFILL, SDK_SMOKE):
        assert tool.is_file()
        result = subprocess.run(
            [sys.executable, str(tool), "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, (tool.name, result.stdout, result.stderr)
        assert "usage:" in result.stdout.lower()


def test_provenance_gate_cli_is_unchanged_and_lists_expected_checks() -> None:
    result = subprocess.run(
        [sys.executable, str(PROVENANCE_CHECKS), "--list", "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    checks = json.loads(result.stdout)
    ids = [row["id"] for row in checks]
    assert ids == [f"P-0{i}" for i in range(8)] + ["R-01", "R-02", "R-03"]
    assert {row["id"]: row["kind"] for row in checks} == {
        **{f"P-0{i}": "gate" for i in range(8)},
        "R-01": "report-only",
        "R-02": "report-only",
        "R-03": "report-only",
    }
    assert all(row["rule"] and row["authority"] for row in checks)


def test_sdk_smoke_is_offline_and_does_not_require_vendored_ts_for_ci() -> None:
    # The workflow intentionally omits --require-ts: web/node_modules is untracked in git, so CI
    # reports TypeScript as skipped_unavailable and still passes validation + Python subset offline.
    source = SDK_SMOKE.read_text(encoding="utf-8")
    assert "network_used" in source
    assert "skipped_unavailable" in source
    for path in (CI, DEPLOY):
        assert "--require-ts" not in path.read_text(encoding="utf-8")
