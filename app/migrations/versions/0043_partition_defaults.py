"""0043_partition_defaults — Phase 4 / P4-4a: DEFAULT partitions + maintenance for all 6 parents.

The repository has **six** RANGE-partitioned parents. Migration ``0036_default_partitions`` covered
only the three Phase 2 core parents (``costing.cost_ledger_entry``, ``costing.cost_layer_consumption``,
``traceability.serial_number_history``). The other three had fixed month partitions and **no DEFAULT
partition and no maintenance function**, so out-of-window inserts hard-failed (measured: after
2027-02-28 for ``platform.audit_event``/``platform.outbox_event`` and after 2027-12-31 for
``replenishment.demand_history``).

This revision closes P4-4a (``inventory-data-model/phase4/partition-volume.md``):

A. DEFAULT partitions (preserve every existing month partition):
   * ``platform.audit_event_default`` (parent ``platform.audit_event``, key ``occurred_at``);
   * ``platform.outbox_event_default`` (parent ``platform.outbox_event``, key ``occurred_at``);
   * ``replenishment.demand_history_default`` (parent ``replenishment.demand_history``, key
     ``bucket_date``).

   Out-of-window inserts now land in DEFAULT instead of failing; C-16 still fails while DEFAULT
   holds rows, so stray rows are visible and maintenance moves them into month partitions.

B. Job-safe month-maintenance functions:
   * ``platform._ensure_month_partition(p_parent, p_default, p_partition, p_start, p_end, p_key,
     p_cast)`` — generalised one-month helper (advisory-locked by the wrappers, idempotent,
     ``CREATE TABLE ... PARTITION OF ... FOR VALUES FROM (...) TO (...)``; if a requested month has
     rows in DEFAULT it detaches DEFAULT, creates the month partition, copies the month rows through
     the parent, deletes them from DEFAULT and re-attaches DEFAULT). ``platform.audit_event`` and
     ``platform.outbox_event`` are append-only and PostgreSQL clones their ``BEFORE DELETE`` trigger
     onto partitions, so the internal DEFAULT→month row move temporarily disables USER triggers on
     the detached DEFAULT table (constraint/RI triggers are unaffected; the whole move runs in the
     caller's transaction and rolls back atomically on any error).
   * ``platform.ensure_month_partitions(p_from_month date, p_through_month date)`` — creates month
     partitions for ``platform.audit_event`` and ``platform.outbox_event``; returns the number of
     partitions created.
   * ``replenishment.ensure_month_partitions(p_from_month date, p_through_month date)`` — same for
     ``replenishment.demand_history`` (uses the platform helper).

   The ``0036`` ``costing.ensure_month_partitions`` / ``traceability.ensure_month_partitions``
   functions and all existing partitions are untouched. Defaults: current UTC month through +2 months
   (3 months inclusive) when called without arguments.

C. Seeded scheduler jobs (idempotent, system tenant):
   * ``platform.partition.maintenance`` — cron ``0 5 1 * *``, handler of the same name;
   * ``replenishment.partition.maintenance`` — cron ``0 6 1 * *``, handler of the same name.

   ``ledger.partition.maintenance`` (existing seed, ``0 3 1 * *``) now runs the costing/traceability
   functions via a real handler; ``procurement.partition.maintenance`` stays a documented no-op
   because no procurement table is partitioned. Dispatch of seeded crons remains external
   (``deployment/HEADLESS-READINESS.md``). The maintenance jobs issue DDL (create/attach/detach
   partitions) and therefore require a DB role owning the partitioned parents; the application role
   ``platform_app`` is not an owner.

Fresh rebuild: 0042 has no defaults/functions/jobs for the three uncovered parents; this revision
adds them. Guarded/idempotent upgrade (existing defaults/functions/jobs are detected and left in
place). Downgrade preflights the three DEFAULT partitions and **refuses before any DDL** if any holds
rows; when empty it drops only the new functions, the new DEFAULT partitions and the two new seeded
job rows. Month partitions created by maintenance (and their rows) are preserved, exactly like the
0036 downgrade.

Revision ID: 0043_partition_defaults
Revises: 0042_source_document_registry
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op

revision = "0043_partition_defaults"
down_revision = "0042_source_document_registry"
branch_labels = None
depends_on = None

SYSTEM_TENANT_ID = "00000000-0000-0000-0000-000000000000"

#: (parent, default partition child) added by this revision.
DEFAULT_PARTITIONS: tuple[tuple[str, str], ...] = (
    ("platform.audit_event", "platform.audit_event_default"),
    ("platform.outbox_event", "platform.outbox_event_default"),
    ("replenishment.demand_history", "replenishment.demand_history_default"),
)

PLATFORM_FUNCTIONS: tuple[str, ...] = (
    "platform.ensure_month_partitions(date, date)",
    "platform._ensure_month_partition(text, text, text, date, date, text, text)",
)
REPLENISHMENT_FUNCTIONS: tuple[str, ...] = (
    "replenishment.ensure_month_partitions(date, date)",
)

#: (name, queue, handler, cron, timeout_seconds) — same shape/pattern as 0003/0021 seeds.
JOB_SEEDS: tuple[tuple[str, str, str, str, int], ...] = (
    ("platform.partition.maintenance", "default", "platform.partition.maintenance", "0 5 1 * *", 1800),
    ("replenishment.partition.maintenance", "default", "replenishment.partition.maintenance", "0 6 1 * *", 1800),
)

#: Generic one-month helper. All names passed by the platform/replenishment wrappers are
#: schema-qualified literals; %I/%L quoting keeps the dynamic SQL safe.
_ENSURE_PARTITION_SQL = """
CREATE OR REPLACE FUNCTION platform._ensure_month_partition(
    p_parent text,
    p_default text,
    p_partition text,
    p_start date,
    p_end date,
    p_key text,
    p_cast text
) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE
    v_count bigint;
