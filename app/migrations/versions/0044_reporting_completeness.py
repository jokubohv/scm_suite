"""0044_reporting_completeness — D-13 reporting completeness: revenue source/views + scoped dimensions.

Adds the first reporting-owned base table and the two Revenue read models, and closes the scoped
dimension gaps on the existing read models:

A. ``reporting.revenue_transaction`` — external order-boundary revenue feed rows (tenant_id,
   transaction_number, line_number, transaction_date, item_id, location_id (required), quantity_sold
   > 0, sales_price >= 0, total_revenue >= 0, currency_code, external_ref, created_at/updated_at/
   version; unique ``(tenant_id, transaction_number, line_number)``; FKs to tenant/item/location;
   tenant RLS policy + system-tenant read policy; SELECT/INSERT/UPDATE/DELETE for ``platform_app``).
   The revenue feed endpoint (``PUT /api/v1/internal/order-boundary/revenue-transactions`` and the
   un-prefixed alias) replaces/upserts the tenant's rows atomically and refreshes V-12.

B. Read models (23 ``reporting.v_*`` views: 18 plain + 5 materialised, unchanged materialised set):

   * V-11 ``v_inventory_turnover_inputs`` (materialised) — gains ``location_id``/``location_code``
     (cost ledger line location, falling back to the cost-object location) and the line
     ``class_ref``/``department_ref``/``subsidiary_ref``; grain becomes item/location/class/dept/sub/
     month, so the unique index changes to include those columns (``NULLS NOT DISTINCT``).
   * V-12 ``v_inventory_profitability_inputs`` (materialised) — real ``revenue_base`` from
     ``reporting.revenue_transaction`` (full outer join with COGS per tenant/item/location/month),
     additive ``period_end``, ``gross_margin``, ``location_id``/``location_code``, line flat
     dimensions (only when unambiguous on the COGS side; NULL for revenue-only rows) and
     ``category_id``; unique index changes to the scoped grain (``NULLS NOT DISTINCT``).
   * V-15 ``v_purchase_history`` — gains ``location_id``/``location_code`` from PO ship-to location.
   * V-16 ``v_manufacturing_workbench`` (materialised) — gains ``location_id``/``location_code`` from
     the work order WIP location (fallback SQL updated too; unique index unchanged).
   * V-18 ``v_serial_history`` — gains ``location_id`` = ``COALESCE(to_location_id,
     from_location_id)`` (+ code) and line ``class_ref``/``department_ref``/``subsidiary_ref``; the
     from/to columns are kept.
   * V-22 ``v_revenue`` (plain, security_invoker) — item/location/month/currency aggregate:
     ``quantity_sold``, ``total_revenue``.
   * V-23 ``v_revenue_detail`` (plain, security_invoker) — one row per revenue transaction line:
     transaction_number, line_number, transaction_date, item, location, quantity_sold, sales_price,
     total_revenue, currency_code, external_ref.

   Changed/new views are dropped and recreated (a changed view cannot be replaced in place), then
   re-granted SELECT-only to ``platform_app``. V-11/V-12/V-16 are refreshed at the end of the
   migration so existing data is populated immediately.

C. Refresh privilege mechanism (SECURITY DEFINER, review 23 BLOCKER-1): production connects as a
   non-owner application role (``inventory_app``, member of ``platform_app``) which has only SELECT on
   reporting views and DML on ``reporting.revenue_transaction`` — it cannot REFRESH the
   migration-role-owned materialised views directly. This revision re-creates the 0030
   ``reporting.refresh_materialized_views(p_concurrent boolean)`` function (same TABLE return shape)
   as ``SECURITY DEFINER`` with a locked ``search_path = reporting, pg_catalog`` and adds
   ``reporting.refresh_profitability_inputs() RETURNS boolean`` (SECURITY DEFINER, non-concurrent
   V-12 refresh, raises on failure) for the revenue feed. Both are owned by the migration role,
   ``REVOKE ALL ... FROM PUBLIC`` and ``GRANT EXECUTE ... TO platform_app`` when the role exists.
   The feed calls the V-12 function and the refresh job calls the all-views function, so neither
   relies on the caller owning/refreshing the matviews.

D. Downgrade preflights ``reporting.revenue_transaction`` (refuses before any DDL when it holds rows,
   so revenue rows are never silently lost), then restores the 0043 definitions/indexes of
   V-11/V-12/V-15/V-16/V-18, drops V-22/V-23, restores the original 0030 SECURITY INVOKER refresh
   function, drops the new V-12 refresh function and drops ``reporting.revenue_transaction``. The 5
   materialised views remain the same set.

E. Append-only platform grants (review 23 addendum, pre-existing hardening): 0030 and
   ``deployment/deploy-app.sh`` grant ``platform_auth`` SELECT/INSERT/UPDATE/DELETE on ALL TABLES in
   schema platform, which includes the five append-only tables. 0044 revokes UPDATE/DELETE on
   ``platform.audit_event``, ``outbox_event``, ``finance_journal_intent``, ``approval_action`` and
   ``document_link`` from ``platform_auth`` when the role exists (SELECT/INSERT unchanged) and
   verifies the revoke; ``deploy-app.sh`` applies the same revoke after its existing-db blanket grant.
   Downgrade intentionally does not re-open the revoke (stricter and safe).

Revision ID: 0044_reporting_completeness
Revises: 0043_partition_defaults
"""

