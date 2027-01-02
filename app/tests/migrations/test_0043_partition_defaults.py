"""Tests for migration 0043 — Phase 4 P4-4a: DEFAULT partitions + maintenance for all 6 parents.

Covers:
* static chain/manifest/model registration, migration constants, CLI coverage of all 6 parents;
* fresh head 0043: existing partitions preserved (92 minimum partitions, 6 DEFAULTs, 4 maintenance
  functions), job seeds, out-of-window inserts into ``platform.audit_event`` /
  ``platform.outbox_event`` / ``replenishment.demand_history`` landing in DEFAULT (accepted, not
  hard-failing), C-16 still flagging DEFAULT rows, maintenance moving rows into new month partitions
  and C-16/oracle passing on clean and contiguous extended months;
* worker CLI execution of ``ledger.partition.maintenance``, ``platform.partition.maintenance`` and
  ``replenishment.partition.maintenance`` moving DEFAULT rows and creating month partitions;
* dirty ``0042 -> head`` preserving existing rows, downgrade preflight refusing before any DDL when
  the new DEFAULT partitions hold rows, and downgrade/re-upgrade round-trip preserving maintained
  month partitions and data.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    run_alembic,
    seed_core,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0043_partition_defaults.py"
HEAD_REVISION = "0043_partition_defaults"
FINAL_HEAD = "0051_receiving_requirements"
PRIOR_REVISION = "0042_source_document_registry"
ORACLE_SNAPSHOT = REPO_ROOT / "inventory-data-model" / "phase2" / "expected-head-catalog.json"
PHASE3_CHECKS = REPO_ROOT / "tools" / "phase3_checks.py"
PHASE2_ORACLE = REPO_ROOT / "tools" / "phase2_oracle.py"
INVENTORY_BASELINE = REPO_ROOT / "tools" / "inventory_baseline.py"
ENSURE_PARTITIONS = REPO_ROOT / "tools" / "ensure_partitions.py"

PARENTS = (
    "costing.cost_ledger_entry",
    "costing.cost_layer_consumption",
    "traceability.serial_number_history",
    "platform.audit_event",
    "platform.outbox_event",
    "replenishment.demand_history",
)
DEFAULT_NAMES = {
    "costing.cost_ledger_entry": "cost_ledger_entry_default",
    "costing.cost_layer_consumption": "cost_layer_consumption_default",
    "traceability.serial_number_history": "serial_number_history_default",
    "platform.audit_event": "audit_event_default",
    "platform.outbox_event": "outbox_event_default",
    "replenishment.demand_history": "demand_history_default",
}
DEFAULT_FQNS = {
    parent: f"{parent.split('.', 1)[0]}.{name}" for parent, name in DEFAULT_NAMES.items()
}
NEW_DEFAULT_PARENTS = ("platform.audit_event", "platform.outbox_event", "replenishment.demand_history")
NEW_JOB_SEEDS = {
    "platform.partition.maintenance": ("0 5 1 * *", "platform.partition.maintenance"),
    "replenishment.partition.maintenance": ("0 6 1 * *", "replenishment.partition.maintenance"),
}
ALL_JOB_SEEDS = {
    "ledger.partition.maintenance": ("0 3 1 * *", "inventory_ledger.partition.maintenance"),
    "procurement.partition.maintenance": ("0 4 1 * *", "procurement.partition.maintenance"),
    **NEW_JOB_SEEDS,
}


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0043_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _month_from_name(name: str) -> tuple[int, int]:
    return (int(name[-6:-2]), int(name[-2:]))


def _month_start(ym: tuple[int, int]) -> date:
    return date(ym[0], ym[1], 1)


def _run_c16(dsn: str) -> tuple[int, dict[str, Any], dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, str(PHASE3_CHECKS), "--dsn", dsn, "--checks", "C-16", "--json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    report = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
    result = next((item for item in report.get("checks", []) if item.get("id") == "C-16"), {})
    components = {component["name"]: component for component in result.get("components", [])}
    return proc.returncode, result, components


def _run_oracle_check(dsn: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PHASE2_ORACLE), "--dsn", dsn, "--check", str(ORACLE_SNAPSHOT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )


def _run_baseline_strict(dsn: str, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(INVENTORY_BASELINE),
            "--dsn",
            dsn,
            "--output",
            str(output),
            "--no-row-counts",
            "--strict",
            "--quiet",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=240,
    )


def _run_worker(url: str, job: str, payload: dict[str, Any], tenant: uuid.UUID = SYSTEM_TENANT_ID) -> dict[str, Any]:
    env = dict(os.environ)
    env["ENV"] = "test"
    env["DATABASE_URL"] = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    env.pop("TEST_DB_PROFILE", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.worker",
            "--job",
            job,
            "--tenant",
            str(tenant),
            "--payload",
            json.dumps(payload),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, proc.stderr[-2000:] + proc.stdout[-2000:]
    return json.loads(proc.stdout)


async def _partition_rows(conn: Any) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """
        SELECT pn.nspname || '.' || p.relname AS parent, c.relname AS name,
               pg_get_expr(c.relpartbound, c.oid) AS bound
          FROM pg_inherits i
          JOIN pg_class c ON c.oid = i.inhrelid
          JOIN pg_class p ON p.oid = i.inhparent
          JOIN pg_namespace pn ON pn.oid = p.relnamespace
         WHERE pn.nspname || '.' || p.relname = ANY($1::text[])
         ORDER BY 1, 2
        """,
        list(PARENTS),
    )
    return [dict(row) for row in rows]


def _next_month_for_parent(rows: list[dict[str, Any]], parent: str) -> tuple[int, int]:
    months = [_month_from_name(row["name"]) for row in rows if row["parent"] == parent and row["bound"] != "DEFAULT"]
    return _next_month(*max(months))


def _minutes_of(rows: list[dict[str, Any]], parent: str) -> list[str]:
    return sorted(row["name"] for row in rows if row["parent"] == parent and row["bound"] != "DEFAULT")


async def _insert_audit(conn: Any, tenant: uuid.UUID, month: tuple[int, int]) -> uuid.UUID:
    row_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO platform.audit_event (id, tenant_id, event_id, actor_type, action, resource_type, occurred_at) "
        "VALUES ($1, $2, $3, 'SYSTEM', 'p4a.probe', 'p4a.probe', $4)",
        row_id,
        tenant,
        uuid.uuid4(),
        datetime(month[0], month[1], 1, tzinfo=UTC),
    )
    return row_id


async def _insert_outbox(conn: Any, tenant: uuid.UUID, month: tuple[int, int]) -> uuid.UUID:
    row_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO platform.outbox_event "
        "(id, tenant_id, event_id, aggregate_type, aggregate_id, aggregate_version, event_type, event_version, occurred_at) "
        "VALUES ($1, $2, $3, 'p4a.probe', $4, 1, 'p4a.probe', '1', $5)",
        row_id,
        tenant,
        uuid.uuid4(),
        uuid.uuid4(),
        datetime(month[0], month[1], 1, tzinfo=UTC),
    )
    return row_id


async def _insert_demand(conn: Any, tenant: uuid.UUID, ids: dict[str, uuid.UUID], month: tuple[int, int]) -> uuid.UUID:
    row_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO replenishment.demand_history "
        "(id, tenant_id, item_id, location_id, bucket_date, bucket_granularity, qty, source) "
        "VALUES ($1, $2, $3, $4, $5, 'DAY', 2, 'FORECAST')",
        row_id,
        tenant,
        ids["item_id"],
        ids["location_id"],
        _month_start(month),
    )
    return row_id


# --------------------------------------------------------------------------- static tests


def test_0043_is_registered_in_chain_and_manifested() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert len(result.revisions) == 51
    assert result.revisions[-10:] == [PRIOR_REVISION, HEAD_REVISION, "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", FINAL_HEAD]

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M27 | `{HEAD_REVISION}` |" in data_model


def test_0043_constants_defaults_functions_jobs_and_cli_coverage() -> None:
    migration = _load_migration()
    assert {parent for parent, _name in migration.DEFAULT_PARTITIONS} == {
        "platform.audit_event",
        "platform.outbox_event",
        "replenishment.demand_history",
    }
    assert {name for _parent, name in migration.DEFAULT_PARTITIONS} == {
        "platform.audit_event_default",
        "platform.outbox_event_default",
        "replenishment.demand_history_default",
    }
    assert "platform.ensure_month_partitions(date, date)" in migration.PLATFORM_FUNCTIONS
    assert (
        "platform._ensure_month_partition(text, text, text, date, date, text, text)" in migration.PLATFORM_FUNCTIONS
    )
    assert "replenishment.ensure_month_partitions(date, date)" in migration.REPLENISHMENT_FUNCTIONS
    assert {name: (cron, handler) for name, _queue, handler, cron, _timeout in migration.JOB_SEEDS} == NEW_JOB_SEEDS
    assert all(name not in {"ledger.partition.maintenance", "procurement.partition.maintenance"} for name in NEW_JOB_SEEDS)

    spec = importlib.util.spec_from_file_location("ensure_partitions_under_test_0043", ENSURE_PARTITIONS)
    assert spec is not None and spec.loader is not None
    tool = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = tool
    spec.loader.exec_module(tool)
    assert tool.PARENTS == {
        "costing": ("cost_ledger_entry", "cost_layer_consumption"),
        "traceability": ("serial_number_history",),
        "platform": ("audit_event", "outbox_event"),
        "replenishment": ("demand_history",),
    }
    assert len(tool.FUNCTIONS) == 4
    assert sum(len(tables) for tables in tool.PARENTS.values()) == 6


# --------------------------------------------------------------------------- DB tests


@pytest.mark.integration
async def test_0043_fresh_defaults_out_of_window_c16_oracle_and_baseline(tmp_path: Path) -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p4a_fresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD

        # --- catalog: existing 57 core + existing non-core partitions preserved; 6 DEFAULTs added ----
        rows = await _partition_rows(conn)
        assert len(rows) == 92  # 86 month + 6 DEFAULT
        assert sum(1 for row in rows if row["bound"] == "DEFAULT") == 6
        for parent, default_name in DEFAULT_NAMES.items():
            defaults = [row for row in rows if row["parent"] == parent and row["bound"] == "DEFAULT"]
            assert [row["name"] for row in defaults] == [default_name], parent
        assert len(_minutes_of(rows, "costing.cost_ledger_entry")) == 24
        assert len(_minutes_of(rows, "costing.cost_layer_consumption")) == 24
        assert len(_minutes_of(rows, "replenishment.demand_history")) == 24
        assert len(_minutes_of(rows, "traceability.serial_number_history")) == 6
        assert len(_minutes_of(rows, "platform.audit_event")) == 4
        assert len(_minutes_of(rows, "platform.outbox_event")) == 4

        for signature in (
            "costing.ensure_month_partitions(date, date)",
            "traceability.ensure_month_partitions(date, date)",
            "platform.ensure_month_partitions(date, date)",
            "platform._ensure_month_partition(text, text, text, date, date, text, text)",
            "replenishment.ensure_month_partitions(date, date)",
        ):
            assert await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL", signature), signature

        job_rows = {
            row["name"]: (row["cron_expr"], row["handler"], row["is_enabled"])
            for row in await conn.fetch(
                "SELECT name, cron_expr, handler, is_enabled FROM platform.job_definition "
                "WHERE name = ANY($1::text[])",
                list(ALL_JOB_SEEDS),
            )
        }
        assert job_rows == {name: (cron, handler, True) for name, (cron, handler) in ALL_JOB_SEEDS.items()}

        # --- clean gates: oracle (frozen head 0043 snapshot) + baseline strict + C-16 -----------------
        oracle_clean = _run_oracle_check(url)
        assert oracle_clean.returncode == 0, oracle_clean.stdout + oracle_clean.stderr
        assert "ORACLE MATCH" in oracle_clean.stdout
        assert "72 fixed month partitions" in oracle_clean.stdout
        assert "14 anchored month partitions" in oracle_clean.stdout
        assert "6 default partitions" in oracle_clean.stdout

        baseline_clean = _run_baseline_strict(url, tmp_path / "baseline-clean.json")
        assert baseline_clean.returncode == 0, baseline_clean.stdout + baseline_clean.stderr
        rc, _result, components = _run_c16(url)
        assert rc == 0
        assert components["partition_coverage"]["violations"] == 0
        assert components["rows_outside_partitions"]["violations"] == 0
        coverage = components["partition_coverage"]["metrics"]
        assert coverage["parents_checked"] == 6
        assert coverage["total_partitions_seen"] == 92
        assert coverage["minimum_expected_partitions"] == 92

        ids = await seed_core(conn)
        tenant = SYSTEM_TENANT_ID
        platform_next = _next_month_for_parent(rows, "platform.audit_event")
        demand_next = _next_month_for_parent(rows, "replenishment.demand_history")
        costing_next = _next_month_for_parent(rows, "costing.cost_ledger_entry")
        serial_next = _next_month_for_parent(rows, "traceability.serial_number_history")
        assert platform_next != demand_next  # anchored 4-month window vs fixed 24-month window on a fresh rebuild

        # --- out-of-window inserts succeed into DEFAULT (no hard-fail) -------------------------------
        audit_id = await _insert_audit(conn, tenant, platform_next)
        outbox_id = await _insert_outbox(conn, tenant, platform_next)
        demand_id = await _insert_demand(conn, tenant, ids, demand_next)
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event_default WHERE id = $1", audit_id) == 1
        assert await conn.fetchval("SELECT count(*) FROM platform.outbox_event_default WHERE id = $1", outbox_id) == 1
        assert (
            await conn.fetchval("SELECT count(*) FROM replenishment.demand_history_default WHERE id = $1", demand_id)
            == 1
        )
        assert (
            await conn.fetchval(
                "SELECT to_regclass($1)",
                f"platform.audit_event_{platform_next[0]:04d}{platform_next[1]:02d}",
            )
            is None
        )

        # C-16 still flags rows in DEFAULT (coverage is fine, rows_outside is gating).
        rc, _result, components = _run_c16(url)
        assert rc == 1
        assert components["rows_outside_partitions"]["violations"] == 3
        assert components["partition_coverage"]["violations"] == 0

        # --- direct maintenance: create partitions, move DEFAULT rows, idempotent, all 6 parents ----
        assert await conn.fetchval("SELECT platform.ensure_month_partitions($1::date, $2::date)", _month_start(platform_next), _month_start(platform_next)) == 2
        assert await conn.fetchval("SELECT replenishment.ensure_month_partitions($1::date, $2::date)", _month_start(demand_next), _month_start(demand_next)) == 1
        assert await conn.fetchval("SELECT costing.ensure_month_partitions($1::date, $2::date)", _month_start(costing_next), _month_start(costing_next)) == 2
        assert await conn.fetchval("SELECT traceability.ensure_month_partitions($1::date, $2::date)", _month_start(serial_next), _month_start(serial_next)) == 1
        # Idempotent second run: nothing new.
        assert await conn.fetchval("SELECT platform.ensure_month_partitions($1::date, $2::date)", _month_start(platform_next), _month_start(platform_next)) == 0
        assert await conn.fetchval("SELECT replenishment.ensure_month_partitions($1::date, $2::date)", _month_start(demand_next), _month_start(demand_next)) == 0
        assert await conn.fetchval("SELECT costing.ensure_month_partitions($1::date, $2::date)", _month_start(costing_next), _month_start(costing_next)) == 0
        assert await conn.fetchval("SELECT traceability.ensure_month_partitions($1::date, $2::date)", _month_start(serial_next), _month_start(serial_next)) == 0

        for parent, default_table in DEFAULT_NAMES.items():
            assert await conn.fetchval(f"SELECT count(*) FROM {DEFAULT_FQNS[parent]}") == 0, default_table
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.audit_event WHERE id = $1", audit_id
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.outbox_event WHERE id = $1", outbox_id
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM replenishment.demand_history WHERE id = $1", demand_id
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.audit_event WHERE id = $1 AND occurred_at >= $2::date AND occurred_at < ($2::date + interval '1 month')",
            audit_id,
            _month_start(platform_next),
        ) == 1
        # Maintenance re-enables the append-only trigger on the moved/default partitions: a direct
        # DELETE of the appended audit row is still rejected after the internal move.
        with pytest.raises(asyncpg.PostgresError):
            await conn.execute("DELETE FROM platform.audit_event WHERE id = $1", audit_id)
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event WHERE id = $1", audit_id) == 1

        extended = await _partition_rows(conn)
        assert len(extended) == 98  # 6 contiguous extension months (2 audit/outbox, 1 demand, 2 costing, 1 serial)
        for parent in PARENTS:
            assert sum(1 for row in extended if row["parent"] == parent and row["bound"] == "DEFAULT") == 1

        # --- C-16 passes on extended months; oracle accepts the contiguous extensions ----------------
        rc, _result, components = _run_c16(url)
        assert rc == 0, components
        assert components["partition_coverage"]["violations"] == 0
        assert components["rows_outside_partitions"]["violations"] == 0
        coverage = components["partition_coverage"]["metrics"]
        assert coverage["total_partitions_seen"] == 98
        assert coverage["minimum_expected_partitions"] == 92
        by_parent = coverage["by_parent"]
        assert by_parent["costing.cost_ledger_entry"]["extensions"] == [f"{costing_next[0]:04d}-{costing_next[1]:02d}"]
        assert by_parent["replenishment.demand_history"]["extensions"] == [f"{demand_next[0]:04d}-{demand_next[1]:02d}"]
        assert by_parent["traceability.serial_number_history"]["month_partitions"] == 7

        oracle_extended = _run_oracle_check(url)
        assert oracle_extended.returncode == 0, oracle_extended.stdout + oracle_extended.stderr
        assert "ORACLE MATCH" in oracle_extended.stdout
        assert "extension(s) accepted" in oracle_extended.stdout
        assert "75 fixed month partitions" in oracle_extended.stdout
        assert "17 anchored month partitions" in oracle_extended.stdout
        assert "98 total" in oracle_extended.stdout

        # Baseline strict accepts the contiguous core extensions too (rows outside core do not trip probes).
        baseline_extended = _run_baseline_strict(url, tmp_path / "baseline-extended.json")
        assert baseline_extended.returncode == 0, baseline_extended.stdout + baseline_extended.stderr
        baseline_report = json.loads((tmp_path / "baseline-extended.json").read_text(encoding="utf-8"))
        partition_diff = baseline_report["expected_vs_installed"]["core_partitions"]
        assert partition_diff["status"] == "match"
        assert partition_diff["installed_total"] == 60  # 57 + 3 core extensions
        assert partition_diff["extension_count"] == 3
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


@pytest.mark.integration
async def test_0043_worker_cli_runs_maintenance_jobs_and_moves_default_rows() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p4a_worker")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        rows = await _partition_rows(conn)
        ids = await seed_core(conn)
        platform_next = _next_month_for_parent(rows, "platform.audit_event")
        demand_next = _next_month_for_parent(rows, "replenishment.demand_history")
        costing_next = _next_month_for_parent(rows, "costing.cost_ledger_entry")
        serial_next = _next_month_for_parent(rows, "traceability.serial_number_history")

        audit_id = await _insert_audit(conn, SYSTEM_TENANT_ID, platform_next)
        outbox_id = await _insert_outbox(conn, SYSTEM_TENANT_ID, platform_next)
        demand_id = await _insert_demand(conn, SYSTEM_TENANT_ID, ids, demand_next)
        await conn.close()
        conn = None

        # ledger job: create costing/traceability months (payload range fills serial months contiguously).
        ledger = _run_worker(
            url,
            "ledger.partition.maintenance",
            {"from_month": f"{serial_next[0]:04d}-{serial_next[1]:02d}", "through_month": f"{costing_next[0]:04d}-{costing_next[1]:02d}"},
        )
        assert ledger["status"] == "succeeded" and ledger["kind"] == "sweep" and ledger["attempts"] == 1
        created = ledger["result"]["created"]
        assert created["costing"] == 2
        expected_serial_months = (costing_next[0] * 12 + costing_next[1]) - (serial_next[0] * 12 + serial_next[1]) + 1
        assert created["traceability"] == expected_serial_months
        assert ledger["result"]["total_created"] == 2 + expected_serial_months
        assert set(ledger["result"]["default_rows"]) == {
            "costing.cost_ledger_entry_default",
            "costing.cost_layer_consumption_default",
            "traceability.serial_number_history_default",
        }
        assert all(count == 0 for count in ledger["result"]["default_rows"].values())

        # platform job: moves the audit_event + outbox_event DEFAULT rows into the next month partitions.
        platform = _run_worker(
            url,
            "platform.partition.maintenance",
            {"from_month": f"{platform_next[0]:04d}-{platform_next[1]:02d}", "through_month": f"{platform_next[0]:04d}-{platform_next[1]:02d}"},
        )
        assert platform["status"] == "succeeded" and platform["kind"] == "sweep"
        assert platform["result"]["created"] == {"platform": 2}
        assert platform["result"]["total_created"] == 2
        assert platform["result"]["default_rows"] == {
            "platform.audit_event_default": 0,
            "platform.outbox_event_default": 0,
        }

        # replenishment job: moves the demand_history DEFAULT row into its next month partition.
        replenishment = _run_worker(
            url,
            "replenishment.partition.maintenance",
            {"from_month": f"{demand_next[0]:04d}-{demand_next[1]:02d}", "through_month": f"{demand_next[0]:04d}-{demand_next[1]:02d}"},
        )
        assert replenishment["status"] == "succeeded" and replenishment["kind"] == "sweep"
        assert replenishment["result"]["created"] == {"replenishment": 1}
        assert replenishment["result"]["total_created"] == 1
        assert replenishment["result"]["default_rows"] == {"replenishment.demand_history_default": 0}

        # Idempotent re-run: job succeeds with zero created and no default rows.
        again = _run_worker(
            url,
            "platform.partition.maintenance",
            {"from_month": f"{platform_next[0]:04d}-{platform_next[1]:02d}", "through_month": f"{platform_next[0]:04d}-{platform_next[1]:02d}"},
        )
        assert again["status"] == "succeeded"
        assert again["result"]["created"] == {"platform": 0}
        assert again["result"]["total_created"] == 0

        conn = await asyncpg.connect(url)
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event_default") == 0
        assert await conn.fetchval("SELECT count(*) FROM platform.outbox_event_default") == 0
        assert await conn.fetchval("SELECT count(*) FROM replenishment.demand_history_default") == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.audit_event WHERE id = $1 AND occurred_at >= $2::date AND occurred_at < ($2::date + interval '1 month')",
            audit_id,
            _month_start(platform_next),
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.outbox_event WHERE id = $1 AND occurred_at >= $2::date AND occurred_at < ($2::date + interval '1 month')",
            outbox_id,
            _month_start(platform_next),
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM replenishment.demand_history WHERE id = $1 AND bucket_date >= $2::date AND bucket_date < ($2::date + interval '1 month')",
            demand_id,
            _month_start(demand_next),
        ) == 1

        # C-16 passes after the worker-created contiguous extensions.
        rc, _result, components = _run_c16(url)
        assert rc == 0, components
        assert components["partition_coverage"]["violations"] == 0
        assert components["rows_outside_partitions"]["violations"] == 0
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


@pytest.mark.integration
async def test_0043_dirty_0042_to_head_downgrade_preflight_and_reupgrade() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p4a_dirty")
    conn = None
    try:
        up = run_alembic(url, "upgrade", PRIOR_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        assert await conn.fetchval("SELECT to_regclass('platform.audit_event_default')") is None
        assert await conn.fetchval("SELECT to_regclass('platform.ensure_month_partitions(date, date)')") is None

        # Seed in-window rows at 0042 using existing month partitions (must survive 0043 upgrade/downgrade).
        ids = await seed_core(conn)
        existing = await _partition_rows(conn)
        audit_month = _month_from_name(_minutes_of(existing, "platform.audit_event")[0])
        demand_month = _month_from_name(_minutes_of(existing, "replenishment.demand_history")[0])
        audit_id = await _insert_audit(conn, SYSTEM_TENANT_ID, audit_month)
        outbox_id = await _insert_outbox(conn, SYSTEM_TENANT_ID, audit_month)
        demand_id = await _insert_demand(conn, SYSTEM_TENANT_ID, ids, demand_month)

        head = run_alembic(url, "upgrade", "head")
        assert head.returncode == 0, head.stdout + head.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event WHERE id = $1", audit_id) == 1
        assert await conn.fetchval("SELECT count(*) FROM platform.outbox_event WHERE id = $1", outbox_id) == 1
        assert await conn.fetchval("SELECT count(*) FROM replenishment.demand_history WHERE id = $1", demand_id) == 1
        for parent, default_table in DEFAULT_NAMES.items():
            assert await conn.fetchval(f"SELECT count(*) FROM {DEFAULT_FQNS[parent]}") == 0, default_table
        rows = await _partition_rows(conn)
        platform_next = _next_month_for_parent(rows, "platform.audit_event")
        demand_next = _next_month_for_parent(rows, "replenishment.demand_history")

        # Out-of-window rows land in the new DEFAULTs; downgrade must refuse BEFORE any DDL.
        late_audit = await _insert_audit(conn, SYSTEM_TENANT_ID, platform_next)
        late_outbox = await _insert_outbox(conn, SYSTEM_TENANT_ID, platform_next)
        late_demand = await _insert_demand(conn, SYSTEM_TENANT_ID, ids, demand_next)
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event_default WHERE id = $1", late_audit) == 1
        assert await conn.fetchval("SELECT count(*) FROM platform.outbox_event_default WHERE id = $1", late_outbox) == 1
        assert await conn.fetchval("SELECT count(*) FROM replenishment.demand_history_default WHERE id = $1", late_demand) == 1

        refused = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert refused.returncode != 0
        refusal = refused.stdout + refused.stderr
        assert "P4-4a partition downgrade preflight failed" in refusal
        assert "platform.audit_event_default: 1 row(s)" in refusal
        assert "platform.outbox_event_default: 1 row(s)" in refusal
        assert "replenishment.demand_history_default: 1 row(s)" in refusal
        # No 0043 DDL executed: the failed downgrade stops before touching the 0043 objects. At head
        # 0044 the preceding reversible 0044 downgrade has already committed (alembic runs each
        # revision in its own transaction), so the version now sits at 0043 with functions, defaults
        # and rows all intact.
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        assert await conn.fetchval("SELECT to_regprocedure('platform.ensure_month_partitions(date, date)') IS NOT NULL")
        assert await conn.fetchval("SELECT to_regprocedure('replenishment.ensure_month_partitions(date, date)') IS NOT NULL")
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event_default WHERE id = $1", late_audit) == 1
        assert await conn.fetchval("SELECT count(*) FROM platform.outbox_event_default WHERE id = $1", late_outbox) == 1
        assert await conn.fetchval("SELECT count(*) FROM replenishment.demand_history_default WHERE id = $1", late_demand) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.job_definition WHERE name IN ('platform.partition.maintenance', 'replenishment.partition.maintenance')"
        ) == 2

        # Move the DEFAULT rows into month partitions, then downgrade succeeds and preserves data.
        assert await conn.fetchval(
            "SELECT platform.ensure_month_partitions($1::date, $2::date)", _month_start(platform_next), _month_start(platform_next)
        ) == 2
        assert await conn.fetchval(
            "SELECT replenishment.ensure_month_partitions($1::date, $2::date)", _month_start(demand_next), _month_start(demand_next)
        ) == 1
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event_default") == 0
        assert await conn.fetchval("SELECT count(*) FROM platform.outbox_event_default") == 0
        assert await conn.fetchval("SELECT count(*) FROM replenishment.demand_history_default") == 0

        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        for signature in (
            "platform.ensure_month_partitions(date, date)",
            "platform._ensure_month_partition(text, text, text, date, date, text, text)",
            "replenishment.ensure_month_partitions(date, date)",
        ):
            assert await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL", signature) is False, signature
        # The 0036 core defaults survive 0043 downgrade; only the three new P4-4a defaults disappear.
        for parent in NEW_DEFAULT_PARENTS:
            default_table = DEFAULT_NAMES[parent]
            assert await conn.fetchval("SELECT to_regclass($1) IS NULL", DEFAULT_FQNS[parent]), default_table
        for parent in ("costing.cost_ledger_entry", "costing.cost_layer_consumption", "traceability.serial_number_history"):
            assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", DEFAULT_FQNS[parent])
        assert await conn.fetchval("SELECT to_regprocedure('costing.ensure_month_partitions(date, date)') IS NOT NULL")
        assert await conn.fetchval("SELECT to_regprocedure('traceability.ensure_month_partitions(date, date)') IS NOT NULL")
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.job_definition WHERE name IN ('platform.partition.maintenance', 'replenishment.partition.maintenance')"
        ) == 0
        # Maintained month partitions + all rows are preserved across downgrade.
        assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"platform.audit_event_{platform_next[0]:04d}{platform_next[1]:02d}")
        assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"platform.outbox_event_{platform_next[0]:04d}{platform_next[1]:02d}")
        assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"replenishment.demand_history_{demand_next[0]:04d}{demand_next[1]:02d}")
        for row_id, table in ((audit_id, "platform.audit_event"), (outbox_id, "platform.outbox_event"), (late_audit, "platform.audit_event"), (late_outbox, "platform.outbox_event")):
            assert await conn.fetchval(f"SELECT count(*) FROM {table} WHERE id = $1", row_id) == 1
        for row_id in (demand_id, late_demand):
            assert await conn.fetchval("SELECT count(*) FROM replenishment.demand_history WHERE id = $1", row_id) == 1

        # Re-upgrade restores functions/defaults/jobs; maintained months and rows stay.
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        for parent, default_table in DEFAULT_NAMES.items():
            assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", DEFAULT_FQNS[parent]), default_table
            assert await conn.fetchval(f"SELECT count(*) FROM {DEFAULT_FQNS[parent]}") == 0, default_table
        for signature in (
            "platform.ensure_month_partitions(date, date)",
            "replenishment.ensure_month_partitions(date, date)",
        ):
            assert await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL", signature), signature
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.job_definition WHERE name IN ('platform.partition.maintenance', 'replenishment.partition.maintenance')"
        ) == 2
        assert await conn.fetchval("SELECT count(*) FROM platform.audit_event WHERE id = $1", late_audit) == 1
        assert await conn.fetchval("SELECT count(*) FROM platform.outbox_event WHERE id = $1", late_outbox) == 1
        assert await conn.fetchval("SELECT count(*) FROM replenishment.demand_history WHERE id = $1", late_demand) == 1
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