BEGIN
    IF to_regclass(p_partition) IS NOT NULL THEN
        RETURN false;
    END IF;
    IF to_regclass(p_default) IS NOT NULL THEN
        EXECUTE format(
            'SELECT count(*) FROM %s WHERE %I >= %L::%s AND %I < %L::%s',
            p_default, p_key, p_start, p_cast, p_key, p_end, p_cast
        ) INTO v_count;
        IF v_count > 0 THEN
            -- Move DEFAULT rows for the requested month into the new month partition in one
            -- transaction: detach DEFAULT (so the new range does not conflict), create the month
            -- partition, copy through the parent (routed into the new partition), remove the moved
            -- rows from the detached DEFAULT, re-attach DEFAULT.
            EXECUTE format('ALTER TABLE %s DETACH PARTITION %s', p_parent, p_default);
            EXECUTE format(
                'CREATE TABLE %s PARTITION OF %s FOR VALUES FROM (%L) TO (%L)',
                p_partition, p_parent, p_start, p_end
            );
            EXECUTE format(
                'INSERT INTO %s SELECT * FROM %s WHERE %I >= %L::%s AND %I < %L::%s',
                p_parent, p_default, p_key, p_start, p_cast, p_key, p_end, p_cast
            );
            -- Append-only parents clone a BEFORE DELETE trigger onto partitions; this delete is
            -- the internal row move, not a document mutation. Disable USER triggers on the detached
            -- DEFAULT only for this statement and re-enable immediately (transactional DDL).
            EXECUTE format('ALTER TABLE %s DISABLE TRIGGER USER', p_default);
            EXECUTE format(
                'DELETE FROM %s WHERE %I >= %L::%s AND %I < %L::%s',
                p_default, p_key, p_start, p_cast, p_key, p_end, p_cast
            );
            EXECUTE format('ALTER TABLE %s ENABLE TRIGGER USER', p_default);
            EXECUTE format('ALTER TABLE %s ATTACH PARTITION %s DEFAULT', p_parent, p_default);
            RETURN true;
        END IF;
    END IF;
    EXECUTE format(
        'CREATE TABLE %s PARTITION OF %s FOR VALUES FROM (%L) TO (%L)',
        p_partition, p_parent, p_start, p_end
    );
    RETURN true;
END $$;
"""

_PLATFORM_ENSURE_SQL = """
CREATE OR REPLACE FUNCTION platform.ensure_month_partitions(
    p_from_month date DEFAULT date_trunc('month', now())::date,
    p_through_month date DEFAULT NULL
) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    v_month date;
    v_through date;
    v_next date;
    v_name text;
    v_created integer := 0;
BEGIN
    IF p_from_month IS NULL THEN
        RAISE EXCEPTION 'p_from_month must not be NULL';
    END IF;
    v_month := date_trunc('month', p_from_month)::date;
    v_through := COALESCE(
        date_trunc('month', p_through_month)::date,
        (v_month + interval '2 months')::date
    );
    IF v_month > v_through THEN
        RAISE EXCEPTION 'ensure_month_partitions: from month % is after through month %', v_month, v_through;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('platform.ensure_month_partitions'));
    WHILE v_month <= v_through LOOP
        v_next := (v_month + interval '1 month')::date;
        v_name := 'platform.audit_event_' || to_char(v_month, 'YYYYMM');
        IF platform._ensure_month_partition(
            'platform.audit_event', 'platform.audit_event_default',
            v_name, v_month, v_next, 'occurred_at', 'timestamptz'
        ) THEN
            v_created := v_created + 1;
        END IF;
        v_name := 'platform.outbox_event_' || to_char(v_month, 'YYYYMM');
        IF platform._ensure_month_partition(
            'platform.outbox_event', 'platform.outbox_event_default',
            v_name, v_month, v_next, 'occurred_at', 'timestamptz'
        ) THEN
            v_created := v_created + 1;
        END IF;
        v_month := v_next;
    END LOOP;
    RETURN v_created;
END $$;
"""

_REPLENISHMENT_ENSURE_SQL = """
CREATE OR REPLACE FUNCTION replenishment.ensure_month_partitions(
    p_from_month date DEFAULT date_trunc('month', now())::date,
    p_through_month date DEFAULT NULL
) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    v_month date;
    v_through date;
    v_next date;
    v_name text;
    v_created integer := 0;