from __future__ import annotations

from alembic import op

from app.modules.reporting.views import VIEWS

VIEWS_BY_NAME = {spec.name: spec for spec in VIEWS}

revision = "0044_reporting_completeness"
down_revision = "0043_partition_defaults"
branch_labels = None
depends_on = None

SCHEMA = "reporting"
APP_ROLE = "platform_app"
SYSTEM_TENANT_ID = "00000000-0000-0000-0000-000000000000"

#: Views whose definitions change in this revision (dropped and recreated in place).
CHANGED_VIEWS: tuple[str, ...] = (
    "v_inventory_turnover_inputs",
    "v_inventory_profitability_inputs",
    "v_purchase_history",
    "v_manufacturing_workbench",
    "v_serial_history",
)
#: New plain views over ``reporting.revenue_transaction``.
NEW_VIEWS: tuple[str, ...] = ("v_revenue", "v_revenue_detail")
ALL_AFFECTED_VIEWS: tuple[str, ...] = CHANGED_VIEWS + NEW_VIEWS
MATERIALIZED_CHANGED: tuple[str, ...] = (
    "v_inventory_turnover_inputs", "v_inventory_profitability_inputs", "v_manufacturing_workbench",
)

#: The five reporting materialised views refreshed by the all-views refresh function (V-04/V-11/V-12/
#: V-16/V-21; unchanged set). ``refresh_profitability_inputs`` refreshes only V-12 for the feed.

#: Append-only platform tables that must never receive UPDATE/DELETE grants for runtime roles
#: (review 23 addendum: 0030/deploy-app.sh grant platform_auth UPDATE/DELETE on ALL platform tables).
APPEND_ONLY_PLATFORM_TABLES: tuple[str, ...] = (
    "audit_event",
    "outbox_event",
    "finance_journal_intent",
    "approval_action",
    "document_link",
)

REVOKE_PLATFORM_AUTH_APPEND_ONLY_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_auth') THEN
        EXECUTE 'REVOKE UPDATE, DELETE ON TABLE platform.audit_event, platform.outbox_event, platform.finance_journal_intent, platform.approval_action, platform.document_link FROM platform_auth';
    END IF;
