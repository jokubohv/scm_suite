"""Tests for migration 0045 — defaults backfill + active approval-round uniqueness.

Covers static registration (revision chain, manifests, M29 row, oracle/catalog/FK heads) and a
fresh 0044 -> 0045 upgrade: cloned SYSTEM job catalogue (fidelity), default approval definitions,
pricing fallback setting, legacy string-setting normalisation, partial-unique active request index,
idempotent re-upgrade, and the guarded downgrade (pre-existing/customised/referenced rows kept).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    run_alembic,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0045_defaults_approval_rounds.py"
HEAD = "0045_defaults_approval_rounds"
PRIOR = "0044_reporting_completeness"
NEXT = "0046_outbox_relay"
CURRENT_HEAD = "0051_receiving_requirements"
SYSTEM = str(SYSTEM_TENANT_ID)


def test_0045_static_registration_chain_manifests_and_heads() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD and down_revision == PRIOR and len(HEAD) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert result.revisions[-1] == CURRENT_HEAD
    assert len(result.revisions) == 51
    position = result.revisions.index(HEAD)
    assert result.revisions[position - 1] == PRIOR
    assert result.revisions[position + 1] == NEXT
    assert result.revisions[-7:] == [HEAD, NEXT, "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", CURRENT_HEAD]

    feature_sets = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    fs00 = next(fs for fs in feature_sets["feature_sets"] if fs.get("id") == "FS-00" or fs.get("code") == "FS-00")
    assert f"alembic:{HEAD}" in fs00["migrations"]

    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    par00 = next(task for task in parallel["tasks"] if task.get("id") == "PAR-00")
    assert HEAD in par00["migration_revisions"]

    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M29 | `{HEAD}` |" in data_model

    oracle_text = (REPO_ROOT / "tools" / "phase2_oracle.py").read_text(encoding="utf-8")
    assert f'EXPECTED_HEAD = "{CURRENT_HEAD}"' in oracle_text
    catalog = json.loads(
        (REPO_ROOT / "inventory-data-model" / "phase2" / "expected-head-catalog.json").read_text(encoding="utf-8")
    )
    assert catalog["head"] == CURRENT_HEAD
    fk_edges = json.loads(
        (REPO_ROOT / "inventory-data-model" / "verification" / "fk_edges.json").read_text(encoding="utf-8")
    )
    assert fk_edges["meta"]["oracle_head"] == CURRENT_HEAD


@pytest.mark.integration
async def test_0045_backfill_index_downgrade_and_reupgrade() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_0045")
    conn = None
    try:
        up = run_alembic(url, "upgrade", PRIOR)
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)

        # SYSTEM catalogue + two non-SYSTEM tenants.
        system_jobs = [
            dict(row)
            for row in await conn.fetch(
                "SELECT name, queue, handler, cron_expr, timeout_seconds, max_attempts, singleton, "
                "payload_schema, is_enabled FROM platform.job_definition WHERE tenant_id = $1 ORDER BY name",
                SYSTEM_TENANT_ID,
            )
        ]
        assert len(system_jobs) == 59
        t1, t2 = uuid.uuid4(), uuid.uuid4()
        for tenant_id, code in ((t1, "D45A"), (t2, "D45B")):
            await conn.execute(
                "INSERT INTO platform.tenant (id, tenant_id, code, name, base_currency_code, timezone, status) "
                "VALUES ($1, $1, $2, $3, 'USD', 'UTC', 'ACTIVE')",
                tenant_id,
                code,
                f"0045 tenant {code}",
            )
        # Pre-existing T1 job rows: one identical to a SYSTEM row (indistinguishable from a clone)
        # and one customised (must survive downgrade).
        clone_name = system_jobs[0]["name"]
        custom_src = system_jobs[1]
        await conn.execute(
            "INSERT INTO platform.job_definition "
            "(id, tenant_id, name, queue, handler, cron_expr, timeout_seconds, max_attempts, singleton, payload_schema, is_enabled) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)",
            uuid.uuid4(),
            t1,
            clone_name,
            system_jobs[0]["queue"],
            system_jobs[0]["handler"],
            system_jobs[0]["cron_expr"],
            system_jobs[0]["timeout_seconds"],
            system_jobs[0]["max_attempts"],
            system_jobs[0]["singleton"],
            system_jobs[0]["payload_schema"],
            system_jobs[0]["is_enabled"],
        )
        await conn.execute(
            "INSERT INTO platform.job_definition "
            "(id, tenant_id, name, queue, handler, cron_expr, timeout_seconds, max_attempts, singleton, payload_schema, is_enabled) "
            "VALUES ($1, $2, $3, $4, 'custom.handler', $5, $6, $7, $8, $9, $10)",
            uuid.uuid4(),
            t1,
            custom_src["name"],
            custom_src["queue"],
            custom_src["cron_expr"],
            custom_src["timeout_seconds"],
            custom_src["max_attempts"],
            custom_src["singleton"],
            custom_src["payload_schema"],
            custom_src["is_enabled"],
        )
        # Legacy string-encoded settings for normalisation.
        for namespace, key, raw, value_type in (
            ("inventory", "quality.hold_requires_approval", '"false"', "BOOLEAN"),
            ("manufacturing", "over_issue_tolerance_pct", '"42"', "NUMBER"),
        ):
            await conn.execute(
                "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
                "VALUES ($1, $2, $3, $4, $5::jsonb, $6, true)",
                uuid.uuid4(),
                t1,
                namespace,
                key,
                raw,
                value_type,
            )

        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == CURRENT_HEAD

        # 1. Partial unique active-request index replaced the blanket unique constraint.
        index_def = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'platform' "
            "AND indexname = 'uq_approval_request_active_document'"
        )
        assert index_def and "UNIQUE" in index_def and "PENDING" in index_def
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_approval_request_document'"
        ) == 0

        # Job catalogue cloned into both tenants (59 each) with fidelity; pre-existing T1 rows kept.
        for tenant_id in (t1, t2):
            assert await conn.fetchval(
                "SELECT count(*) FROM platform.job_definition WHERE tenant_id = $1", tenant_id
            ) == 59
        cloned = dict(
            await conn.fetchrow(
                "SELECT name, queue, handler, cron_expr, timeout_seconds, max_attempts, singleton, "
                "payload_schema, is_enabled FROM platform.job_definition WHERE tenant_id = $1 AND name = $2",
                t2,
                custom_src["name"],
            )
        )
        assert cloned == custom_src
        assert await conn.fetchval(
            "SELECT handler FROM platform.job_definition WHERE tenant_id = $1 AND name = $2",
            t1,
            custom_src["name"],
        ) == "custom.handler"

        # Default approval definitions provisioned for both tenants.
        for tenant_id in (t1, t2):
            rows = {
                row["document_type"]: dict(row)
                for row in await conn.fetch(
                    "SELECT document_type, condition::text AS condition, steps::text AS steps, is_enabled, priority "
                    "FROM platform.approval_definition "
                    "WHERE tenant_id = $1 AND document_type IN ('QUALITY_HOLD','WARRANTY_CLAIM_OVERRIDE')",
                    tenant_id,
                )
            }
            assert set(rows) == {"QUALITY_HOLD", "WARRANTY_CLAIM_OVERRIDE"}
            assert json.loads(rows["QUALITY_HOLD"]["condition"]) == {}
            steps = json.loads(rows["QUALITY_HOLD"]["steps"])
            assert steps[0]["roles"] == ["admin"]

        # Pricing fallback default = false and legacy strings normalised in place.
        for tenant_id in (t1, t2):
            value, value_type, kind = await conn.fetchrow(
                "SELECT value::text AS value, value_type, jsonb_typeof(value) AS kind FROM platform.tenant_setting "
                "WHERE tenant_id = $1 AND namespace = 'pricing' AND key = 'allow_base_currency_fallback'",
                tenant_id,
            )
            assert kind == "boolean" and json.loads(value) is False and value_type == "BOOL"
        for namespace, key, expected, expected_kind in (
            ("inventory", "quality.hold_requires_approval", False, "boolean"),
            ("manufacturing", "over_issue_tolerance_pct", 42, "number"),
        ):
            value, kind = await conn.fetchrow(
                "SELECT value::text AS value, jsonb_typeof(value) AS kind FROM platform.tenant_setting "
                "WHERE tenant_id = $1 AND namespace = $2 AND key = $3",
                t1,
                namespace,
                key,
            )
            assert kind == expected_kind and json.loads(value) == expected

        # 2. Partial unique enforcement: only one PENDING round per document; terminal rounds repeat.
        doc_id = uuid.uuid4()
        pending_insert = (
            "INSERT INTO platform.approval_request (id, tenant_id, document_type, document_id, status) "
            "VALUES ($1, $2, 'INVENTORY_COUNT', $3, $4)"
        )
        await conn.execute(pending_insert, uuid.uuid4(), t1, doc_id, "PENDING")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(pending_insert, uuid.uuid4(), t1, doc_id, "PENDING")
        await conn.execute(pending_insert, uuid.uuid4(), t1, doc_id, "APPROVED")
        await conn.execute(pending_insert, uuid.uuid4(), t1, doc_id, "REJECTED")
        await conn.execute(pending_insert, uuid.uuid4(), t1, doc_id, "REJECTED")
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.approval_request WHERE tenant_id = $1 AND document_id = $2",
            t1,
            doc_id,
        ) == 4

        # 3. Downgrade guard: referenced/cloned rows are preserved appropriately.
        qh_def = await conn.fetchval(
            "SELECT id FROM platform.approval_definition WHERE tenant_id = $1 AND document_type = 'QUALITY_HOLD'",
            t1,
        )
        referenced_doc = uuid.uuid4()
        await conn.execute(
            "INSERT INTO platform.approval_request (id, tenant_id, document_type, document_id, definition_id, status) "
            "VALUES ($1, $2, 'QUALITY_HOLD', $3, $4, 'APPROVED')",
            uuid.uuid4(),
            t1,
            referenced_doc,
            qh_def,
        )
        referenced_job_name = system_jobs[2]["name"]
        referenced_job_def = await conn.fetchval(
            "SELECT id FROM platform.job_definition WHERE tenant_id = $1 AND name = $2", t1, referenced_job_name
        )
        await conn.execute(
            "INSERT INTO platform.job_run (id, tenant_id, job_definition_id, run_key, status) "
            "VALUES ($1, $2, $3, $4, 'SUCCEEDED')",
            uuid.uuid4(),
            t1,
            referenced_job_def,
            f"0045-run-{uuid.uuid4().hex[:8]}",
        )

        # Downgrade caveat: restoring the blanket unique constraint fails while a document has
        # multiple historical approval rounds; the failed migration rolls back cleanly.
        blocked = run_alembic(url, "downgrade", PRIOR)
        assert blocked.returncode != 0, blocked.stdout + blocked.stderr
        # Alembic commits per revision: 0050/0049/0048/0047/0046 downgrades succeed first, then the 0045 guard
        # refuses before its DDL and 0045 rolls back cleanly, leaving the database at 0045.
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.approval_request WHERE tenant_id = $1 AND document_id = $2",
            t1,
            doc_id,
        ) == 4
        # Remove the multi-round history fixture (operator would retain it and not downgrade).
        await conn.execute(
            "DELETE FROM platform.approval_request WHERE tenant_id = $1 AND document_id = $2", t1, doc_id
        )

        down = run_alembic(url, "downgrade", PRIOR)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_approval_request_document'"
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = 'platform' "
            "AND indexname = 'uq_approval_request_active_document'"
        ) == 0
        # T2 cloned jobs removed; T1 keeps its customised row and the referenced clone.
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.job_definition WHERE tenant_id = $1", t2
        ) == 0
        t1_jobs = {
            row["name"]
            for row in await conn.fetch("SELECT name FROM platform.job_definition WHERE tenant_id = $1", t1)
        }
        assert t1_jobs == {custom_src["name"], referenced_job_name}
        t1_defs = {
            row["document_type"]
            for row in await conn.fetch(
                "SELECT document_type FROM platform.approval_definition WHERE tenant_id = $1 "
                "AND document_type IN ('QUALITY_HOLD','WARRANTY_CLAIM_OVERRIDE')",
                t1,
            )
        }
        assert t1_defs == {"QUALITY_HOLD"}  # referenced definition preserved, unreferenced removed
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.approval_definition WHERE tenant_id = $1 "
            "AND document_type IN ('QUALITY_HOLD','WARRANTY_CLAIM_OVERRIDE')",
            t2,
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.tenant_setting WHERE namespace = 'pricing' "
            "AND key = 'allow_base_currency_fallback'"
        ) == 0
        # Normalised legacy settings are not reverted to JSON strings.
        kind = await conn.fetchval(
            "SELECT jsonb_typeof(value) FROM platform.tenant_setting "
            "WHERE tenant_id = $1 AND namespace = 'inventory' AND key = 'quality.hold_requires_approval'",
            t1,
        )
        assert kind == "boolean"

        # 4. Re-upgrade restores missing defaults idempotently.
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == CURRENT_HEAD
        for tenant_id in (t1, t2):
            assert await conn.fetchval(
                "SELECT count(*) FROM platform.job_definition WHERE tenant_id = $1", tenant_id
            ) == 59
            assert await conn.fetchval(
                "SELECT count(*) FROM platform.approval_definition WHERE tenant_id = $1 "
                "AND document_type IN ('QUALITY_HOLD','WARRANTY_CLAIM_OVERRIDE')",
                tenant_id,
            ) == 2
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.tenant_setting WHERE namespace = 'pricing' "
            "AND key = 'allow_base_currency_fallback' AND value = 'false'::jsonb AND tenant_id <> $1",
            SYSTEM_TENANT_ID,
        ) == 2
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(db_name)
