"""Central handlers for every seeded ``platform.job_definition`` (FS-00 residual task).

Each seeded job maps to either:

* an existing async service method (``sweep``/``command`` handlers below), invoked inside the worker's
  tenant-scoped transaction, or
* a documented idempotent no-op (``noop`` specs with an explicit ``reason``) when the feature is
  deploy-dark, event-driven elsewhere, payload/document-driven, or the repair path is not implemented
  by the owning feature set yet.

Handlers return JSON-able dicts; the worker wraps them with the standard job-result envelope and owns
retries/advisory locks/timeouts. No handler posts inventory directly except through owning services.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.core.jobs.types import JobContext, JobKind, JobSpec
from app.core.posting_freeze import guard_job_posting

__all__ = ["JOB_SPECS", "SEEDED_FEATURE_SETS"]

SEEDED_FEATURE_SETS = (
    "FS-00",
    "FS-01",
    "FS-02",
    "FS-03",
    "FS-04",
    "FS-05",
    "FS-06",
    "FS-07",
    "FS-08",
    "FS-10",
    "FS-12",
    "FS-13",
    "FS-14",
    "FS-15",
)

SYSTEM_TENANT_ID = "00000000-0000-0000-0000-000000000000"


# --------------------------------------------------------------------------- helpers -------------
def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(item) for item in value]
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _skip(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "skipped", "reason": reason, **extra}


async def _tenant_setting(session: Any, tenant_id: str, key: str) -> Any:
    row = await session.execute(
        text(
            "SELECT value FROM platform.tenant_setting "
            "WHERE tenant_id = :tenant AND namespace = 'inventory' AND key = :key"
        ),
        {"tenant": tenant_id, "key": f"quality.{key}"},
    )
    return row.scalar_one_or_none()


# --------------------------------------------------------------------------- partition maintenance --
# P4-4a / D-01: month-partition maintenance for the six partitioned parents. The SQL functions
# (0036 costing/traceability + 0043 platform/replenishment) are idempotent and advisory-locked; these
# handlers only call them and report the created counts and remaining DEFAULT rows. They issue DDL
# (CREATE TABLE / DETACH / ATTACH partitions), so the worker's DB role must own the partitioned
# parents and have CREATE on their schemas (migration/owner role, not platform_app).
PARTITION_PARENTS_BY_SCHEMA: dict[str, tuple[str, ...]] = {
    "costing": ("cost_ledger_entry", "cost_layer_consumption"),
    "traceability": ("serial_number_history",),
    "platform": ("audit_event", "outbox_event"),
    "replenishment": ("demand_history",),
}


def _parse_month_value(value: Any, field: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().replace(day=1)
    if isinstance(value, date):
        return value.replace(day=1)
    text_value = str(value).strip()
    if len(text_value) == 7:
        text_value = f"{text_value}-01"
    try:
        parsed = datetime.strptime(text_value[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"partition maintenance payload {field} must be YYYY-MM or YYYY-MM-DD") from exc
    return parsed.replace(day=1)


def _add_months(month: date, delta: int) -> date:
    total = month.year * 12 + (month.month - 1) + delta
    return date(total // 12, total % 12 + 1, 1)


async def _assert_partition_maintenance_privileges(ctx: JobContext, schemas: tuple[str, ...]) -> None:
    """Fail fast with an actionable message if the worker role cannot run partition DDL."""
    parents = [f"{schema}.{table}" for schema in schemas for table in PARTITION_PARENTS_BY_SCHEMA[schema]]
    result = await ctx.session.execute(
        text(
            """
            SELECT n.nspname || '.' || c.relname AS parent,
                   pg_has_role(current_user, c.relowner, 'USAGE') AS owns_parent,
                   has_schema_privilege(current_user, n.nspname, 'CREATE') AS can_create
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind = 'p'
               AND n.nspname || '.' || c.relname = ANY(:parents)
            """
        ),
        {"parents": parents},
    )
    rows = {row["parent"]: row for row in result.mappings().all()}
    missing = [
        parent
        for parent in parents
        if parent not in rows or not rows[parent]["owns_parent"] or not rows[parent]["can_create"]
    ]
    if missing:
        raise RuntimeError(
            "partition maintenance requires a DB role that owns the partitioned parent tables and has "
            "CREATE on their schemas (run the job with the migration/owner DATABASE_URL; platform_app "
            f"cannot issue partition DDL). Missing privilege for: {', '.join(missing)}"
        )


async def _run_partition_maintenance(ctx: JobContext, schemas: tuple[str, ...]) -> dict[str, Any]:
    from_month = _parse_month_value(ctx.get("from_month"), "from_month")
    through_month = _parse_month_value(ctx.get("through_month"), "through_month")
    if from_month is None and through_month is None:
        current = datetime.now(UTC).date().replace(day=1)
        from_month = current
        through_month = _add_months(current, 2)
    elif from_month is None:
        raise ValueError("partition maintenance payload requires from_month when through_month is set")
    elif through_month is None:
        through_month = _add_months(from_month, 2)
    if from_month > through_month:
        raise ValueError("partition maintenance from_month is after through_month")

    await _assert_partition_maintenance_privileges(ctx, schemas)
    created: dict[str, int] = {}
    for schema in schemas:
        count = await ctx.session.scalar(
            text(f"SELECT {schema}.ensure_month_partitions(CAST(:from_month AS date), CAST(:through_month AS date))"),
            {"from_month": from_month, "through_month": through_month},
        )
        created[schema] = int(count or 0)

    default_rows: dict[str, int] = {}
    for schema in schemas:
        for table_name in PARTITION_PARENTS_BY_SCHEMA[schema]:
            default_table = f"{schema}.{table_name}_default"
            exists = await ctx.session.scalar(text("SELECT to_regclass(:name)"), {"name": default_table})
            if exists is None:
                default_rows[default_table] = -1
                continue
            count = await ctx.session.scalar(text(f"SELECT count(*) FROM {default_table}"))
            default_rows[default_table] = int(count or 0)
    return {
        "job": ctx.job_name,
        "from_month": f"{from_month:%Y-%m}",
        "through_month": f"{through_month:%Y-%m}",
        "created": created,
        "total_created": sum(created.values()),
        "default_rows": default_rows,
    }


# =========================================================================== FS-00 platform =======
async def platform_outbox_relay_job(ctx: JobContext) -> dict[str, Any]:
    return _skip(
        "dedicated relay process owns the outbox polling loop",
        process="python -m app.core.outbox_relay",
        job=ctx.job_name,
    )


async def platform_retention_purge_job(ctx: JobContext) -> dict[str, Any]:
    return _skip(
        "retention purge implementation deferred; retention_ledger_years setting validated by platform admin",
        setting="retention_ledger_years",
    )


async def platform_sso_health_monitor_job(ctx: JobContext) -> dict[str, Any]:
    return _skip("SSO connections are health-checked on demand by the auth context; no scheduled probe yet")


async def platform_scheduler_job(ctx: JobContext) -> dict[str, Any]:
    return _skip("external scheduler (python -m app.workers.scheduler) consumes platform.job_run; this worker executes resolved job names")


async def platform_partition_maintenance_job(ctx: JobContext) -> dict[str, Any]:
    """P4-4a: month-partition maintenance for ``platform.audit_event`` and ``platform.outbox_event``."""
    return await _run_partition_maintenance(ctx, ("platform",))


# =========================================================================== FS-01 item ===========
async def item_reference_validate_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.item_master.service import ItemMasterService

    service = ItemMasterService(ctx.session, ctx.tenant_id)
    await service.ensure_reference()
    return {"reference": "validated", "tenant_id": ctx.tenant_id}


async def item_inventory_defaults_repair_job(ctx: JobContext) -> dict[str, Any]:
    result = await ctx.session.execute(
        text(
            """
            SELECT count(*) AS missing_defaults
              FROM item_master.item i
             WHERE i.tenant_id = :tenant
               AND NOT EXISTS (
                   SELECT 1 FROM item_master.item_inventory x
                    WHERE x.tenant_id = i.tenant_id AND x.item_id = i.id
               )
            """
        ),
        {"tenant": ctx.tenant_id},
    )
    missing = int(result.scalar_one())
    return {
        "items_checked": "all",
        "missing_inventory_defaults": missing,
        "repair": "read-only detection; repair runs through the item-master inventory API",
    }


# =========================================================================== FS-02 pricing ========
async def pricing_recompute_dynamic_collections_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.pricing.service import PricingService

    service = PricingService(ctx.session)
    return await service.recompute_collection(
        tenant_id=ctx.tenant_id,
        collection_id=str(ctx.get("collection_id")) if ctx.get("collection_id") else None,
        actor_id=ctx.actor_id,
    )


# =========================================================================== FS-03 traceability ===
async def traceability_bootstrap_sentinel_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.traceability.service import run_bootstrap_sentinel

    return await run_bootstrap_sentinel(ctx.session, ctx.tenant_id)


async def traceability_deferred_fk_close_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.traceability.service import run_deferred_fk_close

    return await run_deferred_fk_close(ctx.session, ctx.tenant_id)


# =========================================================================== FS-04 ledger ==========
async def ledger_reconcile_balances_job(ctx: JobContext) -> dict[str, Any]:
    """C-03 / G-16: compare balances against detail truth at detail grain, including ``qty_class``.

    Truth is ``SUM(detail.qty_base)`` joined to the line for its ``qty_class``, physical lines only
    (``line.qty_base <> 0`` excludes value-only lines). The comparison is a FULL JOIN so both a wrong
    balance and a non-zero detail position with no balance row are reported; a consistent ledger that
    holds ON_HAND and IN_TRANSIT positions for the same (item, location, ...) key has zero mismatches
    (the old job grouped without ``qty_class`` and only LEFT-JOINed from balances, so every in-transit
    position produced a false mismatch and missing balances were invisible).

    ``availability_mismatch`` (F3/M4): ``qty_available`` is generated as
    ``GREATEST(qty_on_hand - qty_committed, 0)``; a position may legitimately be over-committed when a
    backordered commitment exists (COMPLETE commit mode), so the old
    ``qty_on_hand <> qty_committed + qty_available`` formula false-positived valid over-commit. The
    metric now compares the generated column to its own generation expression: it is a schema-shape
    invariant (expected 0; only detects a drifted column definition) and is NOT evidence of correct
    over-commit policy. The meaningful signal is ``over_committed_balances``, which counts stock KEYS
    where the aggregate-row ``qty_committed`` exceeds total ON_HAND across aggregate + lot + serial
    rows (B1/M4); over-commit with a backordered commitment is legal and non-gating.
    """
    mismatches = await ctx.session.execute(
        text(
            """
            WITH detail_totals AS (
                SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id,
                       d.ownership, l.qty_class, d.lot_id, d.serial_id, sum(d.qty_base) AS detail_qty
                  FROM inventory_ledger.inventory_transaction_detail d
                  JOIN inventory_ledger.inventory_transaction_line l
                    ON l.tenant_id = d.tenant_id AND l.id = d.inventory_transaction_line_id
                 WHERE d.tenant_id = :tenant
                   AND l.qty_base <> 0
                 GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id,
                          d.ownership, l.qty_class, d.lot_id, d.serial_id
            )
            SELECT count(*) FILTER (WHERE b.id IS NULL) AS missing_balances,
                   count(*) FILTER (WHERE b.id IS NOT NULL) AS mismatched_balances
              FROM inventory_ledger.inventory_balance b
              FULL JOIN detail_totals d
                ON d.tenant_id = b.tenant_id AND d.item_id = b.item_id
               AND d.location_id = b.location_id AND d.inventory_status_id = b.inventory_status_id
               AND d.ownership = b.ownership AND d.qty_class = b.qty_class
               AND d.lot_id IS NOT DISTINCT FROM b.lot_id
               AND d.serial_id IS NOT DISTINCT FROM b.serial_id
             WHERE COALESCE(b.tenant_id, d.tenant_id) = :tenant
               AND (
                    (b.id IS NULL AND COALESCE(d.detail_qty, 0) <> 0)
                 OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(d.detail_qty, 0))
               )
            """
        ),
        {"tenant": ctx.tenant_id},
    )
    mismatch_row = dict(mismatches.mappings().one())
    missing_balances = int(mismatch_row["missing_balances"] or 0)
    mismatched_balances = int(mismatch_row["mismatched_balances"] or 0)
    summary = await ctx.session.execute(
        text(
            """
            WITH key_onhand AS (
                -- B1/M4: qty_committed is projected on the ON_HAND aggregate row (lot/serial NULL)
                -- while on-hand stock may sit on lot/serial rows. Over-commit is a stock-KEY fact:
                -- compare aggregate committed with total ON_HAND across aggregate + lot + serial rows.
                SELECT item_id, location_id, inventory_status_id, ownership,
                       COALESCE(SUM(qty_on_hand), 0) AS key_qty_on_hand
                  FROM inventory_ledger.inventory_balance
                 WHERE tenant_id = :tenant AND qty_class = 'ON_HAND'
                 GROUP BY item_id, location_id, inventory_status_id, ownership
            )
            SELECT count(*) AS balances,
                   count(*) FILTER (WHERE b.qty_on_hand < 0) AS negative_balances,
                   -- M4 honesty: qty_available is a GENERATED column
                   -- (GREATEST(qty_on_hand - qty_committed, 0)), so comparing it to its own
                   -- generation expression is a schema-shape invariant (always 0 on a healthy DB);
                   -- it is kept only to detect a drifted column definition. It is NOT evidence that
                   -- over-commit is correct -- use over_committed_balances for that.
                   count(*) FILTER (WHERE b.qty_available IS DISTINCT FROM GREATEST(b.qty_on_hand - b.qty_committed, 0))
                       AS availability_mismatch,
                   count(*) FILTER (
                       WHERE b.qty_class = 'ON_HAND' AND b.lot_id IS NULL AND b.serial_id IS NULL
                         AND b.qty_committed > COALESCE(k.key_qty_on_hand, b.qty_on_hand)
                   ) AS over_committed_balances
              FROM inventory_ledger.inventory_balance b
              LEFT JOIN key_onhand k
                ON k.item_id = b.item_id AND k.location_id = b.location_id
               AND k.inventory_status_id = b.inventory_status_id AND k.ownership = b.ownership
             WHERE b.tenant_id = :tenant
            """
        ),
        {"tenant": ctx.tenant_id},
    )
    row = dict(summary.mappings().one())
    return {
        "balances": int(row["balances"]),
        "negative_balances": int(row["negative_balances"]),
        "availability_mismatch": int(row["availability_mismatch"]),
        # F3/W5: over-commit is a policy-allowed state when a backordered commitment exists
        # (COMPLETE commit mode); available is generated as GREATEST(on_hand - committed, 0), so
        # `on_hand <> committed + available` was a false positive. `over_committed_balances` now
        # counts stock KEYS whose aggregate qty_committed exceeds total ON_HAND (aggregate + lot +
        # serial rows) -- B1/M4. It is non-gating: over-commit with a backorder is legal.
        "over_committed_balances": int(row["over_committed_balances"]),
        "detail_balance_mismatch": missing_balances + mismatched_balances,
        "missing_balances": missing_balances,
        "mismatched_balances": mismatched_balances,
    }


async def ledger_partition_maintenance_job(ctx: JobContext) -> dict[str, Any]:
    """P4-4a: month-partition maintenance for costing + serial-history parents (0036 functions)."""
    return await _run_partition_maintenance(ctx, ("costing", "traceability"))


# =========================================================================== FS-05 costing =========
async def costing_reconcile_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.costing.service import CostingService

    service = CostingService(ctx.session, ctx.tenant_id)
    return await service.reconciliation(as_of=ctx.get("as_of"))


async def costing_recalculate_item_cost_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.costing.service import CostingService

    service = CostingService(ctx.session, ctx.tenant_id)
    item_id = ctx.get("item_id")
    if item_id:
        return await service.request_recalculation({**dict(ctx.payload), "item_id": str(item_id)})
    return await service.pending_recalculations()


# =========================================================================== FS-06 numbered ========
async def traceability_deferred_fks_validate_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.traceability_numbered.service import NumberedService

    return await NumberedService(ctx.session).deferred_fk_status()


async def traceability_expiry_scan_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.traceability_numbered.service import NumberedService

    horizons = ctx.get("horizons") or (30, 60, 90)
    warnings = await NumberedService(ctx.session).expiry_scan(
        ctx.tenant_id, horizons=tuple(int(value) for value in horizons)
    )
    return {"warnings": len(warnings), "items": warnings[:50]}


# =========================================================================== FS-07 counts ===========
async def counts_generate_cycle_counts_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.counts.service import CountsService

    service = CountsService(ctx.session, ctx.tenant_id)
    return await service.run_cycle_generation(run_date=_parse_date(ctx.get("run_date")))


async def counts_snapshot_refresh_job(ctx: JobContext) -> dict[str, Any]:
    count_id = ctx.get("count_id")
    if not count_id:
        return _skip("count snapshot refresh is document-scoped; pass count_id in the job payload")
    from app.modules.counts.service import CountsService

    service = CountsService(ctx.session, ctx.tenant_id)
    return await service.snapshot(str(count_id), revision=ctx.get("revision"))


async def counts_stale_cleanup_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.counts.service import CountsService

    service = CountsService(ctx.session, ctx.tenant_id)
    return await service.stale_cleanup(dry_run=bool(ctx.get("dry_run", False)))


# =========================================================================== FS-08 procurement ======
async def procurement_receipt_reconcile_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.procurement.service import ProcurementService

    service = ProcurementService(ctx.session, ctx.tenant_id)
    return await service.received_not_billed(
        limit=int(ctx.get("limit", 100)),
    )


async def procurement_match_run_job(ctx: JobContext) -> dict[str, Any]:
    bill_id = ctx.get("bill_id")
    if not bill_id:
        return _skip("three-way match runs per bill via the bills API; pass bill_id in the job payload")
    from app.modules.procurement.service import ProcurementService

    service = ProcurementService(ctx.session, ctx.tenant_id)
    return await service.match_bill(
        bill_id,
        override=bool(ctx.get("override", False)),
        override_reason=ctx.get("override_reason"),
        actor_id=ctx.actor_id,
        idempotency_key=str(ctx.get("idempotency_key")) if ctx.get("idempotency_key") else None,
    )


async def procurement_po_close_overdue_job(ctx: JobContext) -> dict[str, Any]:
    po_id = ctx.get("po_id")
    if not po_id:
        return _skip("overdue PO closure is document-scoped; pass po_id in the job payload")
    from app.modules.procurement.service import ProcurementService

    service = ProcurementService(ctx.session, ctx.tenant_id)
    return await service.close_purchase_order(po_id, actor_id=ctx.actor_id)


# =========================================================================== FS-10 planning =========
async def atp_rebuild_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.replenishment.service import PlanningService

    service = PlanningService(ctx.session, ctx.tenant_id)
    return await service.run_atp_job(as_of=_parse_date(ctx.get("as_of")))


async def planning_demand_calculate_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.replenishment.service import PlanningService

    return await PlanningService(ctx.session, ctx.tenant_id).run_demand_job(as_of=_parse_date(ctx.get("as_of")))


async def planning_supply_run_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.replenishment.service import PlanningService

    return await PlanningService(ctx.session, ctx.tenant_id).run_supply_job(as_of=_parse_date(ctx.get("as_of")))


async def planning_allocation_run_job(ctx: JobContext) -> dict[str, Any]:
    if not ctx.payload.get("run_id"):
        return _skip("allocation runs are queued documents; pass run_id in the job payload")
    from app.modules.replenishment.service import PlanningService

    return await PlanningService(ctx.session, ctx.tenant_id).execute_allocation_run(dict(ctx.payload))


async def replenishment_aim_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.replenishment.service import PlanningService

    return await PlanningService(ctx.session, ctx.tenant_id).run_aim_job(
        calculation_day=_parse_date(ctx.get("calculation_day"))
    )


async def replenishment_ordering_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.replenishment.service import PlanningService

    payload = {key: value for key, value in ctx.payload.items() if key not in {"job", "run_key"}}
    return await PlanningService(ctx.session, ctx.tenant_id).order_items(**payload)


async def replenishment_partition_maintenance_job(ctx: JobContext) -> dict[str, Any]:
    """P4-4a: month-partition maintenance for ``replenishment.demand_history`` (0043 function)."""
    return await _run_partition_maintenance(ctx, ("replenishment",))


# =========================================================================== FS-12 quality ==========
async def quality_trigger_counter_reset_job(ctx: JobContext) -> dict[str, Any]:
    trigger_id = ctx.get("trigger_id")
    sql = (
        "UPDATE quality.inspection_trigger SET evaluation_counter = 0, counter_reset_at = now(), "
        "updated_at = now(), version = version + 1 "
        "WHERE tenant_id = :tenant"
    )
    params: dict[str, Any] = {"tenant": ctx.tenant_id}
    if trigger_id:
        sql += " AND id = :trigger"
        params["trigger"] = str(trigger_id)
    result = await ctx.session.execute(text(sql + " RETURNING id::text AS id"), params)
    reset = [row[0] for row in result.all()]
    return {"triggers_reset": len(reset), "trigger_ids": reset[:100]}


async def quality_hold_reconcile_job(ctx: JobContext) -> dict[str, Any]:
    links = await ctx.session.execute(
        text(
            "SELECT link_type, count(*) AS count FROM platform.document_link "
            "WHERE tenant_id = :tenant AND from_type = 'quality.inspection' "
            "AND (link_type LIKE 'QUALITY_HOLD%' OR link_type LIKE 'QUALITY_RELEASE%') "
            "GROUP BY link_type"
        ),
        {"tenant": ctx.tenant_id},
    )
    applied = sum(int(row["count"]) for row in links.mappings() if str(row["link_type"]).startswith("QUALITY_HOLD"))
    released = sum(int(row["count"]) for row in links.mappings() if str(row["link_type"]).startswith("QUALITY_RELEASE"))
    postings = await ctx.session.scalar(
        text(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :tenant AND transaction_type = 'T-30' "
            "AND source_doc_type = 'quality.inspection'"
        ),
        {"tenant": ctx.tenant_id},
    )
    expected_postings = applied + released
    drift = int(postings or 0) - expected_postings
    return {
        "hold_links": applied,
        "release_links": released,
        "t30_postings": int(postings or 0),
        "unreleased_holds": max(applied - released, 0),
        "drift": drift,
        "consistent": drift == 0,
    }


async def quality_coa_auto_issue_job(ctx: JobContext) -> dict[str, Any]:
    setting = await _tenant_setting(ctx.session, ctx.tenant_id, "auto_coa")
    enabled = setting if isinstance(setting, bool) else str(setting).lower() in {"true", "1"}
    if not enabled:
        return _skip("quality.auto_coa is off for this tenant", setting="auto_coa")
    limit = int(ctx.get("limit", 50))
    result = await ctx.session.execute(
        text(
            """
            SELECT i.id::text AS id
              FROM quality.inspection i
             WHERE i.tenant_id = :tenant AND i.status = 'PASSED'
               AND NOT EXISTS (
                   SELECT 1 FROM quality.coa c
                    WHERE c.tenant_id = i.tenant_id AND c.inspection_id = i.id
               )
             ORDER BY i.completed_at NULLS LAST
             LIMIT :limit
            """
        ),
        {"tenant": ctx.tenant_id, "limit": limit},
    )
    inspection_ids = [row["id"] for row in result.mappings()]
    if not inspection_ids:
        return {"issued": 0, "inspection_ids": []}
    from app.modules.quality.service import QualityService

    service = QualityService(ctx.session)
    issued: list[str] = []
    errors: list[dict[str, str]] = []
    for inspection_id in inspection_ids:
        try:
            coa = await service.create_coa(tenant_id=ctx.tenant_id, values={"inspection_id": inspection_id})
            issued.append(str(coa["id"]))
        except Exception as exc:  # noqa: BLE001 - keep sweeping; report per-inspection failures
            errors.append({"inspection_id": inspection_id, "error": str(exc)})
    return {"issued": len(issued), "coa_ids": issued, "errors": errors[:20]}


# =========================================================================== FS-13 consigned ========
async def consigned_stock_guard_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.consigned.service import ConsignedService

    return await ConsignedService(ctx.session, ctx.tenant_id).validate_guards()


async def consigned_ownership_reconcile_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.consigned.service import ConsignedService

    return await ConsignedService(ctx.session, ctx.tenant_id).balances()


async def consigned_consumption_reconcile_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.consigned.service import ConsignedService

    return await ConsignedService(ctx.session, ctx.tenant_id).list_consumption(limit=int(ctx.get("limit", 100)))


async def consigned_agreement_expiry_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.consigned.service import ConsignedService

    service = ConsignedService(ctx.session, ctx.tenant_id)
    result = await service.list_agreements(status="ACTIVE", limit=int(ctx.get("limit", 500)))
    today = date.today()
    expired = []
    for row in result.get("items", []):
        end_date = _parse_date(row.get("end_date")) if isinstance(row, Mapping) else None
        if end_date is not None and end_date < today:
            expired.append({"agreement_id": row.get("id"), "end_date": end_date.isoformat()})
    return {"active_agreements": len(result.get("items", [])), "expired": len(expired), "agreements": expired}


# =========================================================================== FS-14 extensions =======
async def extensions_claims_reconcile_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.extensions.service import ExtensionService

    return await ExtensionService(ctx.session, ctx.tenant_id).list_claims(limit=int(ctx.get("limit", 100)))


async def extensions_upc_reconcile_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.extensions.service import ExtensionService

    return await ExtensionService(ctx.session, ctx.tenant_id).monitoring()


async def extensions_warranty_expiry_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.extensions.service import ExtensionService

    return await ExtensionService(ctx.session, ctx.tenant_id).monitoring()


async def extensions_upc_assign_job(ctx: JobContext) -> dict[str, Any]:
    data = ctx.get("data") or ctx.get("upc")
    if not isinstance(data, Mapping) or not data.get("item_id"):
        return _skip("UPC assignment is document-scoped; pass data.item_id in the job payload")
    from app.modules.extensions.service import ExtensionService

    return await ExtensionService(ctx.session, ctx.tenant_id).assign_upc(
        data, actor_id=ctx.actor_id, idempotency_key=ctx.get("idempotency_key")
    )


async def extensions_customer_part_import_job(ctx: JobContext) -> dict[str, Any]:
    rows = ctx.get("rows")
    if not rows:
        return _skip("customer-part imports are batch documents; pass rows in the job payload")
    from app.modules.extensions.service import ExtensionService

    return await ExtensionService(ctx.session, ctx.tenant_id).import_customer_parts(rows, actor_id=ctx.actor_id)


async def extensions_registration_import_job(ctx: JobContext) -> dict[str, Any]:
    rows = ctx.get("rows")
    if not rows:
        return _skip("registration imports are batch documents; pass rows in the job payload")
    from app.modules.extensions.service import ExtensionService

    return await ExtensionService(ctx.session, ctx.tenant_id).import_registrations(rows, actor_id=ctx.actor_id)


# =========================================================================== FS-15 reporting ======
async def reporting_refresh_views_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.reporting.refresh import refresh_materialized_views
    from app.modules.reporting.service import ReportingError

    refreshed = await refresh_materialized_views(ctx.session, concurrent=bool(ctx.get("concurrent", True)))
    # ``reporting.refresh_materialized_views`` returns a ``refreshed=false`` row for a view whose
    # REFRESH failed (e.g. lock timeout) instead of raising. Treat any such row as a real failure so
    # the dispatcher retries/marks FAILED and freshness degrades honestly rather than recording a
    # SUCCEEDED refresh that did not happen.
    failed = [str(row.get("view_name")) for row in refreshed if not row.get("refreshed")]
    if failed:
        raise ReportingError(
            "REPORT_REFRESH_FAILED",
            f"reporting refresh failed for view(s): {', '.join(failed)}",
            status_code=500,
            details={"views": refreshed, "failed_views": failed},
        )
    return {"refreshed": len(refreshed), "views": refreshed}


async def reporting_reconcile_readmodels_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.reporting.service import ReportService

    service = ReportService(ctx.session, tenant_id=ctx.tenant_id)
    catalogue = await service.catalogue()
    views = None
    if isinstance(catalogue, Mapping):
        views = catalogue.get("views") or catalogue.get("items")
    views = views or []
    stale: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for view in views:
        name = view.get("name") or view.get("view_name") if isinstance(view, Mapping) else view
        if not name:
            continue
        try:
            freshness = await service.get_freshness(str(name))
        except Exception as exc:  # noqa: BLE001 - per-view diagnostics; sweep continues
            errors.append({"view": str(name), "error": str(exc)})
            continue
        degraded = bool(isinstance(freshness, Mapping) and freshness.get("degraded"))
        if degraded:
            stale.append({"view": str(name), **{key: _jsonable(value) for key, value in freshness.items()}})
    return {"views_checked": len(views), "degraded": len(stale), "degraded_views": stale, "errors": errors[:20]}


# =========================================================================== implemented conversions
async def pricing_coupon_expire_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.pricing.service import PricingService

    service = PricingService(ctx.session)
    as_of = _parse_date(ctx.get("as_of")) or date.today()
    result = await service.repo.expire_coupons(tenant_id=ctx.tenant_id, as_of=as_of, actor_id=ctx.actor_id)
    return {"as_of": as_of.isoformat(), **{key: _jsonable(value) for key, value in result.items()}}


async def pricing_apply_effective_updates_job(ctx: JobContext) -> dict[str, Any]:
    from app.modules.pricing.service import PricingService

    service = PricingService(ctx.session)
    result = await service.repo.apply_due_updates(now=datetime.now(UTC))
    return {"applied": int(result.get("applied", 0)), "reverted": int(result.get("reverted", 0))}


async def costing_cogs_true_up_job(ctx: JobContext) -> dict[str, Any]:
    guard_job_posting("costing.cogs.true_up")
    from app.modules.costing.service import CostingService

    service = CostingService(ctx.session, ctx.tenant_id)
    listing = await service.list_cogs_adjustments(status="APPROVED")
    items = listing.get("items", [])
    posted: list[str] = []
    errors: list[dict[str, Any]] = []
    for row in items:
        try:
            document = await service.transition_cogs_adjustment(str(row["id"]), "post")
            posted.append(str(document["id"]))
        except Exception as exc:  # noqa: BLE001 - per-document isolation for the sweep
            errors.append({"adjustment_id": str(row.get("id")), "error": str(exc)[:300]})
    return {"approved": len(items), "posted": len(posted), "posted_ids": posted[:50], "errors": errors[:20]}


async def costing_landedcost_allocate_job(ctx: JobContext) -> dict[str, Any]:
    guard_job_posting("costing.landedcost.allocate")
    from app.modules.costing.service import CostingService

    service = CostingService(ctx.session, ctx.tenant_id)
    listing = await service.list_landed_costs(status="APPROVED")
    items = listing.get("items", [])
    posted: list[str] = []
    errors: list[dict[str, Any]] = []
    for row in items:
        try:
            document = await service.transition_landed_cost(str(row["id"]), "post")
            posted.append(str(document["id"]))
        except Exception as exc:  # noqa: BLE001 - per-document isolation for the sweep
            errors.append({"landed_cost_id": str(row.get("id")), "error": str(exc)[:300]})
    return {"approved": len(items), "allocated": len(posted), "landed_cost_ids": posted[:50], "errors": errors[:20]}


async def costing_standards_revalue_job(ctx: JobContext) -> dict[str, Any]:
    guard_job_posting("costing.standards.revalue")
    from app.modules.costing.service import CostingService

    service = CostingService(ctx.session, ctx.tenant_id)
    listing = await service.list_revaluations(status="APPROVED")
    items = listing.get("items", [])
    posted: list[str] = []
    errors: list[dict[str, Any]] = []
    for row in items:
        try:
            document = await service.transition_revaluation(str(row["id"]), "post")
            posted.append(str(document["id"]))
        except Exception as exc:  # noqa: BLE001 - per-document isolation for the sweep
            errors.append({"revaluation_id": str(row.get("id")), "error": str(exc)[:300]})
    return {"approved": len(items), "posted": len(posted), "revaluation_ids": posted[:50], "errors": errors[:20]}


async def quality_queue_expire_job(ctx: JobContext) -> dict[str, Any]:
    days = ctx.get("days")
    if days is None:
        row = await ctx.session.execute(
            text(
                "SELECT value FROM platform.tenant_setting "
                "WHERE tenant_id = :tenant AND namespace = 'inventory' AND key = 'quality.queue_expiry_days'"
            ),
            {"tenant": ctx.tenant_id},
        )
        raw = row.scalar_one_or_none()
        try:
            days = int(raw) if raw is not None else 30
        except (TypeError, ValueError):
            days = 30
    days = max(int(days), 1)
    limit = max(1, min(int(ctx.get("limit", 500)), 5000))
    result = await ctx.session.execute(
        text(
            """
            UPDATE quality.inspection
               SET status = 'CANCELLED', cancel_reason = 'queue expiry',
                   updated_at = now(), version = version + 1
             WHERE id IN (
                 SELECT id FROM quality.inspection
                  WHERE tenant_id = :tenant AND status IN ('PENDING', 'IN_PROGRESS')
                    AND created_at < now() - make_interval(days => :days)
                  ORDER BY created_at
                  LIMIT :limit
             )
            RETURNING id::text AS id
            """
        ),
        {"tenant": ctx.tenant_id, "days": days, "limit": limit},
    )
    expired = [row[0] for row in result.all()]
    return {"days": days, "expired": len(expired), "inspection_ids": expired[:100]}


async def quality_derived_field_recalc_job(ctx: JobContext) -> dict[str, Any]:
    import json

    from app.modules.quality.service import derive_result_summary

    config_row = await ctx.session.execute(
        text(
            "SELECT value FROM platform.tenant_setting "
            "WHERE tenant_id = :tenant AND namespace = 'inventory' AND key = 'quality.derived_fields'"
        ),
        {"tenant": ctx.tenant_id},
    )
    raw_config = config_row.scalar_one_or_none()
    derived_config = raw_config if isinstance(raw_config, list) else []
    limit = max(1, min(int(ctx.get("limit", 200)), 1000))
    inspections = await ctx.session.execute(
        text(
            "SELECT id::text AS id, result_summary FROM quality.inspection "
            "WHERE tenant_id = :tenant AND status IN ('PASSED', 'FAILED', 'WAIVED') "
            "ORDER BY completed_at DESC NULLS LAST LIMIT :limit"
        ),
        {"tenant": ctx.tenant_id, "limit": limit},
    )
    recalculated: list[str] = []
    unchanged = 0
    errors: list[dict[str, Any]] = []
    checked = 0
    for inspection in inspections.mappings():
        checked += 1
        try:
            rows = await ctx.session.execute(
                text(
                    "SELECT sequence, characteristic, quality_spec_line_id::text AS quality_spec_line_id, "
                    "measured_value_text, measured_value_number, is_pass "
                    "FROM quality.inspection_result WHERE tenant_id = :tenant AND inspection_id = :inspection "
                    "ORDER BY sequence"
                ),
                {"tenant": ctx.tenant_id, "inspection": inspection["id"]},
            )
            result_rows = [dict(row) for row in rows.mappings()]
            summary = derive_result_summary(result_rows, derived_config)
            previous = inspection["result_summary"] if isinstance(inspection["result_summary"], dict) else {}
            summary["notes"] = previous.get("notes")
            if previous and summary == previous:
                unchanged += 1
                continue
            await ctx.session.execute(
                text(
                    "UPDATE quality.inspection SET result_summary = CAST(:summary AS jsonb), "
                    "updated_at = now(), version = version + 1 WHERE tenant_id = :tenant AND id = :inspection"
                ),
                {"tenant": ctx.tenant_id, "inspection": inspection["id"], "summary": json.dumps(summary, default=str)},
            )
            recalculated.append(str(inspection["id"]))
        except Exception as exc:  # noqa: BLE001 - per-inspection isolation for the sweep
            errors.append({"inspection_id": str(inspection.get("id")), "error": str(exc)[:300]})
    return {
        "inspections": checked,
        "recalculated": len(recalculated),
        "inspection_ids": recalculated[:50],
        "unchanged": unchanged,
        "errors": errors[:20],
    }


async def quality_trigger_evaluate_job(ctx: JobContext) -> dict[str, Any]:
    """Backstop consumer: replay recent outbox events through active triggers (dedupe-safe)."""
    from app.modules.quality.service import QualityService

    event_map = {
        "inventory.receipt.posted": "ITEM_RECEIPT",
        "work_order.built": "WORK_ORDER_COMPLETION",
        "assembly.built": "WORK_ORDER_COMPLETION",
        "wip.completed": "WORK_ORDER_COMPLETION",
        "inventory.fulfilled": "FULFILLMENT",
        "inventory.adjusted": "ADJUSTMENT",
    }
    triggers = await ctx.session.execute(
        text(
            "SELECT id::text AS id, trigger_event FROM quality.inspection_trigger "
            "WHERE tenant_id = :tenant AND is_active ORDER BY priority"
        ),
        {"tenant": ctx.tenant_id},
    )
    by_event: dict[str, list[str]] = {}
    for trigger in triggers.mappings():
        by_event.setdefault(str(trigger["trigger_event"]), []).append(trigger["id"])
    if not by_event:
        return {"events": 0, "created": 0, "deduplicated": 0, "skipped": 0, "triggers": 0}
    limit = max(1, min(int(ctx.get("limit", 200)), 1000))
    placeholders = ", ".join(f"'{event}'" for event in event_map)
    events = await ctx.session.execute(
        text(
            f"SELECT id::text AS id, event_type, aggregate_id::text AS aggregate_id, payload "
            f"FROM platform.outbox_event WHERE tenant_id = :tenant AND event_type IN ({placeholders}) "
            f"ORDER BY occurred_at DESC LIMIT :limit"
        ),
        {"tenant": ctx.tenant_id, "limit": limit},
    )
    service = QualityService(ctx.session)
    created = deduplicated = skipped = 0
    errors: list[dict[str, Any]] = []
    event_count = 0
    for event in events.mappings():
        event_count += 1
        trigger_event = event_map[event["event_type"]]
        payload = event["payload"] if isinstance(event["payload"], Mapping) else {}
        item_id = payload.get("item_id")
        location_id = payload.get("location_id")
        if not item_id or not location_id:
            skipped += 1
            continue
        source_id = payload.get("transaction_id") or payload.get("inventory_transaction_id") or event["aggregate_id"]
        for trigger_id in by_event.get(trigger_event, []):
            try:
                outcome = await service.evaluate_trigger(
                    tenant_id=ctx.tenant_id,
                    trigger_id=trigger_id,
                    event={
                        "source_entity_type": trigger_event,
                        "source_entity_id": str(source_id),
                        "item_id": item_id,
                        "location_id": location_id,
                        "lot_id": payload.get("lot_id"),
                        "serial_id": payload.get("serial_id"),
                    },
                )
                if outcome.get("created"):
                    created += 1
                else:
                    deduplicated += 1
            except Exception as exc:  # noqa: BLE001 - per-trigger isolation for the backstop
                errors.append({"trigger_id": trigger_id, "event_id": event["id"], "error": str(exc)[:300]})
    return {
        "events": event_count,
        "triggers": sum(len(ids) for ids in by_event.values()),
        "created": created,
        "deduplicated": deduplicated,
        "skipped": skipped,
        "errors": errors[:20],
    }


async def ledger_import_process_job(ctx: JobContext) -> dict[str, Any]:
    guard_job_posting("ledger.import.process")
    from app.modules.inventory_ledger.facade import PostingPort

    port = PostingPort(ctx.session, ctx.tenant_id)
    documents = port.documents
    limit = max(1, min(int(ctx.get("limit", 20)), 200))
    processed: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for status in ("UPLOADED", "VALIDATED"):
        listing = await documents.list_documents("import_batch", status=status, limit=limit)
        for batch in listing.get("items", []):
            batch_id = str(batch["id"])
            try:
                if status == "UPLOADED":
                    validation = await documents.validate_import(batch_id)
                    if validation.get("status") != "VALIDATED":
                        continue
                posted = await documents.post_import(batch_id, idempotency_key=f"ledger-import-job:{batch_id}")
                processed.append({"batch_id": batch_id, "status": posted.get("status", "POSTED")})
            except Exception as exc:  # noqa: BLE001 - per-batch isolation for the sweep
                errors.append({"batch_id": batch_id, "error": str(exc)[:300]})
    return {"processed": len(processed), "batches": processed[:50], "errors": errors[:20]}


# =========================================================================== no-op documentation ==
def _noop(name: str, feature_set: str, reason: str, description: str) -> JobSpec:
    return JobSpec(
        name=name, handler=None, kind=JobKind.NOOP, description=description, feature_set=feature_set, noop_reason=reason
    )


def _sweep(name: str, feature_set: str, handler: Any, description: str) -> JobSpec:
    return JobSpec(name=name, handler=handler, kind=JobKind.SWEEP, description=description, feature_set=feature_set)


def _command(name: str, feature_set: str, handler: Any, payload_keys: tuple[str, ...], description: str) -> JobSpec:
    return JobSpec(
        name=name,
        handler=handler,
        kind=JobKind.COMMAND,
        description=description,
        feature_set=feature_set,
        payload_keys=payload_keys,
    )


JOB_SPECS: dict[str, JobSpec] = {
    spec.name: spec
    for spec in (
        # FS-00 platform core
        _noop(
            "platform.jobs.scheduler",
            "FS-00",
            "external scheduler (python -m app.workers.scheduler) consumes platform.job_run; "
            "the worker executes resolved names",
            "Scheduler tick (legacy no-op; cron dispatch owned by app.workers.scheduler)",
        ),
        _noop(
            "platform.outbox.relay",
            "FS-00",
            "dedicated relay loop owns polling (python -m app.core.outbox_relay)",
            "Outbox relay poll",
        ),
        _noop(
            "platform.retention.purge",
            "FS-00",
            "purge implementation deferred; retention_ledger_years is validated by platform admin",
            "Retention purge",
        ),
        _noop(
            "platform.sso.health.monitor",
            "FS-00",
            "SSO connection health is checked on demand by the auth context; no scheduled probe",
            "SSO health monitor",
        ),
        _sweep(
            "platform.partition.maintenance",
            "FS-00",
            platform_partition_maintenance_job,
            "Create future month partitions and move DEFAULT rows for platform.audit_event/outbox_event (requires owner DDL role)",
        ),
        # FS-01 item master
        _sweep(
            "item.reference.validate",
            "FS-01",
            item_reference_validate_job,
            "Ensure item master reference data (uoms/types) exists",
        ),
        _sweep(
            "item.inventory.defaults.repair",
            "FS-01",
            item_inventory_defaults_repair_job,
            "Detect items missing item_inventory defaults (repair via API)",
        ),
        # FS-02 pricing
        _sweep(
            "pricing.apply_effective_updates",
            "FS-02",
            pricing_apply_effective_updates_job,
            "Apply due price-update documents and revert expired ones (tenant-scoped)",
        ),
        _sweep(
            "pricing.coupon.expire",
            "FS-02",
            pricing_coupon_expire_job,
            "Expire active coupons past end_date and report redemption drift",
        ),
        _noop(
            "pricing.level_swap",
            "FS-02",
            "document-driven: executed as price-update documents by the pricing.apply_effective_updates sweep",
            "Price level swap",
        ),
        _noop(
            "pricing.mass_price_update",
            "FS-02",
            "document-driven: executed as price-update documents by the pricing.apply_effective_updates sweep",
            "Mass price update",
        ),
        _noop(
            "pricing.purchase_price_update",
            "FS-02",
            "document-driven: purchase-price writes arrive via the FS-01 item-master facade, not a cron sweep",
            "Purchase price update",
        ),
        _sweep(
            "pricing.recompute_dynamic_collections",
            "FS-02",
            pricing_recompute_dynamic_collections_job,
            "Recompute dynamic pricing collection membership",
        ),
        # FS-03 traceability registry
        _sweep(
            "traceability.bootstrap.sentinel",
            "FS-03",
            traceability_bootstrap_sentinel_job,
            "Ensure the tenant sentinel location/status bootstrap (idempotent)",
        ),
        _sweep(
            "traceability.deferred_fk.close",
            "FS-03",
            traceability_deferred_fk_close_job,
            "Verify FS-01 deferred references and emit the checked event",
        ),
        # FS-04 inventory ledger
        _noop(
            "ledger.commit_orders.schedule",
            "FS-04",
            "order/document-driven: commitments are scheduled by source documents, no cron input",
            "Schedule commit orders",
        ),
        _sweep(
            "ledger.import.process",
            "FS-04",
            ledger_import_process_job,
            "Validate/post UPLOADED and VALIDATED ledger import batches",
        ),
        _sweep(
            "ledger.partition.maintenance",
            "FS-04",
            ledger_partition_maintenance_job,
            "Create future month partitions and move DEFAULT rows for costing/traceability parents (requires owner DDL role)",
        ),
        _sweep(
            "ledger.reconcile_balances",
            "FS-04",
            ledger_reconcile_balances_job,
            "Read-only balance reconciliation (detail vs balance, negative/availability checks)",
        ),
        # FS-05 costing
        _sweep(
            "costing.cogs.true_up",
            "FS-05",
            costing_cogs_true_up_job,
            "Post APPROVED COGS true-up adjustments",
        ),
        _sweep(
            "costing.landedcost.allocate",
            "FS-05",
            costing_landedcost_allocate_job,
            "Post APPROVED landed costs (computes and records allocations)",
        ),
        _sweep(
            "costing.recalculate_item_cost",
            "FS-05",
            costing_recalculate_item_cost_job,
            "Report pending item-cost recalculations (payload item_id requests one)",
        ),
        _sweep("costing.reconcile", "FS-05", costing_reconcile_job, "Costing reconciliation report"),
        _noop(
            "costing.rollup.run",
            "FS-05",
            "payload-driven: a cost rollup needs an explicit cost_version/scope document, no sweep input",
            "Cost rollup run",
        ),
        _sweep(
            "costing.standards.revalue",
            "FS-05",
            costing_standards_revalue_job,
            "Post APPROVED standard-cost revaluation documents",
        ),
        # FS-06 numbered inventory
        _sweep(
            "traceability.deferred_fks.validate",
            "FS-06",
            traceability_deferred_fks_validate_job,
            "Validate deferred lot/serial FK closure and orphan counts",
        ),
        _sweep(
            "traceability.expiry.scan",
            "FS-06",
            traceability_expiry_scan_job,
            "Scan lot expiries within configured horizons and emit warnings",
        ),
        # FS-07 counts
        _sweep(
            "counts.generate_cycle_counts",
            "FS-07",
            counts_generate_cycle_counts_job,
            "Generate due cycle-count documents from active plans",
        ),
        _command(
            "counts.snapshot.refresh",
            "FS-07",
            counts_snapshot_refresh_job,
            ("count_id",),
            "Refresh the frozen snapshot of one count",
        ),
        _sweep(
            "counts.stale.cleanup",
            "FS-07",
            counts_stale_cleanup_job,
            "Clean up stale count documents (dry_run supported)",
        ),
        # FS-08 procurement
        _command(
            "procurement.match.run", "FS-08", procurement_match_run_job, ("bill_id",), "Run three-way match for a bill"
        ),
        _noop(
            "procurement.partition.maintenance",
            "FS-08",
            "no procurement table is partitioned; the six partitioned parents are covered by the ledger, platform and replenishment partition-maintenance jobs",
            "Procurement partition maintenance",
        ),
        _command(
            "procurement.po.close_overdue",
            "FS-08",
            procurement_po_close_overdue_job,
            ("po_id",),
            "Close an overdue purchase order",
        ),
        _sweep(
            "procurement.receipt.reconcile",
            "FS-08",
            procurement_receipt_reconcile_job,
            "Received-not-billed reconciliation report",
        ),
        # FS-10 planning
        _sweep("atp.rebuild", "FS-10", atp_rebuild_job, "Rebuild ATP projections"),
        _command(
            "planning.allocation.run",
            "FS-10",
            planning_allocation_run_job,
            ("run_id",),
            "Execute a queued allocation run",
        ),
        _sweep("planning.demand.calculate", "FS-10", planning_demand_calculate_job, "Run demand calculation"),
        _sweep("planning.supply.run", "FS-10", planning_supply_run_job, "Run supply planning"),
        _sweep("replenishment.aim", "FS-10", replenishment_aim_job, "Run AIM replenishment calculation"),
        _sweep(
            "replenishment.ordering", "FS-10", replenishment_ordering_job, "Order replenishment suggestions per rules"
        ),
        _sweep(
            "replenishment.partition.maintenance",
            "FS-10",
            replenishment_partition_maintenance_job,
            "Create future month partitions and move DEFAULT rows for replenishment.demand_history (requires owner DDL role)",
        ),
        # FS-12 quality
        _sweep(
            "quality.coa.auto_issue",
            "FS-12",
            quality_coa_auto_issue_job,
            "Auto-issue COAs for PASSED inspections when quality.auto_coa is on",
        ),
        _sweep(
            "quality.derived_field.recalc",
            "FS-12",
            quality_derived_field_recalc_job,
            "Recompute inspection result summaries/derived fields",
        ),
        _sweep(
            "quality.hold.reconcile", "FS-12", quality_hold_reconcile_job, "Read-only hold/T-30 drift reconciliation"
        ),
        _sweep(
            "quality.queue.expire",
            "FS-12",
            quality_queue_expire_job,
            "Cancel stale PENDING/IN_PROGRESS inspections (queue_expiry_days, default 30)",
        ),
        _sweep(
            "quality.trigger.counter_reset",
            "FS-12",
            quality_trigger_counter_reset_job,
            "Reset trigger evaluation counters (optionally one trigger)",
        ),
        _sweep(
            "quality.trigger.evaluate",
            "FS-12",
            quality_trigger_evaluate_job,
            "Backstop replay of recent outbox events through active triggers (dedupe-safe)",
        ),
        # FS-13 consigned inventory
        _sweep(
            "consigned.agreement.expiry",
            "FS-13",
            consigned_agreement_expiry_job,
            "Report expired active consignment agreements (read-only)",
        ),
        _sweep(
            "consigned.consumption.reconcile",
            "FS-13",
            consigned_consumption_reconcile_job,
            "Consignment consumption reconciliation report",
        ),
        _sweep(
            "consigned.ownership.reconcile",
            "FS-13",
            consigned_ownership_reconcile_job,
            "Consigned ownership balances report",
        ),
        _sweep("consigned.stock.guard", "FS-13", consigned_stock_guard_job, "Validate consigned stock guards"),
        # FS-14 extensions
        _sweep("extensions.claims.reconcile", "FS-14", extensions_claims_reconcile_job, "Claims reconciliation report"),
        _command(
            "extensions.customer_part.import.process",
            "FS-14",
            extensions_customer_part_import_job,
            ("rows",),
            "Process a customer-part import batch",
        ),
        _command(
            "extensions.registration.import.process",
            "FS-14",
            extensions_registration_import_job,
            ("rows",),
            "Process a warranty-registration import batch",
        ),
        _command("extensions.upc.assign", "FS-14", extensions_upc_assign_job, ("data",), "Assign a UPC to an item"),
        _sweep("extensions.upc.reconcile", "FS-14", extensions_upc_reconcile_job, "UPC assignment monitoring report"),
        _sweep(
            "extensions.warranty.expiry", "FS-14", extensions_warranty_expiry_job, "Warranty expiry monitoring report"
        ),
        # FS-15 reporting
        _sweep(
            "reporting.reconcile_readmodels",
            "FS-15",
            reporting_reconcile_readmodels_job,
            "Read-model freshness reconciliation report",
        ),
        _sweep("reporting.refresh_views", "FS-15", reporting_refresh_views_job, "Refresh FS-15 materialized views"),
    )
}