END $$;
"""
MATERIALIZED_VIEWS: tuple[str, ...] = (
    "v_inventory_valuation_detail",
    "v_inventory_turnover_inputs",
    "v_inventory_profitability_inputs",
    "v_manufacturing_workbench",
    "v_available_to_build",
)

#: Unique indexes on the materialised views (CONCURRENTLY refresh requires them). V-11/V-12 grains
#: now include the scoped dimensions, so the old ``(tenant_id, item_id, period_start)`` index is
#: replaced; ``NULLS NOT DISTINCT`` keeps rows with NULL location/class keys unique for the refresh.
UNIQUE_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "v_inventory_turnover_inputs",
        "(tenant_id, item_id, period_start, location_id, class_ref, department_ref, subsidiary_ref) NULLS NOT DISTINCT",
    ),
    (
        "v_inventory_profitability_inputs",
        "(tenant_id, item_id, period_start, location_id, class_ref, department_ref, subsidiary_ref) NULLS NOT DISTINCT",
    ),
    ("v_manufacturing_workbench", "(tenant_id, work_order_id)"),
)

REVENUE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}.revenue_transaction (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    transaction_number text NOT NULL,
    line_number integer NOT NULL DEFAULT 1,
    transaction_date date NOT NULL,
    item_id uuid NOT NULL,
    location_id uuid NOT NULL,
    quantity_sold numeric(38,12) NOT NULL,
    sales_price numeric(38,12) NOT NULL DEFAULT 0,
    total_revenue numeric(38,12) NOT NULL,
    currency_code text NOT NULL DEFAULT 'USD',
    external_ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    version integer NOT NULL DEFAULT 1,
    CONSTRAINT pk_revenue_transaction PRIMARY KEY (id),
    CONSTRAINT uq_revenue_transaction_line UNIQUE (tenant_id, transaction_number, line_number),
    CONSTRAINT fk_revenue_transaction_tenant FOREIGN KEY (tenant_id) REFERENCES platform.tenant (id),
    CONSTRAINT fk_revenue_transaction_item FOREIGN KEY (tenant_id, item_id)
        REFERENCES item_master.item (tenant_id, id),
    CONSTRAINT fk_revenue_transaction_location FOREIGN KEY (tenant_id, location_id)
        REFERENCES traceability.location (tenant_id, id),
    CONSTRAINT ck_revenue_transaction_line_number CHECK (line_number >= 1),
    CONSTRAINT ck_revenue_transaction_qty_positive CHECK (quantity_sold > 0),
    CONSTRAINT ck_revenue_transaction_sales_price_nonneg CHECK (sales_price >= 0),
    CONSTRAINT ck_revenue_transaction_total_nonneg CHECK (total_revenue >= 0),
    CONSTRAINT ck_revenue_transaction_currency CHECK (currency_code ~ '^[A-Z]{{3}}$'),
    CONSTRAINT ck_revenue_transaction_version CHECK (version >= 1)
)
"""

REVENUE_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_revenue_transaction_item_date "
    "ON reporting.revenue_transaction (tenant_id, item_id, transaction_date)",
    "CREATE INDEX IF NOT EXISTS ix_revenue_transaction_location_date "
    "ON reporting.revenue_transaction (tenant_id, location_id, transaction_date)",
    "CREATE INDEX IF NOT EXISTS ix_revenue_transaction_date "
    "ON reporting.revenue_transaction (tenant_id, transaction_date)",
)

#: 0043 (pre-0044) definitions restored on downgrade; kept as a frozen snapshot so a downgrade does
#: not depend on the current ``app.modules.reporting.views`` module.
_OLD_V11_SQL = """
SELECT cle.tenant_id, ic.item_id, i.item_number, i.display_name AS item_name,
       date_trunc('month', cle.effective_date)::date AS period_start,
       (date_trunc('month', cle.effective_date) + interval '1 month - 1 day')::date AS period_end,
       SUM(CASE WHEN cle.value_delta < 0 THEN -cle.value_delta ELSE 0 END) AS cogs,
       SUM(cle.qty_delta) AS qty_delta,
       COUNT(*) AS entry_count
  FROM costing.cost_ledger_entry cle
  JOIN costing.item_cost ic ON ic.tenant_id = cle.tenant_id AND ic.id = cle.item_cost_id
  LEFT JOIN item_master.item i ON i.tenant_id = ic.tenant_id AND i.id = ic.item_id
 GROUP BY cle.tenant_id, ic.item_id, i.item_number, i.display_name,
          date_trunc('month', cle.effective_date)
"""

_OLD_V12_SQL = """
SELECT cle.tenant_id, ic.item_id, i.item_number, i.display_name AS item_name,
       date_trunc('month', cle.effective_date)::date AS period_start,
       0::numeric(38,12) AS revenue_base,
       SUM(CASE WHEN cle.value_delta < 0 THEN -cle.value_delta ELSE 0 END) AS cogs_base,
       SUM(cle.qty_delta) AS qty_delta
  FROM costing.cost_ledger_entry cle
  JOIN costing.item_cost ic ON ic.tenant_id = cle.tenant_id AND ic.id = cle.item_cost_id
  LEFT JOIN item_master.item i ON i.tenant_id = ic.tenant_id AND i.id = ic.item_id
 GROUP BY cle.tenant_id, ic.item_id, i.item_number, i.display_name,
          date_trunc('month', cle.effective_date)
"""