BEGIN
    IF p_from_month IS NULL THEN
        RAISE EXCEPTION 'p_from_month must not be NULL';
    END IF;
    v_month := date_trunc('month', p_from_month)::date;
    v_through := COALESCE(
        date_trunc('month', p_through_month)::date,
        (v_month + interval '2 months')::date
    );
    IF v_month > v_through THEN
        RAISE EXCEPTION 'ensure_month_partitions: from month % is after through month %', v_month, v_through;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('replenishment.ensure_month_partitions'));
    WHILE v_month <= v_through LOOP
        v_next := (v_month + interval '1 month')::date;
        v_name := 'replenishment.demand_history_' || to_char(v_month, 'YYYYMM');
        IF platform._ensure_month_partition(
            'replenishment.demand_history', 'replenishment.demand_history_default',
            v_name, v_month, v_next, 'bucket_date', 'date'
        ) THEN
            v_created := v_created + 1;
        END IF;
        v_month := v_next;
    END LOOP;
    RETURN v_created;
END $$;
"""


def _ensure_default_partitions() -> None:
    """Create the three DEFAULT partitions if absent; fail clearly on a conflicting object."""
    bind = op.get_bind()
    for parent, default_table in DEFAULT_PARTITIONS:
        schema, table = parent.split(".", 1)
        parents_of_defaults = bind.execute(
            sa.text(
                """
                SELECT cn.nspname || '.' || c.relname
                  FROM pg_inherits i
                  JOIN pg_class c ON c.oid = i.inhrelid
                  JOIN pg_namespace cn ON cn.oid = c.relnamespace
                  JOIN pg_class p ON p.oid = i.inhparent
                  JOIN pg_namespace pn ON pn.oid = p.relnamespace
                 WHERE pn.nspname = :schema AND p.relname = :table
                   AND pg_get_expr(c.relpartbound, c.oid) = 'DEFAULT'
                """
            ),
            {"schema": schema, "table": table},
        ).scalars().all()
        if default_table in parents_of_defaults:
            continue  # already applied (idempotent upgrade)
        if parents_of_defaults:
            raise RuntimeError(
                f"0043 upgrade preflight failed: {parent} already has DEFAULT partition(s) "
                f"{sorted(parents_of_defaults)}; expected {default_table}. No DDL was executed."
            )
        if bind.execute(sa.text("SELECT to_regclass(:name)"), {"name": default_table}).scalar_one() is not None:
            raise RuntimeError(
                f"0043 upgrade preflight failed: {default_table} exists but is not a DEFAULT partition "
                f"of {parent}. No DDL was executed."
            )
        op.execute(f"CREATE TABLE {default_table} PARTITION OF {parent} DEFAULT")


def _seed_jobs() -> None:
    for name, queue, handler, cron, timeout in JOB_SEEDS:
        job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"platform.jobs/{name}"))
        op.execute(
            f"""
            INSERT INTO platform.job_definition
                (id, tenant_id, name, queue, handler, cron_expr, timeout_seconds, max_attempts,
                 singleton, is_enabled, created_at, updated_at, version)
            VALUES
                ('{job_id}', '{SYSTEM_TENANT_ID}'::uuid, '{name}', '{queue}', '{handler}', '{cron}',
                 {timeout}, 3, true, true, now(), now(), 1)
            ON CONFLICT (tenant_id, name) DO NOTHING
            """
        )


def upgrade() -> None:
    _ensure_default_partitions()
    op.execute(_ENSURE_PARTITION_SQL)
    op.execute(_PLATFORM_ENSURE_SQL)
    op.execute(_REPLENISHMENT_ENSURE_SQL)
    _seed_jobs()


def downgrade() -> None:
    bind = op.get_bind()
    problems: list[str] = []
    for _parent, default_table in DEFAULT_PARTITIONS:
        if bind.execute(sa.text("SELECT to_regclass(:name)"), {"name": default_table}).scalar_one() is None:
            continue
        count = bind.execute(sa.text(f"SELECT count(*) FROM {default_table}")).scalar_one()
        if count:
            problems.append(f"  - {default_table}: {count} row(s)")
    if problems:
        raise RuntimeError(
            "P4-4a partition downgrade preflight failed (0043): DEFAULT partitions contain rows that "
            "would be lost if the default partitions were dropped. No DDL was executed and no rows were "
            "deleted.\n"
            + "\n".join(problems)
            + "\nMove these rows into month partitions (run the partition maintenance functions) or "
            "rebuild the disposable database fresh before downgrading, or stay at head."
        )

    for signature in (*REPLENISHMENT_FUNCTIONS, *PLATFORM_FUNCTIONS):
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    for _parent, default_table in DEFAULT_PARTITIONS:
        op.execute(f"DROP TABLE IF EXISTS {default_table}")
    for name, _queue, _handler, _cron, _timeout in JOB_SEEDS:
        op.execute(
            f"DELETE FROM platform.job_definition WHERE tenant_id = '{SYSTEM_TENANT_ID}'::uuid AND name = '{name}'"
        )
