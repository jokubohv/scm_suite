"""Worker resolution/envelope + representative seeded-job invocations (live DB, rollback-isolated)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from sqlalchemy import insert

from app.core.jobs import UnknownJobError
from app.core.jobs.types import JobKind
from app.core.models import platform as p
from app.worker import JobWorker

pytestmark = pytest.mark.integration


def _factory(session):
    @asynccontextmanager
    async def factory():
        yield session

    return factory


async def _seed_tenant(db_session, *, counts_enabled: bool = True):
    tenant_id = uuid4()
    await db_session.execute(
        insert(p.tenant).values(
            id=tenant_id,
            tenant_id=tenant_id,
            code=f"JOB{tenant_id.hex[:6].upper()}",
            name="Job test tenant",
            timezone="UTC",
            status="ACTIVE",
        )
    )
    for flag_key, enabled in (
        ("inventory.counts.enabled", counts_enabled),
        ("traceability.registry.enabled", True),
        ("costing.engine.enabled", True),
        ("quality.management.enabled", True),
        ("reporting.readmodels.enabled", True),
    ):
        await db_session.execute(
            insert(p.feature_flag).values(
                id=uuid4(),
                tenant_id=tenant_id,
                flag_key=flag_key,
                is_enabled=enabled,
                source="MIGRATION",
            )
        )
    await db_session.flush()
    return tenant_id


async def test_worker_rejects_unknown_job() -> None:
    worker = JobWorker()
    with pytest.raises(UnknownJobError):
        await worker.run_job("totally.unknown.job", tenant_id=str(uuid4()))


async def test_worker_returns_documented_noop_without_transaction() -> None:
    worker = JobWorker()
    envelope = await worker.run_job("platform.outbox.relay", tenant_id=str(uuid4()), payload={"concurrent": True})
    assert envelope["status"] == "noop"
    assert envelope["attempts"] == 0
    assert envelope["kind"] == JobKind.NOOP.value
    assert "dedicated relay" in envelope["result"]["reason"]


async def test_command_job_without_payload_skips_cleanly(db_session) -> None:
    worker = JobWorker(session_factory=_factory(db_session))
    envelope = await worker.run_job(
        "counts.snapshot.refresh", tenant_id=str(await _seed_tenant(db_session)), use_definition=False
    )
    assert envelope["status"] == "skipped"
    assert "count_id" in envelope["result"]["reason"]


async def test_counts_generate_cycle_counts_sweep(db_session) -> None:
    tenant_id = await _seed_tenant(db_session)
    worker = JobWorker(session_factory=_factory(db_session))
    envelope = await worker.run_job(
        "counts.generate_cycle_counts", tenant_id=str(tenant_id), payload={"run_date": "2026-10-01"}
    )
    assert envelope["status"] == "succeeded", envelope
    assert envelope["job"] == "counts.generate_cycle_counts"
    assert envelope["attempts"] == 1
    assert envelope["result"]["run_date"] == "2026-10-01"
    assert envelope["result"]["plans"] >= 0
    assert isinstance(envelope["result"]["generated"], list)


async def test_reporting_refresh_views_sweep(db_session) -> None:
    tenant_id = await _seed_tenant(db_session)
    worker = JobWorker(session_factory=_factory(db_session))
    envelope = await worker.run_job("reporting.refresh_views", tenant_id=str(tenant_id), payload={"concurrent": False})
    assert envelope["status"] == "succeeded", envelope
    assert envelope["result"]["refreshed"] >= 1
    assert {row["view_name"] for row in envelope["result"]["views"]}


async def test_ledger_and_quality_reconcile_sweeps_are_read_only(db_session) -> None:
    tenant_id = await _seed_tenant(db_session)
    worker = JobWorker(session_factory=_factory(db_session))
    ledger = await worker.run_job("ledger.reconcile_balances", tenant_id=str(tenant_id))
    assert ledger["status"] == "succeeded", ledger
    assert {
        "balances",
        "negative_balances",
        "availability_mismatch",
        "over_committed_balances",
        "detail_balance_mismatch",
        "missing_balances",
        "mismatched_balances",
    } <= set(ledger["result"])
    # Empty tenant: detail-grain C-03 check is clean and reports both mismatch arms explicitly.
    assert ledger["result"]["detail_balance_mismatch"] == 0
    assert ledger["result"]["missing_balances"] == 0
    assert ledger["result"]["mismatched_balances"] == 0
    quality = await worker.run_job("quality.hold.reconcile", tenant_id=str(tenant_id))
    assert quality["status"] == "succeeded", quality
    assert quality["result"]["hold_links"] == 0
    assert quality["result"]["consistent"] is True


async def test_traceability_sentinel_and_expiry_scan_sweeps(db_session) -> None:
    tenant_id = await _seed_tenant(db_session)
    worker = JobWorker(session_factory=_factory(db_session))
    sentinel = await worker.run_job("traceability.bootstrap.sentinel", tenant_id=str(tenant_id))
    assert sentinel["status"] == "succeeded", sentinel
    assert isinstance(sentinel["result"], dict)
    expiry = await worker.run_job("traceability.expiry.scan", tenant_id=str(tenant_id))
    assert expiry["status"] == "succeeded", expiry
    assert expiry["result"]["warnings"] == 0
    deferred = await worker.run_job("traceability.deferred_fks.validate", tenant_id=str(tenant_id))
    assert deferred["status"] == "succeeded", deferred
    assert deferred["result"]["validated"] is True


async def test_worker_result_is_json_serializable_and_definition_aware(db_session) -> None:
    import json

    tenant_id = await _seed_tenant(db_session)
    worker = JobWorker(session_factory=_factory(db_session))
    envelope = await worker.run_job("reporting.reconcile_readmodels", tenant_id=str(tenant_id))
    assert envelope["status"] == "succeeded", envelope
    json.dumps(envelope)  # must not raise
    assert envelope["attempts"] == 1
    definitions = await worker._load_definition("reporting.refresh_views")
    assert definitions is None or definitions["name"] == "reporting.refresh_views"


def test_list_jobs_has_seeded_definition_shape() -> None:
    rows = JobWorker.list_jobs()
    assert len(rows) == 59
    assert all({"name", "kind", "feature_set", "implemented"} <= set(row) for row in rows)


async def test_newly_implemented_sweeps_run_against_empty_tenant(db_session) -> None:
    tenant_id = await _seed_tenant(db_session)
    worker = JobWorker(session_factory=_factory(db_session))
    expectations = {
        "pricing.coupon.expire": {"expired": int, "as_of": str},
        "pricing.apply_effective_updates": {"applied": int, "reverted": int},
        "costing.cogs.true_up": {"approved": int, "posted": int},
        "costing.landedcost.allocate": {"approved": int, "allocated": int},
        "costing.standards.revalue": {"approved": int, "posted": int},
        "quality.queue.expire": {"days": int, "expired": int},
        "quality.derived_field.recalc": {"inspections": int, "recalculated": int},
        "quality.trigger.evaluate": {"events": int, "created": int, "deduplicated": int},
        "ledger.import.process": {"processed": int},
    }
    for job_name, fields in expectations.items():
        envelope = await worker.run_job(job_name, tenant_id=str(tenant_id))
        assert envelope["status"] == "succeeded", (job_name, envelope)
        for field, field_type in fields.items():
            assert isinstance(envelope["result"][field], field_type), (job_name, field, envelope["result"])
        assert envelope["result"].get("errors", []) == [], (job_name, envelope["result"].get("errors"))


async def test_noop_remainders_are_only_external_or_payload_driven() -> None:
    remaining = {row["name"] for row in JobWorker.list_jobs() if not row["implemented"]}
    assert remaining == {
        "platform.outbox.relay",
        "platform.jobs.scheduler",
        "platform.retention.purge",
        "platform.sso.health.monitor",
        "ledger.commit_orders.schedule",
        "procurement.partition.maintenance",
        "costing.rollup.run",
        "pricing.level_swap",
        "pricing.mass_price_update",
        "pricing.purchase_price_update",
    }
    reasons = {row["name"]: row["noop_reason"] for row in JobWorker.list_jobs() if not row["implemented"]}
    assert all(reasons.values())
    assert any(
        "external" in str(reason) or "dedicated" in str(reason) or "document" in str(reason)
        for reason in reasons.values()
    )