_OLD_V15_SQL = """
SELECT po.tenant_id, po.vendor_id, v.name AS vendor_name,
       pol.item_id, i.item_number, i.display_name AS item_name,
       po.id AS purchase_order_id, po.document_number, po.transaction_date,
       pol.qty_ordered,
       COALESCE(r.qty_received, 0) AS qty_received,
       COALESCE(b.qty_billed, 0) AS qty_billed,
       COALESCE(r.amount_received, 0) AS amount_received_base,
       COALESCE(b.amount_billed, 0) AS amount_billed_base,
       pol.unit_price, po.currency_code
  FROM procurement.purchase_order po
  JOIN procurement.purchase_order_line pol
    ON pol.tenant_id = po.tenant_id AND pol.purchase_order_id = po.id
  LEFT JOIN procurement.vendor v ON v.tenant_id = po.tenant_id AND v.id = po.vendor_id
  LEFT JOIN item_master.item i ON i.tenant_id = pol.tenant_id AND i.id = pol.item_id
  LEFT JOIN LATERAL (
      SELECT SUM(irl.qty_received) AS qty_received,
             SUM(irl.qty_received * irl.unit_cost * irl.exchange_rate) AS amount_received
        FROM procurement.item_receipt_line irl
        JOIN procurement.item_receipt ir
          ON ir.tenant_id = irl.tenant_id AND ir.id = irl.item_receipt_id
       WHERE irl.tenant_id = pol.tenant_id AND irl.purchase_order_line_id = pol.id
         AND ir.status = 'POSTED'
  ) r ON TRUE
  LEFT JOIN LATERAL (
      SELECT SUM(vbl.qty) AS qty_billed,
             SUM(vbl.amount * vb.exchange_rate) AS amount_billed
        FROM procurement.vendor_bill_line vbl
        JOIN procurement.vendor_bill vb
          ON vb.tenant_id = vbl.tenant_id AND vb.id = vbl.vendor_bill_id
       WHERE vbl.tenant_id = pol.tenant_id AND vbl.purchase_order_line_id = pol.id
         AND vb.status IN ('OPEN', 'PAID')
  ) b ON TRUE
"""

_OLD_V16_SQL = """
SELECT wo.tenant_id, wo.id AS work_order_id, wo.document_number,
       wo.assembly_item_id, ai.item_number AS assembly_item_number,
       ai.display_name AS assembly_item_name, wo.wo_type, wo.status,
       wo.qty_ordered, wo.qty_built, wo.qty_scrapped, wo.uom_id,
       wo.start_date, wo.end_date,
       COALESCE(short.shortage_qty, 0) AS shortage_qty,
       wb.wip_value, wb.qty_issued, wb.qty_completed
  FROM manufacturing.work_order wo
  LEFT JOIN item_master.item ai ON ai.tenant_id = wo.tenant_id AND ai.id = wo.assembly_item_id
  LEFT JOIN manufacturing.work_order_wip_balance wb
    ON wb.tenant_id = wo.tenant_id AND wb.work_order_id = wo.id
  LEFT JOIN LATERAL (
      SELECT SUM(GREATEST(woc.qty_required - woc.qty_issued, 0)) AS shortage_qty
        FROM manufacturing.work_order_component woc
        JOIN manufacturing.work_order_line wol
          ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id
       WHERE wol.tenant_id = wo.tenant_id AND wol.work_order_id = wo.id
  ) short ON TRUE
 WHERE wo.status IN ('PLANNED', 'FIRM_PLANNED', 'RELEASED', 'IN_PROCESS')
"""

