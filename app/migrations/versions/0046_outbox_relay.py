"""0046_outbox_relay — append-only-safe outbox relay path (FO1) + global deps metrics.

Production defect (SWARM-20261230 ``internal/OUTBOX-RELAY-DEFECT.md``): the outbox relay ran as
the non-owner RLS app login and could not claim/mark rows (no UPDATE grant, unconditional
``reject_mutation`` trigger, no tenant context). This revision keeps ``platform.outbox_event``
strictly append-only for every direct write and adds the narrow, audited relay path:

A. **Outbox-specific append-only guard** — ``platform.enforce_outbox_event_append_only()``
   (SECURITY INVOKER, pinned ``search_path = pg_catalog, platform, pg_temp``) replaces
   ``platform.reject_mutation()`` **only** on ``trg_outbox_event_append_only``. DELETE is always
   rejected. UPDATE is permitted only when ALL of the following hold:

   * ``CURRENT_USER`` is the owner of ``platform.outbox_event`` (the migration role; the
     function's own owner). The app roles (``platform_app`` / ``platform_auth``) are not members
     of that owner role; a caller that merely sets a GUC or ``SET ROLE platform_auth`` is rejected.
   * the transaction-local GUC ``app.outbox_relay_mark`` is ``'on'`` — set only inside the
     SECURITY DEFINER mark functions below (and reset to ``''`` afterwards).
   * every business/content column is byte-for-byte unchanged; ``published_at`` may only move from
     NULL to non-NULL (never reset/overwritten); ``attempts`` must advance by exactly one.

   The shared ``platform.reject_mutation()`` is untouched for ``audit_event``,
   ``finance_journal_intent``, ``approval_action`` and ``document_link``.

B. **SECURITY DEFINER relay functions** owned by the migration role, pinned search_path
   (``pg_catalog, platform, pg_temp``), schema-qualified references, no dynamic SQL, no arbitrary
   tenant/SQL arguments, ``REVOKE ALL ... FROM PUBLIC`` and ``GRANT EXECUTE`` to ``platform_app``
   (the app login is a member; the migration owner keeps owner privileges):

   * ``platform.claim_outbox_batch(p_limit integer DEFAULT 100, p_max_attempts integer DEFAULT 5)``
     — returns the oldest unpublished rows with ``attempts < p_max_attempts`` across ALL tenants
     (the owner bypasses RLS; ``FORCE ROW LEVEL SECURITY`` stays off) and locks them with
     ``FOR UPDATE SKIP LOCKED`` until transaction end. Poison rows (``attempts >= max``) are
     skipped so they never block healthy events.
   * ``platform.mark_outbox_published(p_id uuid, p_occurred_at timestamptz)`` — sets
     ``published_at = now()``, increments ``attempts`` by one and clears ``last_error`` for one
     still-unpublished row (matched by PK ``(id, occurred_at)``); returns whether a row changed.
   * ``platform.mark_outbox_failed(p_id uuid, p_occurred_at timestamptz, p_error text)`` —
     increments ``attempts`` and stores a bounded ``last_error`` for one still-unpublished row;
     ``published_at`` stays NULL.

C. **Global deps metrics helper** —
   ``platform.deps_metrics(p_max_attempts integer DEFAULT 5)`` (SECURITY DEFINER, STABLE,
   pinned search_path) returns one aggregate row (global outbox depth/oldest age/failed count,
   jobs queued/running/oldest pending, latest job_run start/finish timestamp) for
   ``GET /internal/deps``. It exposes only aggregate counts/timestamps (no tenant-identifying
   rows) to the ``platform.internal`` service surface; the API route keeps its existing auth and
   response shape (keys are additive: ``outbox.failed`` and ``metrics_scope``).

D. **Guarded downgrade** — refuses before any DDL when rows are in-flight or poisoned
   (``published_at IS NULL AND (attempts > 0 OR last_error IS NOT NULL)``), because downgrading
   removes the only supported relay path and would strand those deliveries. Otherwise drops the
   new functions, restores ``trg_outbox_event_append_only`` to ``platform.reject_mutation()`` and
   drops the outbox guard function. Existing rows and partitions are never modified or dropped;
   the pre-0046 catalog for the outbox trigger/functions/grants is restored exactly.

Revision ID: 0046_outbox_relay
Revises: 0045_defaults_approval_rounds
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0046_outbox_relay"
down_revision = "0045_defaults_approval_rounds"
branch_labels = None
depends_on = None

APP_ROLE = "platform_app"
APPEND_ONLY_OTHER_TABLES: tuple[str, ...] = (
    "audit_event",
    "finance_journal_intent",
    "approval_action",
    "document_link",
)
RELAY_FUNCTIONS: tuple[str, ...] = (
    "claim_outbox_batch(integer,integer)",
    "mark_outbox_published(uuid,timestamp with time zone)",
    "mark_outbox_failed(uuid,timestamp with time zone,text)",
)
DEPS_FUNCTION = "deps_metrics(integer)"
GUARD_FUNCTION = "enforce_outbox_event_append_only()"
ALL_FUNCTIONS: tuple[str, ...] = (*RELAY_FUNCTIONS, DEPS_FUNCTION)
MAX_ATTEMPTS_DEFAULT = 5

#: Trigger guard: outbox-specific, SECURITY INVOKER, pinned search_path. Direct UPDATE/DELETE is
#: always rejected; only the SECURITY DEFINER mark functions (running as the table owner with the
#: transaction-local ``app.outbox_relay_mark`` marker) may advance the three progress columns.
OUTBOX_GUARD_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION platform.enforce_outbox_event_append_only()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, platform, pg_temp
AS $$
DECLARE
    v_owner name;
    v_mark text;
BEGIN
    IF TG_OP = 'DELETE' OR TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'append-only table %: % is not permitted', TG_TABLE_NAME, TG_OP
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Only the migration/owner role (which owns the SECURITY DEFINER mark functions) may pass,
    -- and only while a mark function has set the transaction-local marker. The app login, a
    -- SET ROLE platform_auth caller and an app role spoofing app.outbox_relay_mark='on' all fail
    -- the CURRENT_USER check (they are not members of the table owner).
    SELECT pg_catalog.pg_get_userbyid(c.relowner)
      INTO v_owner
      FROM pg_catalog.pg_class c
      JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'platform' AND c.relname = 'outbox_event';
    v_mark := pg_catalog.current_setting('app.outbox_relay_mark', true);
    IF v_owner IS NULL
       OR v_owner IS DISTINCT FROM CURRENT_USER
       OR COALESCE(v_mark, '') <> 'on' THEN
        RAISE EXCEPTION 'append-only table %: % is not permitted', TG_TABLE_NAME, TG_OP
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Content columns are immutable even on the relay path.
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.event_id IS DISTINCT FROM OLD.event_id
       OR NEW.aggregate_type IS DISTINCT FROM OLD.aggregate_type
       OR NEW.aggregate_id IS DISTINCT FROM OLD.aggregate_id
       OR NEW.aggregate_version IS DISTINCT FROM OLD.aggregate_version
       OR NEW.event_type IS DISTINCT FROM OLD.event_type
       OR NEW.event_version IS DISTINCT FROM OLD.event_version
       OR NEW.payload IS DISTINCT FROM OLD.payload
       OR NEW.occurred_at IS DISTINCT FROM OLD.occurred_at
       OR NEW.correlation_id IS DISTINCT FROM OLD.correlation_id
       OR NEW.causation_id IS DISTINCT FROM OLD.causation_id THEN
        RAISE EXCEPTION 'append-only table %: immutable columns cannot be updated', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Delivery progress is monotonic: published_at may only be set once (NULL -> value) and
    -- attempts must advance by exactly one per relay mark (no reset, no bulk rewrite).
    IF OLD.published_at IS NOT NULL AND NEW.published_at IS DISTINCT FROM OLD.published_at THEN
        RAISE EXCEPTION 'append-only table %: published_at cannot be changed once set', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF NEW.attempts <> OLD.attempts + 1 THEN
        RAISE EXCEPTION 'append-only table %: attempts may only advance by one per relay mark', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END $$;
"""

