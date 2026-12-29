"""0036_default_partitions — default partitions + job-safe month-partition maintenance (Phase 2 step 5).

The three partitioned parents (``costing.cost_ledger_entry`` on ``effective_date``,
``costing.cost_layer_consumption`` on ``created_at``, ``traceability.serial_number_history`` on
``occurred_at``) had only fixed monthly partitions (costing 2026-01..2027-12; serial history 6
months from migration time). Rows outside those windows were rejected, so traffic after the window
would fail. This revision adds:

* one ``DEFAULT`` partition per parent (``cost_ledger_entry_default``,
  ``cost_layer_consumption_default``, ``serial_number_history_default``) so out-of-window rows are
  never rejected; and
* job-safe maintenance functions to create future month partitions:

  - ``costing.ensure_month_partitions(p_from_month date DEFAULT current month,
    p_through_month date DEFAULT p_from_month + 2 months)`` — creates month partitions for both
    costing parents; returns the number of partitions created (0 if all existed).
  - ``traceability.ensure_month_partitions(...)`` — same for ``serial_number_history``.

  Both take a transaction-scoped advisory lock (``pg_advisory_xact_lock``), are idempotent
  (``CREATE TABLE IF NOT EXISTS`` / existence checks), and are safe to run from a scheduled job or
  by ``tools/ensure_partitions.py``. When a requested month already has rows in the DEFAULT
  partition, the helper moves them into the new month partition in the same transaction
  (DETACH default -> create partition -> INSERT rows through the parent -> DELETE from default ->
  ATTACH default) instead of failing or losing data.

Bounds convention: existing monthly partitions are ``FOR VALUES FROM ('YYYY-MM-01') TO
('YYYY-MM-01')`` (next month); timestamptz parents interpret the dates at UTC in these databases,
matching 0011/0013. No ledger table is partitioned here (D-01 defers ledger partitioning).

Downgrade preflights the three default partitions and **refuses before any DDL** if any contains
rows (dropping the default partition would lose them); it never deletes documents. When empty, it
drops the maintenance functions and the default partitions and restores the pre-0036 shape.

Revision ID: 0036_default_partitions
Revises: 0035_fields_fks_identity
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036_default_partitions"
down_revision = "0035_fields_fks_identity"
branch_labels = None
depends_on = None

DEFAULT_PARTITIONS: tuple[tuple[str, str], ...] = (
    ("costing.cost_ledger_entry", "costing.cost_ledger_entry_default"),
    ("costing.cost_layer_consumption", "costing.cost_layer_consumption_default"),
    ("traceability.serial_number_history", "traceability.serial_number_history_default"),
)

COSTING_FUNCTIONS: tuple[str, ...] = (
    "costing.ensure_month_partitions(date, date)",
    "costing._ensure_month_partition(text, text, text, date, date, text, text)",
)
TRACEABILITY_FUNCTIONS: tuple[str, ...] = (
    "traceability.ensure_month_partitions(date, date)",
    "traceability._ensure_month_partition(text, text, text, date, date, text, text)",
)

_ENSURE_PARTITION_TEMPLATE = """
CREATE OR REPLACE FUNCTION {schema}._ensure_month_partition(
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
            EXECUTE format('ALTER TABLE %s DETACH PARTITION %s', p_parent, p_default);
            EXECUTE format(
                'CREATE TABLE %s PARTITION OF %s FOR VALUES FROM (%L) TO (%L)',
                p_partition, p_parent, p_start, p_end
            );
            EXECUTE format(
                'INSERT INTO %s SELECT * FROM %s WHERE %I >= %L::%s AND %I < %L::%s',
                p_parent, p_default, p_key, p_start, p_cast, p_key, p_end, p_cast
            );
            EXECUTE format(
                'DELETE FROM %s WHERE %I >= %L::%s AND %I < %L::%s',
                p_default, p_key, p_start, p_cast, p_key, p_end, p_cast
            );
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


def _ensure_function_sql(schema: str, extra_parents: str, lock_key: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION {schema}.ensure_month_partitions(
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
    PERFORM pg_advisory_xact_lock(hashtext('{lock_key}'));
    WHILE v_month <= v_through LOOP
        v_next := (v_month + interval '1 month')::date;
{extra_parents}        v_month := v_next;
    END LOOP;
    RETURN v_created;
END $$;
"""


_COSTING_BODY = """        v_name := 'costing.cost_ledger_entry_' || to_char(v_month, 'YYYYMM');
        IF costing._ensure_month_partition(
            'costing.cost_ledger_entry', 'costing.cost_ledger_entry_default',
            v_name, v_month, v_next, 'effective_date', 'date'
        ) THEN
            v_created := v_created + 1;
        END IF;
        v_name := 'costing.cost_layer_consumption_' || to_char(v_month, 'YYYYMM');
        IF costing._ensure_month_partition(
            'costing.cost_layer_consumption', 'costing.cost_layer_consumption_default',
            v_name, v_month, v_next, 'created_at', 'timestamptz'
        ) THEN
            v_created := v_created + 1;
        END IF;
"""

_TRACEABILITY_BODY = """        v_name := 'traceability.serial_number_history_' || to_char(v_month, 'YYYYMM');
        IF traceability._ensure_month_partition(
            'traceability.serial_number_history', 'traceability.serial_number_history_default',
            v_name, v_month, v_next, 'occurred_at', 'timestamptz'
        ) THEN
            v_created := v_created + 1;
        END IF;
"""


def upgrade() -> None:
    for parent, default_table in DEFAULT_PARTITIONS:
        op.execute(f"CREATE TABLE IF NOT EXISTS {default_table} PARTITION OF {parent} DEFAULT")
    op.execute(_ENSURE_PARTITION_TEMPLATE.format(schema="costing"))
    op.execute(_ENSURE_PARTITION_TEMPLATE.format(schema="traceability"))
    op.execute(_ensure_function_sql("costing", _COSTING_BODY, "costing.ensure_month_partitions"))
    op.execute(_ensure_function_sql("traceability", _TRACEABILITY_BODY, "traceability.ensure_month_partitions"))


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
            "Phase 2 partition downgrade preflight failed (0036): DEFAULT partitions contain rows that "
            "would be lost if the default partitions were dropped. No DDL was executed and no rows were "
            "deleted.\n"
            + "\n".join(problems)
            + "\nMove these rows into month partitions (or rebuild the disposable database fresh) "
            "before downgrading, or stay at head."
        )

    for signature in (*COSTING_FUNCTIONS, *TRACEABILITY_FUNCTIONS):
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    for _parent, default_table in DEFAULT_PARTITIONS:
        op.execute(f"DROP TABLE IF EXISTS {default_table}")