_OLD_V18_SQL = """
SELECT h.tenant_id, h.id AS history_id, h.serial_id, sn.serial_number,
       sn.item_id, i.item_number, i.display_name AS item_name,
       h.inventory_transaction_id AS transaction_id, h.inventory_transaction_line_id AS line_id,
       h.event,
       h.from_location_id, fl.code AS from_location_code,
       h.from_bin_id, h.from_status_id,
       h.to_location_id, tl.code AS to_location_code,
       h.to_bin_id, h.to_status_id, h.ownership, h.occurred_at
  FROM traceability.serial_number_history h
  LEFT JOIN traceability.serial_number sn ON sn.tenant_id = h.tenant_id AND sn.id = h.serial_id
  LEFT JOIN item_master.item i ON i.tenant_id = sn.tenant_id AND i.id = sn.item_id
  LEFT JOIN traceability.location fl ON fl.tenant_id = h.tenant_id AND fl.id = h.from_location_id
  LEFT JOIN traceability.location tl ON tl.tenant_id = h.tenant_id AND tl.id = h.to_location_id
"""

OLD_DEFINITIONS: tuple[tuple[str, str, str], ...] = (
    ("v_inventory_turnover_inputs", "MATERIALIZED VIEW", _OLD_V11_SQL),
    ("v_inventory_profitability_inputs", "MATERIALIZED VIEW", _OLD_V12_SQL),
    ("v_purchase_history", "VIEW", _OLD_V15_SQL),
    ("v_manufacturing_workbench", "MATERIALIZED VIEW", _OLD_V16_SQL),
    ("v_serial_history", "VIEW", _OLD_V18_SQL),
)
OLD_UNIQUE_INDEXES: tuple[tuple[str, str], ...] = (
    ("v_inventory_turnover_inputs", "(tenant_id, item_id, period_start)"),
    ("v_inventory_profitability_inputs", "(tenant_id, item_id, period_start)"),
    ("v_manufacturing_workbench", "(tenant_id, work_order_id)"),
)

_MATERIALIZED_ARRAY = ", ".join(f"'{name}'" for name in MATERIALIZED_VIEWS)

#: SECURITY DEFINER all-views refresh (replaces the 0030 invoker function with the same signature and
#: TABLE return shape so the job/tests keep their per-view ``view_name, refreshed`` contract while
#: running with the migration-role owner privileges required by REFRESH MATERIALIZED VIEW).
REFRESH_ALL_SQL = f"""
CREATE OR REPLACE FUNCTION {SCHEMA}.refresh_materialized_views(p_concurrent boolean DEFAULT true)
RETURNS TABLE(view_name text, refreshed boolean)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = {SCHEMA}, pg_catalog
AS $$
DECLARE
    v text;
BEGIN
    FOREACH v IN ARRAY ARRAY[{_MATERIALIZED_ARRAY}] LOOP
        BEGIN
            IF p_concurrent THEN
                EXECUTE format('REFRESH MATERIALIZED VIEW CONCURRENTLY %I.%I', '{SCHEMA}', v);
            ELSE
                EXECUTE format('REFRESH MATERIALIZED VIEW %I.%I', '{SCHEMA}', v);
            END IF;
            view_name := v;
            refreshed := true;
            RETURN NEXT;
        EXCEPTION WHEN OTHERS THEN
            view_name := v;
            refreshed := false;
            RAISE WARNING 'reporting refresh failed for %: %', v, SQLERRM;
            RETURN NEXT;
        END;
    END LOOP;
END;
$$;
"""

#: SECURITY DEFINER V-12 refresh for the revenue feed: non-concurrent (runs inside the feed
#: transaction), raises on any error so the feed savepoint rolls back instead of claiming stale
#: profitability. Returns true on success.
REFRESH_PROFITABILITY_SQL = f"""
CREATE OR REPLACE FUNCTION {SCHEMA}.refresh_profitability_inputs()
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = {SCHEMA}, pg_catalog
AS $$
BEGIN
    REFRESH MATERIALIZED VIEW {SCHEMA}.v_inventory_profitability_inputs;
    RETURN true;
END;
$$;
"""