#: Cross-tenant claim: owner bypasses RLS (FORCE RLS stays off); rows are locked until tx end.
CLAIM_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION platform.claim_outbox_batch(
    p_limit integer DEFAULT 100,
    p_max_attempts integer DEFAULT {MAX_ATTEMPTS_DEFAULT}
)
RETURNS TABLE (
    id uuid,
    tenant_id uuid,
    event_id uuid,
    aggregate_type text,
    aggregate_id uuid,
    aggregate_version bigint,
    event_type text,
    event_version text,
    payload jsonb,
    occurred_at timestamptz,
    correlation_id uuid,
    causation_id uuid,
    published_at timestamptz,
    attempts integer,
    last_error text
)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, platform, pg_temp
AS $$
    SELECT e.id,
           e.tenant_id,
           e.event_id,
           e.aggregate_type,
           e.aggregate_id,
           e.aggregate_version,
           e.event_type,
           e.event_version,
           e.payload,
           e.occurred_at,
           e.correlation_id,
           e.causation_id,
           e.published_at,
           e.attempts,
           e.last_error
      FROM platform.outbox_event AS e
     WHERE e.published_at IS NULL
       AND e.attempts < GREATEST(COALESCE(p_max_attempts, {MAX_ATTEMPTS_DEFAULT}), 1)
     ORDER BY e.occurred_at, e.id
     LIMIT LEAST(GREATEST(COALESCE(p_limit, 100), 1), 1000)
       FOR UPDATE SKIP LOCKED
