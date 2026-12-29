"""0045_defaults_approval_rounds — BUG-019 active-request uniqueness + tenant default backfills.

A. ``platform.approval_request`` (BUG-019): replace the blanket
   ``uq_approval_request_document`` unique constraint with a **partial** unique index on
   ``(tenant_id, document_type, document_id) WHERE status = 'PENDING'``. The model is
   "one active request per document; terminal requests are immutable and retained". A document whose
   prior round is terminal (e.g. count reject → recount → resubmit) can therefore open a fresh
   approval round without reusing/resetting the old REJECTED request or deleting its append-only
   actions.

B. Backfill existing tenants with the defaults now cloned by ``provision_tenant_defaults``:

   * ``platform.job_definition`` — clone the SYSTEM-seeded job catalogue into every non-SYSTEM
     tenant (BUG-003) so tenant-scoped admin job list/run and reporting.refresh_views work.
   * Default approval definitions ``QUALITY_HOLD`` and ``WARRANTY_CLAIM_OVERRIDE`` (BUG-024/026).
   * ``pricing.allow_base_currency_fallback = false`` (BUG-028).

C. Normalise legacy string-encoded ``platform.tenant_setting`` rows for BOOLEAN/NUMBER value types
   to native JSON booleans/numbers (BUG-011/027 root cause; the tolerant reader also handles any
   row left untouched).

Idempotent: every insert is ``ON CONFLICT DO NOTHING`` and the index/constraint swap guards on
catalog existence.

Downgrade caveats:

* Restoring ``uq_approval_request_document`` requires that no document has more than one historical
  request; 0045 never deletes approval rounds, so an operator with multi-round documents must keep
  the partial index (or archive history in a separate table) rather than downgrade.
* Backfilled tenant settings/approval definitions are removed only when they still match the exact
  values seeded by this migration (and default approval definitions are left alone when referenced
  by an approval request). Backfilled job definitions are removed only when they still match the
  SYSTEM catalogue row contentally; tenant rows that were customised after cloning, or that are
  referenced by ``platform.job_run``, are preserved instead of causing an FK failure. A pre-existing
  tenant row that was already identical to the SYSTEM row is indistinguishable from a clone and
  would be removed.
* Legacy string-encoded ``platform.tenant_setting`` rows normalised by section C are not converted
  back to JSON strings; the tolerant application reader continues to accept native values.
"""

from __future__ import annotations

import json

from alembic import op
from sqlalchemy import text

revision = "0045_defaults_approval_rounds"
down_revision = "0044_reporting_completeness"
branch_labels = None
depends_on = None

SYSTEM_TENANT_ID = "00000000-0000-0000-0000-000000000000"

QUALITY_HOLD_DEFINITION = {
    "name": "Default quality hold approval",
    "condition": {},
    "steps": [
        {
            "step": 1,
            "name": "Quality hold approval",
            "mode": "SEQUENTIAL",
            "roles": ["admin"],
            "required_approvals": 1,
        }
    ],
    "is_enabled": True,
    "priority": 100,
}

WARRANTY_CLAIM_OVERRIDE_DEFINITION = {
    "name": "Default warranty claim override approval",
    "condition": {},
    "steps": [
        {
            "step": 1,
            "name": "Warranty claim override approval",
            "mode": "SEQUENTIAL",
            "roles": ["admin"],
            "required_approvals": 1,
        }
    ],
    "is_enabled": True,
    "priority": 100,
}