#: Original 0030 (pre-0044) SECURITY INVOKER all-views function restored on downgrade.
OLD_REFRESH_ALL_SQL = f"""
CREATE OR REPLACE FUNCTION {SCHEMA}.refresh_materialized_views(p_concurrent boolean DEFAULT true)
RETURNS TABLE(view_name text, refreshed boolean)
LANGUAGE plpgsql
AS $$
DECLARE
    v text;
BEGIN
    FOREACH v IN ARRAY ARRAY[{_MATERIALIZED_ARRAY}] LOOP
        BEGIN
            IF p_concurrent THEN
                EXECUTE format('REFRESH MATERIALIZED VIEW CONCURRENTLY %I.%I', '{SCHEMA}', v);
            ELSE
                EXECUTE format('REFRESH MATERIALIZED VIEW %I.%I', '{SCHEMA}', v);
            END IF;
            view_name := v;
            refreshed := true;
            RETURN NEXT;
        EXCEPTION WHEN OTHERS THEN
            view_name := v;
            refreshed := false;
            RAISE WARNING 'reporting refresh failed for %: %', v, SQLERRM;
            RETURN NEXT;
        END;
    END LOOP;
END;
$$;
"""


def _grant_select_views(names: tuple[str, ...]) -> None:
    """Grant SELECT on the listed reporting views to the application role when it exists."""
    quoted = ", ".join(f"{SCHEMA}.{name}" for name in names)
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                EXECUTE 'GRANT USAGE ON SCHEMA {SCHEMA} TO {APP_ROLE}';
                EXECUTE 'GRANT SELECT ON {quoted} TO {APP_ROLE}';
            END IF;
        END $$;
        """
    )


def _drop_view(name: str) -> None:
    spec = VIEWS_BY_NAME.get(name)
    materialized = spec.materialized if spec is not None else False
    kind = "MATERIALIZED VIEW" if materialized else "VIEW"
    op.execute(f"DROP {kind} IF EXISTS {SCHEMA}.{name}")


def _create_view(name: str) -> None:
    spec = VIEWS_BY_NAME[name]
    kind = "MATERIALIZED VIEW" if spec.materialized else "VIEW"
    options = "" if spec.materialized else " WITH (security_invoker=true)"
    op.execute(f"CREATE {kind} {SCHEMA}.{name}{options} AS {spec.sql}")


def _recreate_affected_views() -> None:
    for name in ALL_AFFECTED_VIEWS:
        _drop_view(name)
        _create_view(name)
    for name, keys in UNIQUE_INDEXES:
        op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS uq_reporting_{name} ON {SCHEMA}.{name} {keys}")
    _grant_select_views(ALL_AFFECTED_VIEWS)


def _create_revenue_table() -> None:
    op.execute(REVENUE_TABLE_SQL)
    for statement in REVENUE_INDEXES:
        op.execute(statement)
    op.execute(f"ALTER TABLE {SCHEMA}.revenue_transaction ENABLE ROW LEVEL SECURITY")
    setting = "current_setting('app.tenant_id', true)"
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {SCHEMA}.revenue_transaction")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {SCHEMA}.revenue_transaction "
        f"USING (tenant_id = {setting}::uuid) WITH CHECK (tenant_id = {setting}::uuid)"
    )
    op.execute(f"DROP POLICY IF EXISTS system_tenant_read ON {SCHEMA}.revenue_transaction")
    op.execute(
        f"CREATE POLICY system_tenant_read ON {SCHEMA}.revenue_transaction FOR SELECT "
        f"USING (tenant_id = '{SYSTEM_TENANT_ID}'::uuid)"
    )
    op.execute(f"REVOKE ALL ON TABLE {SCHEMA}.revenue_transaction FROM PUBLIC")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                EXECUTE 'GRANT USAGE ON SCHEMA {SCHEMA} TO {APP_ROLE}';
                EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON {SCHEMA}.revenue_transaction TO {APP_ROLE}';
                EXECUTE 'GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA} TO {APP_ROLE}';
            END IF;
        END $$;
        """
    )


def _refresh_recreated_materialized_views() -> None:
    for name in MATERIALIZED_CHANGED:
        op.execute(f"REFRESH MATERIALIZED VIEW {SCHEMA}.{name}")