$$;
"""

MARK_PUBLISHED_SQL = """
CREATE OR REPLACE FUNCTION platform.mark_outbox_published(
    p_id uuid,
    p_occurred_at timestamptz
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, platform, pg_temp
AS $$
DECLARE
    v_updated integer;
BEGIN
    IF p_id IS NULL OR p_occurred_at IS NULL THEN
        RAISE EXCEPTION 'mark_outbox_published requires event id and occurred_at'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    PERFORM pg_catalog.set_config('app.outbox_relay_mark', 'on', true);
    UPDATE platform.outbox_event
       SET published_at = pg_catalog.now(),
           attempts = attempts + 1,
           last_error = NULL
     WHERE id = p_id
       AND occurred_at = p_occurred_at
       AND published_at IS NULL;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    PERFORM pg_catalog.set_config('app.outbox_relay_mark', '', true);
    RETURN v_updated > 0;
END $$;
"""

MARK_FAILED_SQL = """
CREATE OR REPLACE FUNCTION platform.mark_outbox_failed(
    p_id uuid,
    p_occurred_at timestamptz,
    p_error text
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, platform, pg_temp
AS $$
DECLARE
    v_updated integer;
BEGIN
    IF p_id IS NULL OR p_occurred_at IS NULL THEN
        RAISE EXCEPTION 'mark_outbox_failed requires event id and occurred_at'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    PERFORM pg_catalog.set_config('app.outbox_relay_mark', 'on', true);
    UPDATE platform.outbox_event
       SET attempts = attempts + 1,
           last_error = pg_catalog.left(COALESCE(p_error, ''), 1000)
     WHERE id = p_id
       AND occurred_at = p_occurred_at
       AND published_at IS NULL;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    PERFORM pg_catalog.set_config('app.outbox_relay_mark', '', true);
    RETURN v_updated > 0;
END $$;
"""

DEPS_METRICS_SQL = f"""
CREATE OR REPLACE FUNCTION platform.deps_metrics(
    p_max_attempts integer DEFAULT {MAX_ATTEMPTS_DEFAULT}
)
RETURNS TABLE (
    outbox_depth bigint,
    outbox_oldest_age_s double precision,
    outbox_failed bigint,
    jobs_queued bigint,
    jobs_running bigint,
    jobs_oldest_pending_s double precision,
    scheduler_last_tick timestamptz
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, platform, pg_temp
AS $$
    WITH limits AS (
        SELECT GREATEST(COALESCE(p_max_attempts, {MAX_ATTEMPTS_DEFAULT}), 1) AS max_attempts
    ),
    outbox AS (
        SELECT count(*) AS depth,
               EXTRACT(EPOCH FROM (pg_catalog.now() - min(e.occurred_at)))::double precision AS oldest_age_s,
               count(*) FILTER (WHERE e.attempts >= (SELECT max_attempts FROM limits)) AS failed
          FROM platform.outbox_event AS e
         WHERE e.published_at IS NULL
    ),
    jobs AS (
        SELECT count(*) FILTER (WHERE j.status = 'QUEUED') AS queued,
               count(*) FILTER (WHERE j.status = 'RUNNING') AS running,
               EXTRACT(EPOCH FROM (pg_catalog.now() - min(j.created_at) FILTER (WHERE j.status = 'QUEUED')))::double precision AS oldest_pending_s,
               max(GREATEST(COALESCE(j.started_at, '-infinity'::timestamptz),
                            COALESCE(j.finished_at, '-infinity'::timestamptz))) AS last_tick
          FROM platform.job_run AS j
    )
    SELECT o.depth,
           o.oldest_age_s,
           o.failed,
           j.queued,
           j.running,
           j.oldest_pending_s,
           NULLIF(j.last_tick, '-infinity'::timestamptz)
      FROM outbox AS o
     CROSS JOIN jobs AS j
$$;
"""

#: Original 0003 trigger (restored on downgrade): strict reject_mutation for all UPDATE/DELETE.
RESTORE_TRIGGER_DROP_SQL = "DROP TRIGGER IF EXISTS trg_outbox_event_append_only ON platform.outbox_event"
RESTORE_TRIGGER_CREATE_SQL = """
CREATE TRIGGER trg_outbox_event_append_only
    BEFORE UPDATE OR DELETE ON platform.outbox_event
    FOR EACH ROW EXECUTE FUNCTION platform.reject_mutation()
"""


def _grant_execute() -> None:
    """REVOKE PUBLIC and grant EXECUTE on the relay/deps functions to the app role when present."""
    signatures = [f"platform.{name}" for name in ALL_FUNCTIONS] + [f"platform.{GUARD_FUNCTION}"]
    for signature in signatures:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                EXECUTE 'GRANT EXECUTE ON FUNCTION platform.claim_outbox_batch(integer, integer) TO {APP_ROLE}';
                EXECUTE 'GRANT EXECUTE ON FUNCTION platform.mark_outbox_published(uuid, timestamptz) TO {APP_ROLE}';
                EXECUTE 'GRANT EXECUTE ON FUNCTION platform.mark_outbox_failed(uuid, timestamptz, text) TO {APP_ROLE}';
                EXECUTE 'GRANT EXECUTE ON FUNCTION platform.deps_metrics(integer) TO {APP_ROLE}';
            END IF;
        END $$;
        """
    )


def _verify() -> None:
    """Catalog gate: security properties, trigger wiring, grants and RLS invariants."""
    functions = ", ".join(f"'{name}'" for name in ALL_FUNCTIONS)
    other_tables = ", ".join(f"'{name}'" for name in APPEND_ONLY_OTHER_TABLES)
    op.execute(
        f"""
        DO $$
        DECLARE
            v_owner oid;
            v_owner_name name;
            v_bad integer;
            v_row record;
            v_trigger record;
            v_rls boolean;
            v_force boolean;
            v_policies integer;
        BEGIN
            SELECT c.relowner, pg_catalog.pg_get_userbyid(c.relowner), c.relrowsecurity,
                   c.relforcerowsecurity
              INTO v_owner, v_owner_name, v_rls, v_force
              FROM pg_catalog.pg_class c
              JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'platform' AND c.relname = 'outbox_event';
            IF v_owner IS NULL THEN
                RAISE EXCEPTION '0046 gate: platform.outbox_event not found';
            END IF;
            IF v_rls IS DISTINCT FROM true OR v_force IS DISTINCT FROM false THEN
                RAISE EXCEPTION '0046 gate: outbox_event must have RLS enabled without FORCE (rls=%, force=%)',
                    v_rls, v_force;
            END IF;
            SELECT count(*) INTO v_policies
              FROM pg_catalog.pg_policies
             WHERE schemaname = 'platform' AND tablename = 'outbox_event';
            IF v_policies < 2 THEN
                RAISE EXCEPTION '0046 gate: outbox_event RLS policies missing (found %)', v_policies;
            END IF;

            -- Every SECURITY DEFINER function must be owned by the outbox table owner, pinned to a
            -- safe search_path, and not executable by PUBLIC. App roles must not be able to SET
            -- ROLE to the owner (otherwise the trigger CURRENT_USER guard would be spoofable).
            FOR v_row IN
                SELECT p.oid, p.proname,
                       pg_catalog.pg_get_userbyid(p.proowner) AS owner_name,
                       p.proowner,
                       p.prosecdef,
                       COALESCE(array_to_string(p.proconfig, ';'), '') AS config,
                       EXISTS (
                           SELECT 1 FROM pg_catalog.aclexplode(p.proacl) AS acl
                            WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
                       ) AS public_execute
                  FROM pg_catalog.pg_proc p
                 WHERE p.oid IN (SELECT to_regprocedure('platform.' || f) FROM unnest(ARRAY[{functions}]) AS f)
            LOOP
                IF v_row.proname IS NULL THEN
                    RAISE EXCEPTION '0046 gate: relay/deps function missing';
                END IF;
                IF v_row.prosecdef IS DISTINCT FROM true THEN
                    RAISE EXCEPTION '0046 gate: platform.% must be SECURITY DEFINER', v_row.proname;
                END IF;
                IF v_row.proowner <> v_owner THEN
                    RAISE EXCEPTION '0046 gate: platform.% owner % differs from outbox_event owner %',
                        v_row.proname, v_row.owner_name, v_owner_name;
                END IF;
                IF v_row.config NOT LIKE '%search_path=pg_catalog, platform, pg_temp%' THEN
                    RAISE EXCEPTION '0046 gate: platform.% must pin search_path (got %)',
                        v_row.proname, v_row.config;
                END IF;
                IF v_row.public_execute THEN
                    RAISE EXCEPTION '0046 gate: platform.% is executable by PUBLIC', v_row.proname;
                END IF;
            END LOOP;
            SELECT count(*) INTO v_bad
              FROM pg_catalog.pg_proc p
             WHERE p.oid IN (SELECT to_regprocedure('platform.' || f) FROM unnest(ARRAY[{functions}]) AS f);
            IF v_bad <> {len(ALL_FUNCTIONS)} THEN
                RAISE EXCEPTION '0046 gate: expected {len(ALL_FUNCTIONS)} relay/deps functions, found %', v_bad;
            END IF;

            -- Trigger guard: SECURITY INVOKER, pinned search_path, no PUBLIC execute, pinned to the
            -- outbox-specific function; the other append-only tables keep reject_mutation().
            SELECT p.prosecdef, COALESCE(array_to_string(p.proconfig, ';'), '') AS config
              INTO v_row
              FROM pg_catalog.pg_proc p
             WHERE p.oid = to_regprocedure('platform.{GUARD_FUNCTION}');
            IF NOT FOUND THEN
                RAISE EXCEPTION '0046 gate: platform.{GUARD_FUNCTION} missing';
            END IF;
            IF v_row.prosecdef IS DISTINCT FROM false THEN
                RAISE EXCEPTION '0046 gate: platform.{GUARD_FUNCTION} must be SECURITY INVOKER';
            END IF;
            IF v_row.config NOT LIKE '%search_path=pg_catalog, platform, pg_temp%' THEN
                RAISE EXCEPTION '0046 gate: platform.{GUARD_FUNCTION} must pin search_path (got %)', v_row.config;
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.pg_proc p,
                       LATERAL pg_catalog.aclexplode(p.proacl) AS acl
                 WHERE p.oid = to_regprocedure('platform.{GUARD_FUNCTION}')
                   AND acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
            ) THEN
                RAISE EXCEPTION '0046 gate: platform.{GUARD_FUNCTION} is executable by PUBLIC';
            END IF;

            SELECT t.tgfoid, t.tgtype
              INTO v_trigger
              FROM pg_catalog.pg_trigger t
             WHERE t.tgrelid = 'platform.outbox_event'::regclass
               AND t.tgname = 'trg_outbox_event_append_only'
               AND NOT t.tgisinternal;
            IF NOT FOUND THEN
                RAISE EXCEPTION '0046 gate: trg_outbox_event_append_only missing on platform.outbox_event';
            END IF;
            IF v_trigger.tgfoid <> to_regprocedure('platform.{GUARD_FUNCTION}') THEN
                RAISE EXCEPTION '0046 gate: trg_outbox_event_append_only does not call platform.{GUARD_FUNCTION}';
            END IF;
            IF (v_trigger.tgtype & 27) <> 27 THEN
                RAISE EXCEPTION '0046 gate: trg_outbox_event_append_only must be BEFORE ROW UPDATE OR DELETE (tgtype=%)',
                    v_trigger.tgtype;
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.pg_trigger t
                  JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
                  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = 'platform'
                   AND c.relname IN ({other_tables})
                   AND t.tgname = 'trg_' || c.relname || '_append_only'
                   AND t.tgfoid <> to_regprocedure('platform.reject_mutation()')
            ) THEN
                RAISE EXCEPTION '0046 gate: non-outbox append-only trigger no longer calls platform.reject_mutation()';
            END IF;

            -- Runtime roles (app login + inherited service roles) must never be able to SET ROLE
            -- to the table/migration owner: that would defeat the trigger CURRENT_USER guard.
            -- They must not hold UPDATE/DELETE on outbox_event, and only platform_app (plus the
            -- owner and members of platform_app such as the app login) may EXECUTE the definer
            -- functions. Roles that do not exist are skipped (plain dev DB / partial bootstrap).
            FOR v_row IN
                SELECT r.rolname
                  FROM pg_catalog.pg_roles r
                 WHERE r.rolname IN ('{APP_ROLE}', 'platform_auth', 'finance_adapter', 'inventory_app')
            LOOP
                IF pg_has_role(v_row.rolname, v_owner, 'MEMBER') THEN
                    RAISE EXCEPTION '0046 gate: runtime role % is a member of the outbox owner %',
                        v_row.rolname, v_owner_name;
                END IF;
                IF has_table_privilege(v_row.rolname, 'platform.outbox_event', 'UPDATE')
                   OR has_table_privilege(v_row.rolname, 'platform.outbox_event', 'DELETE') THEN
                    RAISE EXCEPTION '0046 gate: runtime role % must not hold UPDATE/DELETE on platform.outbox_event',
                        v_row.rolname;
                END IF;
                IF v_row.rolname <> '{APP_ROLE}'
                   AND NOT pg_has_role(v_row.rolname, '{APP_ROLE}', 'MEMBER')
                   AND (has_function_privilege(v_row.rolname, 'platform.claim_outbox_batch(integer, integer)', 'EXECUTE')
                        OR has_function_privilege(v_row.rolname, 'platform.mark_outbox_published(uuid, timestamptz)', 'EXECUTE')
                        OR has_function_privilege(v_row.rolname, 'platform.mark_outbox_failed(uuid, timestamptz, text)', 'EXECUTE')
                        OR has_function_privilege(v_row.rolname, 'platform.deps_metrics(integer)', 'EXECUTE')) THEN
                    RAISE EXCEPTION '0046 gate: runtime role % unexpectedly holds EXECUTE on relay/deps functions',
                        v_row.rolname;
                END IF;
            END LOOP;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                IF NOT has_function_privilege('{APP_ROLE}', 'platform.claim_outbox_batch(integer, integer)', 'EXECUTE')
                   OR NOT has_function_privilege('{APP_ROLE}', 'platform.mark_outbox_published(uuid, timestamptz)', 'EXECUTE')
                   OR NOT has_function_privilege('{APP_ROLE}', 'platform.mark_outbox_failed(uuid, timestamptz, text)', 'EXECUTE')
                   OR NOT has_function_privilege('{APP_ROLE}', 'platform.deps_metrics(integer)', 'EXECUTE') THEN
                    RAISE EXCEPTION '0046 gate: {APP_ROLE} lacks EXECUTE on one or more relay/deps functions';
                END IF;
            END IF;
        END $$;
        """
    )


def upgrade() -> None:
    op.execute(OUTBOX_GUARD_FUNCTION_SQL)
    op.execute(CLAIM_FUNCTION_SQL)
    op.execute(MARK_PUBLISHED_SQL)
    op.execute(MARK_FAILED_SQL)
    op.execute(DEPS_METRICS_SQL)
    # One statement per op.execute: asyncpg cannot prepare multi-statement strings.
    op.execute("DROP TRIGGER IF EXISTS trg_outbox_event_append_only ON platform.outbox_event")
    op.execute(
        "CREATE TRIGGER trg_outbox_event_append_only "
        "BEFORE UPDATE OR DELETE ON platform.outbox_event "
        "FOR EACH ROW EXECUTE FUNCTION platform.enforce_outbox_event_append_only()"
    )
    _grant_execute()
    _verify()


def downgrade() -> None:
    bind = op.get_bind()
    # Guard: never downgrade inside a relay-marked transaction (the tx-local marker means a
    # SECURITY DEFINER mark call is in progress in this session).
    mark = bind.execute(text("SELECT current_setting('app.outbox_relay_mark', true)")).scalar_one()
    if (mark or "") == "on":
        raise RuntimeError(
            "0046 outbox-relay downgrade preflight failed: app.outbox_relay_mark='on' is set in "
            "this session (relay mark in progress). No DDL was executed."
        )
    # Guard: rows with recorded delivery attempts that are still unpublished (in-flight or poisoned)
    # cannot be retried after this revision is removed; refuse before any DDL so nothing is stranded.
    stranded = 0
    if bind.execute(text("SELECT to_regclass('platform.outbox_event') IS NOT NULL")).scalar_one():
        stranded = int(
            bind.execute(
                text(
                    "SELECT count(*) FROM platform.outbox_event "
                    "WHERE published_at IS NULL AND (attempts > 0 OR last_error IS NOT NULL)"
                )
            ).scalar_one()
        )
    if stranded:
        raise RuntimeError(
            "0046 outbox-relay downgrade preflight failed: platform.outbox_event contains "
            f"{stranded} unpublished row(s) with recorded delivery attempts (in-flight or poisoned). "
            "Downgrading removes the relay claim/mark path and would strand them. No DDL was "
            "executed and no rows were changed. Let the relay finish them (or archive/clean the "
            "disposable database) before downgrading, or stay at head."
        )

    # Restore the original strict append-only trigger first (so the table is protected even if a
    # later statement fails; DDL is transactional, so a failure rolls the whole downgrade back).
    op.execute(RESTORE_TRIGGER_DROP_SQL)
    op.execute(RESTORE_TRIGGER_CREATE_SQL)
    for signature in ALL_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS platform.{signature}")
    op.execute(f"DROP FUNCTION IF EXISTS platform.{GUARD_FUNCTION}")
    # Post-verify: the pre-0046 catalog must be restored exactly (functions/grant objects gone,
    # trigger back on reject_mutation, no relay GUC left set in this transaction).
    op.execute(
        f"""
        DO $$
        DECLARE
            f text;
            v_tgfoid oid;
            v_mark text;
        BEGIN
            FOREACH f IN ARRAY ARRAY[{", ".join(f"'{name}'" for name in (*ALL_FUNCTIONS, GUARD_FUNCTION))}] LOOP
                IF to_regprocedure('platform.' || f) IS NOT NULL THEN
                    RAISE EXCEPTION '0046 downgrade gate: platform.% still exists', f;
                END IF;
            END LOOP;
            SELECT t.tgfoid INTO v_tgfoid
              FROM pg_catalog.pg_trigger t
             WHERE t.tgrelid = 'platform.outbox_event'::regclass
               AND t.tgname = 'trg_outbox_event_append_only'
               AND NOT t.tgisinternal;
            IF v_tgfoid IS NULL OR v_tgfoid <> to_regprocedure('platform.reject_mutation()') THEN
                RAISE EXCEPTION '0046 downgrade gate: trg_outbox_event_append_only not restored to platform.reject_mutation()';
            END IF;
            IF to_regprocedure('platform.reject_mutation()') IS NULL THEN
                RAISE EXCEPTION '0046 downgrade gate: platform.reject_mutation() is missing';
            END IF;
            v_mark := pg_catalog.current_setting('app.outbox_relay_mark', true);
            IF COALESCE(v_mark, '') = 'on' THEN
                RAISE EXCEPTION '0046 downgrade gate: app.outbox_relay_mark is still set';
            END IF;
        END $$;
        """
    )
