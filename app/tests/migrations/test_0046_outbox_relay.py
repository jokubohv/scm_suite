"""Tests for migration 0046_outbox_relay — append-only-safe outbox relay path (FO1).

Covers:
* static chain/wiring (revision id, down_revision, reviewable SQL constants);
* fresh upgrade to 0046 on a production-like database (platform_app/platform_auth/finance_adapter +
  non-superuser app login created BEFORE migrations): catalog/security invariants — outbox-specific
  SECURITY INVOKER trigger guard, shared reject_mutation untouched for the other append-only tables,
  SECURITY DEFINER claim/mark/deps functions owned by the migration role with pinned search_path,
  REVOKE PUBLIC / GRANT EXECUTE only to platform_app (and members), RLS enabled without FORCE,
  runtime roles cannot SET ROLE to the owner and hold no UPDATE/DELETE grant;
* live behaviour as the non-owner RLS app login: cross-tenant claim with FOR UPDATE SKIP LOCKED,
  mark_published/mark_failed, RLS visibility, direct UPDATE/DELETE rejected (app role, platform_auth
  with spoofed GUC, and owner without the privileged mark path), content/progress immutability on
  the definer path, poison attempts skip, deps_metrics;
* guarded downgrade: refuses before any DDL when in-flight/poisoned rows exist, otherwise restores
  the pre-0046 catalog (trigger -> reject_mutation(), functions/grants gone, rows/partitions kept)
  and re-upgrade works.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import asyncpg
import pytest

from app.tests.utils.outbox_relay_fixtures import (
    insert_job_definition,
    insert_job_run,
    insert_outbox,
    prod_like_database,
    seed_tenant,
    upgrade_with_retry,
)
from app.tests.utils.phase2_fixtures import run_alembic

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0046_outbox_relay.py"
REVISION = "0046_outbox_relay"
PRIOR = "0045_defaults_approval_rounds"
RELAY_FUNCTIONS = (
    "claim_outbox_batch(integer, integer)",
    "mark_outbox_published(uuid, timestamptz)",
    "mark_outbox_failed(uuid, timestamptz, text)",
    "deps_metrics(integer)",
)
GUARD_FUNCTION = "enforce_outbox_event_append_only()"
OTHER_APPEND_ONLY = ("audit_event", "finance_journal_intent", "approval_action", "document_link")


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0046_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _assert_append_only_violation(exc: BaseException) -> None:
    assert "append-only" in str(exc) or "permission denied" in str(exc), repr(exc)


# --------------------------------------------------------------------------- static
def test_0046_static_chain_and_reviewable_sql() -> None:
    module = _load_migration()
    assert module.revision == REVISION
    assert module.down_revision == PRIOR
    assert module.APP_ROLE == "platform_app"
    assert module.MAX_ATTEMPTS_DEFAULT == 5
    # outbox-specific guard + defins, never a GUC-only exception or a modification of reject_mutation
    assert "enforce_outbox_event_append_only" in module.OUTBOX_GUARD_FUNCTION_SQL
    assert "SECURITY DEFINER" not in module.OUTBOX_GUARD_FUNCTION_SQL.split("AS $$")[0]
    assert "CURRENT_USER" in module.OUTBOX_GUARD_FUNCTION_SQL
    assert "app.outbox_relay_mark" in module.OUTBOX_GUARD_FUNCTION_SQL
    assert "NEW.attempts <> OLD.attempts + 1" in module.OUTBOX_GUARD_FUNCTION_SQL
    assert "NEW.payload IS DISTINCT FROM OLD.payload" in module.OUTBOX_GUARD_FUNCTION_SQL
    assert "FOR UPDATE SKIP LOCKED" in module.CLAIM_FUNCTION_SQL
    assert "SECURITY DEFINER" in module.CLAIM_FUNCTION_SQL
    assert "SET search_path = pg_catalog, platform, pg_temp" in module.CLAIM_FUNCTION_SQL
    assert "published_at IS NULL" in module.CLAIM_FUNCTION_SQL
    assert "attempts <" in module.CLAIM_FUNCTION_SQL
    assert "SECURITY DEFINER" in module.MARK_PUBLISHED_SQL
    assert "SECURITY DEFINER" in module.MARK_FAILED_SQL
    assert "published_at = pg_catalog.now()" in module.MARK_PUBLISHED_SQL
    assert "published_at IS NULL" in module.MARK_FAILED_SQL
    # downgrade restores the shared strict trigger function for the outbox
    assert "platform.reject_mutation()" in module.RESTORE_TRIGGER_CREATE_SQL


# --------------------------------------------------------------------------- catalog / grants
async def test_fresh_upgrade_to_0046_catalog_and_security_invariants() -> None:
    try:
        async with prod_like_database("inv_0046_cat", target=REVISION) as db:
            conn = await asyncpg.connect(db.admin_dsn)
            app = await asyncpg.connect(db.app_dsn)
            try:
                assert await conn.fetchval("SELECT version_num FROM public.alembic_version") == REVISION
                owner = await conn.fetchval(
                    "SELECT pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n "
                    "ON n.oid = c.relnamespace WHERE n.nspname = 'platform' AND c.relname = 'outbox_event'"
                )
                assert owner
                assert owner not in {"platform_app", "platform_auth", "finance_adapter", db.app_role}

                # RLS stays enabled on the parent and is not FORCEd (owner bypasses it for the claim).
                rls, force = await conn.fetchrow(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                    "WHERE oid = 'platform.outbox_event'::regclass"
                )
                assert rls is True and force is False
                policies = {
                    r["policyname"]
                    for r in await conn.fetch(
                        "SELECT policyname FROM pg_policies WHERE schemaname = 'platform' "
                        "AND tablename = 'outbox_event'"
                    )
                }
                assert {"tenant_isolation", "system_tenant_read"} <= policies

                # Outbox-specific guard: SECURITY INVOKER, pinned search_path, no PUBLIC EXECUTE.
                guard = await conn.fetchrow(
                    "SELECT p.prosecdef, p.proconfig, p.proowner, "
                    "       EXISTS (SELECT 1 FROM pg_catalog.aclexplode(p.proacl) acl "
                    "                WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') AS public_exec "
                    "FROM pg_proc p WHERE p.oid = to_regprocedure('platform.' || $1)",
                    GUARD_FUNCTION,
                )
                assert guard["prosecdef"] is False
                assert any("search_path=pg_catalog, platform, pg_temp" in c for c in guard["proconfig"])
                assert guard["public_exec"] is False

                # Trigger is BEFORE ROW UPDATE OR DELETE and wired to the guard (same trigger name so
                # the append-only invariant suite keeps covering it).
                trig = await conn.fetchrow(
                    "SELECT t.tgfoid::regprocedure::text AS fn, t.tgtype, t.tgenabled::text AS tgenabled "
                    "FROM pg_trigger t WHERE t.tgrelid = 'platform.outbox_event'::regclass "
                    "AND t.tgname = 'trg_outbox_event_append_only' AND NOT t.tgisinternal"
                )
                assert trig["fn"] == f"platform.{GUARD_FUNCTION}"
                assert trig["tgtype"] & 27 == 27
                assert trig["tgenabled"] == "O"

                # Shared reject_mutation() is unchanged and still guards the other 4 append-only tables.
                reject = await conn.fetchval(
                    "SELECT prosrc FROM pg_proc WHERE oid = 'platform.reject_mutation()'::regprocedure"
                )
                assert "append-only table %: % is not permitted" in reject
                assert "outbox_relay_mark" not in reject
                for table in OTHER_APPEND_ONLY:
                    fn = await conn.fetchval(
                        "SELECT t.tgfoid::regprocedure::text FROM pg_trigger t "
                        "WHERE t.tgrelid = ('platform.' || $1)::regclass "
                        "AND t.tgname = 'trg_' || $1 || '_append_only' AND NOT t.tgisinternal",
                        table,
                    )
                    assert fn == "platform.reject_mutation()", table

                # Definer functions: owned by the outbox owner, SECURITY DEFINER, pinned search_path,
                # PUBLIC has no EXECUTE, platform_app/members yes, platform_auth/finance_adapter no.
                for signature in RELAY_FUNCTIONS:
                    row = await conn.fetchrow(
                        "SELECT p.prosecdef, p.proconfig, p.proowner, "
                        "       EXISTS (SELECT 1 FROM pg_catalog.aclexplode(p.proacl) acl "
                        "                WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') AS public_exec, "
                        "       has_function_privilege('platform_app', p.oid, 'EXECUTE') AS app_exec, "
                        "       has_function_privilege('platform_auth', p.oid, 'EXECUTE') AS auth_exec, "
                        "       has_function_privilege('finance_adapter', p.oid, 'EXECUTE') AS finance_exec, "
                        "       has_function_privilege($2, p.oid, 'EXECUTE') AS login_exec "
                        "FROM pg_proc p WHERE p.oid = to_regprocedure('platform.' || $1)",
                        signature,
                        db.app_role,
                    )
                    assert row["prosecdef"] is True, signature
                    assert row["proowner"] == guard["proowner"], signature
                    assert any("search_path=pg_catalog, platform, pg_temp" in c for c in row["proconfig"]), signature
                    assert row["public_exec"] is False, signature
                    assert row["app_exec"] is True, signature
                    assert row["login_exec"] is True, signature  # app login inherits platform_app
                    assert row["auth_exec"] is False, signature
                    assert row["finance_exec"] is False, signature

                # Runtime roles cannot SET ROLE to the owner (else the CURRENT_USER guard is spoofable)
                # and have no UPDATE/DELETE on the outbox table.
                for role in ("platform_app", "platform_auth", "finance_adapter", "inventory_app", db.app_role):
                    if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = $1)", role):
                        continue
                    assert (
                        await conn.fetchval("SELECT pg_has_role($1::name, $2::name, 'MEMBER')", role, owner)
                        is False
                    ), role
                    for privilege in ("UPDATE", "DELETE"):
                        assert (
                            await conn.fetchval(
                                "SELECT has_table_privilege($1::name, 'platform.outbox_event'::text, $2::text)",
                                role,
                                privilege,
                            )
                            is False
                        ), (role, privilege)
                # App login is non-superuser, non-BYPASSRLS and not the owner.
                assert await app.fetchval("SELECT current_user") == db.app_role
                meta = await app.fetchrow(
                    "SELECT r.rolsuper, r.rolbypassrls FROM pg_roles r WHERE r.rolname = current_user"
                )
                assert meta["rolsuper"] is False and meta["rolbypassrls"] is False
                assert await app.fetchval(
                    "SELECT pg_get_userbyid(relowner) = current_user FROM pg_class "
                    "WHERE oid = 'platform.outbox_event'::regclass"
                ) is False
            finally:
                await app.close()
                await conn.close()
    except asyncpg.InsufficientPrivilegeError as exc:  # pragma: no cover - privilege-limited CI
        pytest.skip(f"database role cannot create login roles; prod-like role proof skipped ({exc})")


# --------------------------------------------------------------------------- live behaviour
async def test_app_role_rls_trigger_spoof_and_definer_mark_path() -> None:
    try:
        async with prod_like_database("inv_0046_beh", target=REVISION) as db:
            admin = await asyncpg.connect(db.admin_dsn)
            app = await asyncpg.connect(db.app_dsn)
            claimer: Any = None
            try:
                tenant_a = uuid.uuid4()
                tenant_b = uuid.uuid4()
                now = datetime.now(UTC)
                row_a = await insert_outbox(
                    admin,
                    tenant_id=tenant_a,
                    occurred_at=now - timedelta(seconds=120),
                    event_type="order.demand.changed",
                )
                row_b = await insert_outbox(
                    admin,
                    tenant_id=tenant_b,
                    occurred_at=now - timedelta(seconds=60),
                    event_type="inventory.adjusted",
                )

                # RLS: app sees nothing without a tenant GUC; with tenant A set, only tenant A's row.
                assert await app.fetchval("SELECT count(*) FROM platform.outbox_event") == 0
                await app.execute("SELECT set_config('app.tenant_id', $1, false)", str(tenant_a))
                visible = [r["id"] for r in await app.fetch("SELECT id FROM platform.outbox_event")]
                assert visible == [row_a["id"]]
                await app.execute("SELECT set_config('app.tenant_id', $1, false)", str(tenant_b))
                visible_b = [r["id"] for r in await app.fetch("SELECT id FROM platform.outbox_event")]
                assert visible_b == [row_b["id"]]

                # Direct UPDATE/DELETE by the app login is rejected (no grant -> permission denied).
                for sql in (
                    "UPDATE platform.outbox_event SET published_at = now(), attempts = attempts + 1",
                    "DELETE FROM platform.outbox_event",
                ):
                    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                        await app.execute(sql)

                # GUC spoof: even if platform_auth (which the app login can SET ROLE to) were granted
                # UPDATE and the app sets app.outbox_relay_mark='on', the trigger rejects because
                # CURRENT_USER is not the table owner.
                await admin.execute("GRANT UPDATE ON platform.outbox_event TO platform_auth")
                try:
                    with pytest.raises(asyncpg.IntegrityConstraintViolationError) as spoof:
                        async with app.transaction():
                            await app.execute("SET LOCAL ROLE platform_auth")
                            await app.execute("SELECT set_config('app.outbox_relay_mark', 'on', true)")
                            await app.execute(
                                "UPDATE platform.outbox_event SET published_at = now(), attempts = attempts + 1 "
                                "WHERE id = $1",
                                row_a["id"],
                            )
                    _assert_append_only_violation(spoof.value)
                finally:
                    await admin.execute("REVOKE UPDATE ON platform.outbox_event FROM platform_auth")

                # Direct owner UPDATE without the privileged mark path is rejected by the trigger,
                # as is DELETE and content mutation (even with the marker forced on by the owner).
                with pytest.raises(asyncpg.IntegrityConstraintViolationError) as owner_direct:
                    await admin.execute(
                        "UPDATE platform.outbox_event SET published_at = now(), attempts = attempts + 1 WHERE id = $1",
                        row_a["id"],
                    )
                _assert_append_only_violation(owner_direct.value)
                for statement in (
                    "DELETE FROM platform.outbox_event WHERE id = $1",
                    "UPDATE platform.outbox_event SET payload = '{\"tampered\":true}'::jsonb, attempts = attempts + 1 WHERE id = $1",
                    "UPDATE platform.outbox_event SET attempts = attempts + 2 WHERE id = $1",
                ):
                    with pytest.raises(asyncpg.IntegrityConstraintViolationError) as exc:
                        async with admin.transaction():
                            await admin.execute("SELECT set_config('app.outbox_relay_mark', 'on', true)")
                            await admin.execute(statement, row_a["id"])
                    _assert_append_only_violation(exc.value)

                # Other append-only tables keep the unconditional reject_mutation() guard.
                audit_id = uuid.uuid4()
                await admin.execute(
                    "INSERT INTO platform.audit_event (id, tenant_id, event_id, actor_type, action, "
                    " resource_type, source, occurred_at) VALUES ($1, $2, $3, 'SYSTEM', 'T', 'r', 'SYSTEM', now())",
                    audit_id,
                    tenant_a,
                    uuid.uuid4(),
                )
                with pytest.raises(asyncpg.IntegrityConstraintViolationError) as audit_exc:
                    await admin.execute("UPDATE platform.audit_event SET action = 'X' WHERE id = $1", audit_id)
                assert "append-only" in str(audit_exc.value)

                # Claim as the app login: cross-tenant (owner bypasses RLS), ordered by occurred_at, locked.
                claimer = await asyncpg.connect(db.app_dsn)
                async with app.transaction():
                    claimed = await app.fetch(
                        "SELECT id, tenant_id FROM platform.claim_outbox_batch(100, 5)"
                    )
                    assert [r["id"] for r in claimed] == [row_a["id"], row_b["id"]]
                    assert {r["tenant_id"] for r in claimed} == {tenant_a, tenant_b}
                    # Concurrent claim skips rows locked by the first transaction (SKIP LOCKED).
                    assert await claimer.fetchval("SELECT count(*) FROM platform.claim_outbox_batch(100, 5)") == 0
                # transaction rolled back -> rows are claimable again
                reclaimed = await claimer.fetch("SELECT id FROM platform.claim_outbox_batch(100, 5)")
                assert [r["id"] for r in reclaimed] == [row_a["id"], row_b["id"]]

                # mark_published: published_at set, attempts + 1, last_error cleared; idempotent guard.
                assert (
                    await claimer.fetchval(
                        "SELECT platform.mark_outbox_published($1, $2)", row_a["id"], row_a["occurred_at"]
                    )
                    is True
                )
                stored_a = await admin.fetchrow(
                    "SELECT published_at, attempts, last_error FROM platform.outbox_event WHERE id = $1", row_a["id"]
                )
                assert stored_a["published_at"] is not None
                assert stored_a["attempts"] == 1
                assert stored_a["last_error"] is None
                assert (
                    await claimer.fetchval(
                        "SELECT platform.mark_outbox_published($1, $2)", row_a["id"], row_a["occurred_at"]
                    )
                    is False
                )
                assert (
                    await admin.fetchval("SELECT attempts FROM platform.outbox_event WHERE id = $1", row_a["id"])
                    == 1
                )

                # mark_failed: attempts + 1 + bounded last_error, published_at stays NULL, never touches a
                # published row. After attempts reaches max, the claim function skips the poison row.
                assert (
                    await claimer.fetchval(
                        "SELECT platform.mark_outbox_failed($1, $2, $3)",
                        row_b["id"],
                        row_b["occurred_at"],
                        "ValueError: poison " + "x" * 1500,
                    )
                    is True
                )
                stored_b = await admin.fetchrow(
                    "SELECT published_at, attempts, last_error FROM platform.outbox_event WHERE id = $1", row_b["id"]
                )
                assert stored_b["published_at"] is None
                assert stored_b["attempts"] == 1
                assert stored_b["last_error"].startswith("ValueError: poison ")
                assert len(stored_b["last_error"]) <= 1000
                assert (
                    await claimer.fetchval(
                        "SELECT platform.mark_outbox_failed($1, $2, $3)",
                        row_a["id"],
                        row_a["occurred_at"],
                        "must not overwrite published",
                    )
                    is False
                )
                assert (
                    await claimer.fetchval(
                        "SELECT platform.mark_outbox_failed($1, $2, $3)",
                        row_b["id"],
                        row_b["occurred_at"],
                        "second failure",
                    )
                    is True
                )
                assert [
                    r["id"] for r in await claimer.fetch("SELECT id FROM platform.claim_outbox_batch(100, 2)")
                ] == []
                assert [
                    r["id"] for r in await claimer.fetch("SELECT id FROM platform.claim_outbox_batch(100, 5)")
                ] == [row_b["id"]]

                # published_at cannot be reset / content cannot change even through the owner marker path.
                for statement in (
                    "UPDATE platform.outbox_event SET published_at = NULL, attempts = attempts + 1 WHERE id = $1",
                    "UPDATE platform.outbox_event SET event_type = 'tampered', attempts = attempts + 1 WHERE id = $1",
                    "UPDATE platform.outbox_event SET attempts = attempts - 1 WHERE id = $1",
                ):
                    with pytest.raises(asyncpg.IntegrityConstraintViolationError) as exc:
                        async with admin.transaction():
                            await admin.execute("SELECT set_config('app.outbox_relay_mark', 'on', true)")
                            await admin.execute(statement, row_a["id"])
                    _assert_append_only_violation(exc.value)

                # deps_metrics is executable by the app login and reports the pending/poison counts.
                deps = await claimer.fetchrow("SELECT * FROM platform.deps_metrics(5)")
                assert deps["outbox_depth"] == 1
                assert deps["outbox_failed"] == 0
                assert deps["outbox_oldest_age_s"] is not None and deps["outbox_oldest_age_s"] >= 0
                assert deps["jobs_queued"] == 0 and deps["jobs_running"] == 0
                assert deps["jobs_oldest_pending_s"] is None
                assert deps["scheduler_last_tick"] is None
                for _ in range(3):
                    await claimer.execute(
                        "SELECT platform.mark_outbox_failed($1, $2, $3)",
                        row_b["id"],
                        row_b["occurred_at"],
                        "over cap",
                    )
                deps2 = await claimer.fetchrow("SELECT * FROM platform.deps_metrics(5)")
                assert deps2["outbox_depth"] == 1 and deps2["outbox_failed"] == 1
                # platform_auth has no EXECUTE on the definer functions (PUBLIC revoked; platform_app only).
                assert (
                    await admin.fetchval(
                        "SELECT has_function_privilege('platform_auth', 'platform.claim_outbox_batch(integer,integer)', 'EXECUTE')"
                    )
                    is False
                )
            finally:
                if claimer is not None:
                    await claimer.close()
                await app.close()
                await admin.close()
    except asyncpg.InsufficientPrivilegeError as exc:  # pragma: no cover - privilege-limited CI
        pytest.skip(f"database role cannot create login roles; prod-like role proof skipped ({exc})")


# --------------------------------------------------------------------------- downgrade / re-upgrade
async def test_guarded_downgrade_restores_catalog_and_reupgrade() -> None:
    try:
        async with prod_like_database("inv_0046_down", target=REVISION) as db:
            admin = await asyncpg.connect(db.admin_dsn)
            app = await asyncpg.connect(db.app_dsn)
            try:
                tenant = uuid.uuid4()
                now = datetime.now(UTC)
                published = await insert_outbox(admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=90))
                in_flight = await insert_outbox(admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=60))
                # One relay-marked published row + one attempted-but-unpublished (in-flight/poison) row.
                assert await app.fetchval(
                    "SELECT platform.mark_outbox_published($1, $2)",
                    published["id"],
                    published["occurred_at"],
                ) is True
                assert await app.fetchval(
                    "SELECT platform.mark_outbox_failed($1, $2, $3)",
                    in_flight["id"],
                    in_flight["occurred_at"],
                    "boom",
                ) is True

                # Guard: refuses before any DDL while in-flight/poisoned rows exist.
                refused = run_alembic(db.admin_dsn, "downgrade", PRIOR)
                assert refused.returncode != 0
                output = refused.stdout + refused.stderr
                assert "0046 outbox-relay downgrade preflight failed" in output
                assert "No DDL" in output
                assert await admin.fetchval("SELECT version_num FROM public.alembic_version") == REVISION
                assert await admin.fetchval("SELECT to_regprocedure('platform.claim_outbox_batch(integer,integer)') IS NOT NULL")
                assert (
                    await admin.fetchval("SELECT attempts FROM platform.outbox_event WHERE id = $1", in_flight["id"])
                    == 1
                )

                # Resolve the in-flight row via the definer path; downtime then succeeds.
                assert await app.fetchval(
                    "SELECT platform.mark_outbox_published($1, $2)",
                    in_flight["id"],
                    in_flight["occurred_at"],
                ) is True
                down = run_alembic(db.admin_dsn, "downgrade", PRIOR)
                assert down.returncode == 0, down.stdout + down.stderr
                assert await admin.fetchval("SELECT version_num FROM public.alembic_version") == PRIOR

                # Pre-0046 catalog restored exactly: functions gone, trigger back on reject_mutation().
                for signature in (*RELAY_FUNCTIONS, GUARD_FUNCTION):
                    assert (
                        await admin.fetchval(
                            "SELECT to_regprocedure('platform.' || $1)", signature
                        )
                        is None
                    ), signature
                trig = await admin.fetchval(
                    "SELECT t.tgfoid::regprocedure::text FROM pg_trigger t "
                    "WHERE t.tgrelid = 'platform.outbox_event'::regclass "
                    "AND t.tgname = 'trg_outbox_event_append_only' AND NOT t.tgisinternal"
                )
                assert trig == "platform.reject_mutation()"
                rls = await admin.fetchval(
                    "SELECT relrowsecurity FROM pg_class WHERE oid = 'platform.outbox_event'::regclass"
                )
                assert rls is True

                # Rows and partitions are preserved (published progress included).
                rows = await admin.fetch(
                    "SELECT id, published_at, attempts FROM platform.outbox_event ORDER BY id"
                )
                assert len(rows) == 2
                attempts_by_id = {row["id"]: row["attempts"] for row in rows}
                assert set(attempts_by_id) == {published["id"], in_flight["id"]}
                assert all(row["published_at"] is not None for row in rows)
                # first row published on first attempt; second failed once then published on attempt 2
                assert attempts_by_id[published["id"]] == 1
                assert attempts_by_id[in_flight["id"]] == 2
                assert await admin.fetchval("SELECT to_regclass('platform.outbox_event_default') IS NOT NULL") is True

                # Strict append-only restored: owner UPDATE rejected, app role still has no grant.
                with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="append-only"):
                    await admin.execute(
                        "UPDATE platform.outbox_event SET attempts = attempts + 1 WHERE id = $1", published["id"]
                    )
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                    await app.execute(
                        "UPDATE platform.outbox_event SET attempts = attempts + 1 WHERE id = $1", published["id"]
                    )

                # Re-upgrade restores the relay path and grants.
                up = upgrade_with_retry(db.admin_dsn, REVISION)
                assert up.returncode == 0, up.stdout + up.stderr
                assert await admin.fetchval("SELECT version_num FROM public.alembic_version") == REVISION
                assert await admin.fetchval(
                    "SELECT has_function_privilege($1, 'platform.claim_outbox_batch(integer,integer)', 'EXECUTE')",
                    db.app_role,
                ) is True
                assert await app.fetchval(
                    "SELECT platform.mark_outbox_failed($1, $2, $3)",
                    uuid.uuid4(),
                    now,
                    "missing row",
                ) is False
                # a fresh row can be marked through the restored definer path
                fresh = await insert_outbox(admin, tenant_id=tenant)
                assert await app.fetchval(
                    "SELECT platform.mark_outbox_published($1, $2)", fresh["id"], fresh["occurred_at"]
                ) is True
            finally:
                await app.close()
                await admin.close()
    except asyncpg.InsufficientPrivilegeError as exc:  # pragma: no cover - privilege-limited CI
        pytest.skip(f"database role cannot create login roles; prod-like role proof skipped ({exc})")


# --------------------------------------------------------------------------- deps metrics helper
async def test_deps_metrics_counts_global_outbox_and_jobs() -> None:
    try:
        async with prod_like_database("inv_0046_deps", target=REVISION) as db:
            admin = await asyncpg.connect(db.admin_dsn)
            app = await asyncpg.connect(db.app_dsn)
            try:
                now = datetime.now(UTC)
                t1, t2 = uuid.uuid4(), uuid.uuid4()
                await seed_tenant(admin, t1)
                await seed_tenant(admin, t2)
                # two tenants' pending rows (one poisoned at attempts=5) + one published row
                await insert_outbox(admin, tenant_id=t1, occurred_at=now - timedelta(seconds=90))
                await insert_outbox(admin, tenant_id=t2, occurred_at=now - timedelta(seconds=30), attempts=5)
                await insert_outbox(
                    admin, tenant_id=t2, occurred_at=now - timedelta(seconds=200), published_at=now, attempts=1
                )
                definition = await insert_job_definition(admin, t1)
                definition_t2 = await insert_job_definition(admin, t2)
                await insert_job_run(
                    admin, tenant_id=t1, definition_id=definition, status="QUEUED",
                    created_at=now - timedelta(seconds=40),
                )
                await insert_job_run(
                    admin, tenant_id=t2, definition_id=definition_t2, status="QUEUED",
                    created_at=now - timedelta(seconds=10),
                )
                await insert_job_run(
                    admin, tenant_id=t1, definition_id=definition, status="RUNNING",
                    created_at=now - timedelta(seconds=25), started_at=now - timedelta(seconds=20),
                )
                await insert_job_run(
                    admin, tenant_id=t1, definition_id=definition, status="SUCCEEDED",
                    created_at=now - timedelta(seconds=300), started_at=now - timedelta(seconds=290),
                    finished_at=now - timedelta(seconds=280),
                )
                dm = await app.fetchrow("SELECT * FROM platform.deps_metrics(5)")
                assert dm["outbox_depth"] == 2
                assert dm["outbox_failed"] == 1
                assert 80 <= dm["outbox_oldest_age_s"] <= 120
                assert dm["jobs_queued"] == 2
                assert dm["jobs_running"] == 1
                assert 30 <= dm["jobs_oldest_pending_s"] <= 60
                # last_tick is the latest real started/finished timestamp, not now()
                expected_tick = now - timedelta(seconds=20)
                assert dm["scheduler_last_tick"] is not None
                assert abs((dm["scheduler_last_tick"] - expected_tick).total_seconds()) < 5
                # verify the helper exposes counts/timestamps only (no tenant identifiers)
                cols = [r["attname"] for r in await app.fetch(
                    "SELECT attname FROM pg_attribute WHERE attrelid = "
                    "(SELECT prorettype FROM pg_proc WHERE oid = 'platform.deps_metrics(integer)'::regprocedure) "
                    "AND attnum > 0"
                )]
                assert "tenant_id" not in cols
            finally:
                await app.close()
                await admin.close()
    except asyncpg.InsufficientPrivilegeError as exc:  # pragma: no cover - privilege-limited CI
        pytest.skip(f"database role cannot create login roles; prod-like role proof skipped ({exc})")