def _install_refresh_functions() -> None:
    """Install the SECURITY DEFINER refresh functions owned by the migration role (BLOCKER-1 fix).

    Production connects as a non-owner application role (``inventory_app`` member of
    ``platform_app``) that has no ownership/MAINTAIN on the reporting matviews; both functions run
    with the migration-role owner privileges required by REFRESH MATERIALIZED VIEW and lock
    ``search_path`` to ``reporting, pg_catalog``. EXECUTE is granted to ``platform_app`` only.
    """
    op.execute(REFRESH_ALL_SQL)
    op.execute(REFRESH_PROFITABILITY_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {SCHEMA}.refresh_materialized_views(boolean) FROM PUBLIC")
    op.execute(f"REVOKE ALL ON FUNCTION {SCHEMA}.refresh_profitability_inputs() FROM PUBLIC")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                EXECUTE 'GRANT EXECUTE ON FUNCTION {SCHEMA}.refresh_materialized_views(boolean) TO {APP_ROLE}';
                EXECUTE 'GRANT EXECUTE ON FUNCTION {SCHEMA}.refresh_profitability_inputs() TO {APP_ROLE}';
            END IF;
        END $$;
        """
    )


def _restore_original_refresh_functions() -> None:
    """Downgrade: drop the new V-12 function and restore the 0030 SECURITY INVOKER refresh function."""
    op.execute(f"DROP FUNCTION IF EXISTS {SCHEMA}.refresh_profitability_inputs()")
    op.execute(f"DROP FUNCTION IF EXISTS {SCHEMA}.refresh_materialized_views(boolean)")
    op.execute(OLD_REFRESH_ALL_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {SCHEMA}.refresh_materialized_views(boolean) FROM PUBLIC")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                EXECUTE 'GRANT EXECUTE ON FUNCTION {SCHEMA}.refresh_materialized_views(boolean) TO {APP_ROLE}';
            END IF;
        END $$;
        """
    )


def _revoke_platform_auth_append_only() -> None:
    """Remove UPDATE/DELETE on append-only platform tables from ``platform_auth``.

    0030 and deployment/deploy-app.sh grant ``platform_auth`` blanket DML on ALL TABLES in the
    platform schema, including the five append-only tables; append-only rows must only be inserted
    (INSERT/SELECT stay granted). Idempotent; skipped when the role does not exist.
    """
    op.execute(REVOKE_PLATFORM_AUTH_APPEND_ONLY_SQL)


def _verify() -> None:
    op.execute(
        f"""
        DO $$
        DECLARE
            n_views integer;
            n_mat integer;
            bad_security integer;
            rls_on boolean;
            secdef_all boolean;
            secdef_v12 boolean;
            cfg_all text;
            cfg_v12 text;
        BEGIN
            SELECT count(*) INTO n_views
              FROM information_schema.views
             WHERE table_schema = '{SCHEMA}' AND table_name LIKE 'v\\_%' ESCAPE '\\';
            SELECT count(*) INTO n_mat
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = '{SCHEMA}' AND c.relkind = 'm' AND c.relname LIKE 'v\\_%' ESCAPE '\\';
            IF n_views + n_mat <> 23 THEN
                RAISE EXCEPTION '0044 gate: expected 23 reporting views, found % plain + % materialized', n_views, n_mat;
            END IF;
            IF n_mat <> 5 THEN
                RAISE EXCEPTION '0044 gate: expected 5 materialized reporting views, found %', n_mat;
            END IF;
            SELECT count(*) INTO bad_security
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = '{SCHEMA}' AND c.relkind = 'v'
               AND COALESCE((c.reloptions::text LIKE '%security_invoker=true%'), false) = false;
            IF bad_security > 0 THEN
                RAISE EXCEPTION '0044 gate: % plain reporting view(s) are not security_invoker', bad_security;
            END IF;
            SELECT c.relrowsecurity INTO rls_on
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = '{SCHEMA}' AND c.relname = 'revenue_transaction';
            IF rls_on IS DISTINCT FROM true THEN
                RAISE EXCEPTION '0044 gate: reporting.revenue_transaction does not have row level security enabled';
            END IF;
            SELECT p.prosecdef, COALESCE(array_to_string(p.proconfig, ';'), '')
              INTO secdef_all, cfg_all
              FROM pg_proc p
             WHERE p.oid = to_regprocedure('{SCHEMA}.refresh_materialized_views(boolean)');
            IF secdef_all IS DISTINCT FROM true THEN
                RAISE EXCEPTION '0044 gate: reporting.refresh_materialized_views(boolean) must be SECURITY DEFINER';
            END IF;
            IF cfg_all IS NULL OR cfg_all NOT LIKE '%search_path=%{SCHEMA}%pg_catalog%' THEN
                RAISE EXCEPTION '0044 gate: reporting.refresh_materialized_views(boolean) must lock search_path to {SCHEMA}, pg_catalog (got %)', cfg_all;
            END IF;
            SELECT p.prosecdef, COALESCE(array_to_string(p.proconfig, ';'), '')
              INTO secdef_v12, cfg_v12
              FROM pg_proc p
             WHERE p.oid = to_regprocedure('{SCHEMA}.refresh_profitability_inputs()');
            IF secdef_v12 IS DISTINCT FROM true THEN
                RAISE EXCEPTION '0044 gate: reporting.refresh_profitability_inputs() must be SECURITY DEFINER';
            END IF;
            IF cfg_v12 IS NULL OR cfg_v12 NOT LIKE '%search_path=%{SCHEMA}%pg_catalog%' THEN
                RAISE EXCEPTION '0044 gate: reporting.refresh_profitability_inputs() must lock search_path to {SCHEMA}, pg_catalog (got %)', cfg_v12;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                IF NOT has_function_privilege('{APP_ROLE}', '{SCHEMA}.refresh_materialized_views(boolean)', 'EXECUTE') THEN
                    RAISE EXCEPTION '0044 gate: {APP_ROLE} lacks EXECUTE on reporting.refresh_materialized_views(boolean)';
                END IF;
                IF NOT has_function_privilege('{APP_ROLE}', '{SCHEMA}.refresh_profitability_inputs()', 'EXECUTE') THEN
                    RAISE EXCEPTION '0044 gate: {APP_ROLE} lacks EXECUTE on reporting.refresh_profitability_inputs()';
                END IF;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_auth') THEN
                IF EXISTS (
                    SELECT 1
                      FROM unnest(ARRAY['audit_event', 'outbox_event', 'finance_journal_intent',
                                        'approval_action', 'document_link']) AS t(name)
                     WHERE has_table_privilege('platform_auth', 'platform.' || t.name, 'UPDATE')
                        OR has_table_privilege('platform_auth', 'platform.' || t.name, 'DELETE')
                ) THEN
                    RAISE EXCEPTION '0044 gate: platform_auth retains UPDATE/DELETE on append-only platform tables';
                END IF;
            END IF;
        END $$;
        """
    )