def _upgrade_approval_round_index() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                 WHERE conname = 'uq_approval_request_document'
                   AND conrelid = 'platform.approval_request'::regclass
            ) THEN
                ALTER TABLE platform.approval_request DROP CONSTRAINT uq_approval_request_document;
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_approval_request_active_document
            ON platform.approval_request (tenant_id, document_type, document_id)
         WHERE status = 'PENDING'
        """
    )


def _backfill_job_definitions() -> None:
    op.execute(
        f"""
        INSERT INTO platform.job_definition
            (id, tenant_id, name, queue, handler, cron_expr, timeout_seconds, max_attempts,
             singleton, payload_schema, is_enabled, created_at, updated_at, version)
        SELECT gen_random_uuid(), t.id, j.name, j.queue, j.handler, j.cron_expr, j.timeout_seconds,
               j.max_attempts, j.singleton, j.payload_schema, j.is_enabled, now(), now(), 1
          FROM platform.tenant t
          CROSS JOIN platform.job_definition j
         WHERE j.tenant_id = '{SYSTEM_TENANT_ID}'::uuid
           AND t.id <> '{SYSTEM_TENANT_ID}'::uuid
        ON CONFLICT (tenant_id, name) DO NOTHING
        """
    )


def _backfill_approval_definition(document_type: str, definition: dict) -> None:
    op.get_bind().execute(
        text(
            f"""
        INSERT INTO platform.approval_definition
            (id, tenant_id, document_type, name, condition, steps, is_enabled, priority,
             created_at, updated_at, version)
        SELECT gen_random_uuid(), t.id, '{document_type}', :name, CAST(:condition AS jsonb),
               CAST(:steps AS jsonb), true, 100, now(), now(), 1
          FROM platform.tenant t
         WHERE t.id <> '{SYSTEM_TENANT_ID}'::uuid
        ON CONFLICT (tenant_id, document_type, name) DO NOTHING
        """
        ),
        {
            "name": definition["name"],
            "condition": json.dumps(definition["condition"]),
            "steps": json.dumps(definition["steps"]),
        },
    )


def _backfill_pricing_setting() -> None:
    op.execute(
        """
        INSERT INTO platform.tenant_setting
            (id, tenant_id, namespace, key, value, value_type, is_default, created_at, updated_at, version)
        SELECT gen_random_uuid(), t.id, 'pricing', 'allow_base_currency_fallback',
               'false'::jsonb, 'BOOL', true, now(), now(), 1
          FROM platform.tenant t
        ON CONFLICT (tenant_id, namespace, key) DO NOTHING
        """
    )


def _normalise_legacy_setting_values() -> None:
    op.execute(
        """
        UPDATE platform.tenant_setting
           SET value = to_jsonb(lower(value #>> '{}') = 'true')
         WHERE upper(value_type) IN ('BOOLEAN', 'BOOL')
           AND jsonb_typeof(value) = 'string'
           AND lower(value #>> '{}') IN ('true', 'false')
        """
    )
    op.execute(
        """
        UPDATE platform.tenant_setting
           SET value = to_jsonb((value #>> '{}')::numeric)
         WHERE upper(value_type) IN ('NUMBER', 'NUMERIC', 'INTEGER')
           AND jsonb_typeof(value) = 'string'
           AND (value #>> '{}') ~ '^-?[0-9]+(\\.[0-9]+)?$'
        """
    )


def upgrade() -> None:
    _upgrade_approval_round_index()
    _backfill_job_definitions()
    _backfill_approval_definition("QUALITY_HOLD", QUALITY_HOLD_DEFINITION)
    _backfill_approval_definition("WARRANTY_CLAIM_OVERRIDE", WARRANTY_CLAIM_OVERRIDE_DEFINITION)
    _backfill_pricing_setting()
    _normalise_legacy_setting_values()


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS platform.uq_approval_request_active_document")
    op.execute(
        f"""
        DELETE FROM platform.tenant_setting
         WHERE namespace = 'pricing' AND key = 'allow_base_currency_fallback'
           AND is_default = true AND upper(value_type) = 'BOOL' AND value = 'false'::jsonb
        """
    )
    for document_type, definition in (
        ("QUALITY_HOLD", QUALITY_HOLD_DEFINITION),
        ("WARRANTY_CLAIM_OVERRIDE", WARRANTY_CLAIM_OVERRIDE_DEFINITION),
    ):
        op.get_bind().execute(
            text(
                f"""
            DELETE FROM platform.approval_definition
             WHERE document_type = '{document_type}' AND name = :name
               AND condition = CAST(:condition AS jsonb)
               AND steps = CAST(:steps AS jsonb)
               AND priority = 100 AND is_enabled = true
               AND NOT EXISTS (
                   SELECT 1 FROM platform.approval_request r
                    WHERE r.tenant_id = platform.approval_definition.tenant_id
                      AND r.definition_id = platform.approval_definition.id
               )
            """
            ),
            {
                "name": definition["name"],
                "condition": json.dumps(definition["condition"]),
                "steps": json.dumps(definition["steps"]),
            },
        )
    op.execute(
        f"""
        DELETE FROM platform.job_definition jd
         WHERE jd.tenant_id <> '{SYSTEM_TENANT_ID}'::uuid
           AND EXISTS (
               SELECT 1 FROM platform.job_definition sj
                WHERE sj.tenant_id = '{SYSTEM_TENANT_ID}'::uuid
                  AND sj.name = jd.name
                  AND sj.queue = jd.queue
                  AND sj.handler = jd.handler
                  AND sj.cron_expr IS NOT DISTINCT FROM jd.cron_expr
                  AND sj.timeout_seconds = jd.timeout_seconds
                  AND sj.max_attempts = jd.max_attempts
                  AND sj.singleton = jd.singleton
                  AND sj.payload_schema IS NOT DISTINCT FROM jd.payload_schema
                  AND sj.is_enabled = jd.is_enabled
           )
           AND NOT EXISTS (
               SELECT 1 FROM platform.job_run jr
                WHERE jr.tenant_id = jd.tenant_id AND jr.job_definition_id = jd.id
           )
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                 WHERE conname = 'uq_approval_request_document'
                   AND conrelid = 'platform.approval_request'::regclass
            ) THEN
                ALTER TABLE platform.approval_request
                    ADD CONSTRAINT uq_approval_request_document
                    UNIQUE (tenant_id, document_type, document_id);
            END IF;
        END $$;
        """
    )