def upgrade() -> None:
    _create_revenue_table()
    _recreate_affected_views()
    _install_refresh_functions()
    _revoke_platform_auth_append_only()
    _refresh_recreated_materialized_views()
    _verify()


def downgrade() -> None:
    from sqlalchemy import text

    bind = op.get_bind()
    exists = bind.execute(
        text("SELECT to_regclass('reporting.revenue_transaction') IS NOT NULL")
    ).scalar_one()
    if exists:
        count = bind.execute(text("SELECT count(*) FROM reporting.revenue_transaction")).scalar_one()
        if count:
            raise RuntimeError(
                "0044 downgrade preflight failed: reporting.revenue_transaction contains "
                f"{count} revenue row(s) that would be lost if the table were dropped. No DDL was "
                "executed and no rows were deleted. Export/archive or delete the revenue feed rows "
                "(or rebuild the disposable database fresh) before downgrading, or stay at head."
            )

    # Drop the new revenue views first (they depend on reporting.revenue_transaction), then restore
    # the 0043 definitions of the changed views and their indexes.
    for name in NEW_VIEWS:
        op.execute(f"DROP VIEW IF EXISTS {SCHEMA}.{name}")
    for name, kind, sql in OLD_DEFINITIONS:
        options = "" if kind == "MATERIALIZED VIEW" else " WITH (security_invoker=true)"
        op.execute(f"DROP {kind} IF EXISTS {SCHEMA}.{name}")
        op.execute(f"CREATE {kind} {SCHEMA}.{name}{options} AS {sql}")
    for name, keys in OLD_UNIQUE_INDEXES:
        op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS uq_reporting_{name} ON {SCHEMA}.{name} {keys}")
    _grant_select_views(CHANGED_VIEWS)
    for name in MATERIALIZED_CHANGED:
        op.execute(f"REFRESH MATERIALIZED VIEW {SCHEMA}.{name}")
    _restore_original_refresh_functions()
    op.execute(f"DROP TABLE IF EXISTS {SCHEMA}.revenue_transaction")
