#!/usr/bin/env bash
# Guarded operator helper for the 0038 import preflight block: inspect or delete legacy
# inventory_adjustment rows with adjustment_source='IMPORT' that predate the import
# batch/row link columns. Runs on the SCM production VPS from the deployment directory.
# Never prints secrets or arbitrary table data beyond the flagged legacy rows.
set -euo pipefail
umask 077

: "${MODE:?MODE is required (inspect|reclassify-legacy-imports|delete-legacy-imports)}"
VPS_DEPLOY_DIR="${VPS_DEPLOY_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
cd "$VPS_DEPLOY_DIR"

test -f .env.production || { echo "FATAL: missing .env.production"; exit 1; }
test -f docker-compose.prod.yml || { echo "FATAL: missing docker-compose.prod.yml"; exit 1; }

compose() { docker compose --env-file .env.production -f docker-compose.prod.yml "$@"; }
psql_stdin() {
  compose exec -T postgres sh -c \
    'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -P pager=off -f -'
}

echo "== MODE=$MODE =="
case "$MODE" in
  inspect)
    psql_stdin <<'SQL'
SELECT 'alembic_version' AS item, version_num AS value FROM public.alembic_version;
SELECT 'import_adjustments' AS item, count(*)::text AS value
  FROM inventory_ledger.inventory_adjustment WHERE adjustment_source = 'IMPORT';
SELECT 'import_adjustment_lines' AS item, count(*)::text AS value
  FROM inventory_ledger.inventory_adjustment_line l
  JOIN inventory_ledger.inventory_adjustment a
    ON a.tenant_id = l.tenant_id AND a.id = l.inventory_adjustment_id
 WHERE a.adjustment_source = 'IMPORT';
SELECT 'import_batches' AS item, count(*)::text AS value FROM inventory_ledger.import_batch;
SELECT 'import_batch_rows' AS item, count(*)::text AS value FROM inventory_ledger.import_batch_row;
SELECT 'legacy_import_adjustments' AS item, to_jsonb(a) AS value
  FROM inventory_ledger.inventory_adjustment a
 WHERE a.adjustment_source = 'IMPORT'
 ORDER BY a.created_at;
SELECT 'linked_transactions' AS item,
       jsonb_build_object(
         'adjustment_id', a.id,
         'document_number', a.document_number,
         'status', a.status,
         'posted_transaction_id', a.posted_transaction_id,
         'posted_txn', CASE WHEN t.id IS NULL THEN NULL ELSE to_jsonb(t) END
       ) AS value
  FROM inventory_ledger.inventory_adjustment a
  LEFT JOIN inventory_ledger.inventory_transaction t
    ON t.tenant_id = a.tenant_id AND t.id = a.posted_transaction_id
 WHERE a.adjustment_source = 'IMPORT'
 ORDER BY a.created_at;
SQL
    ;;
  reclassify-legacy-imports)
    if [ "${CONFIRMATION:-}" != "RECLASSIFY LEGACY IMPORT ADJUSTMENTS AS MANUAL" ]; then
      echo "FATAL: confirmation required: RECLASSIFY LEGACY IMPORT ADJUSTMENTS AS MANUAL"
      exit 1
    fi
    psql_stdin <<'SQL'
BEGIN;
-- Keep the linked posted T-07 ledger transaction and document intact: no import batch/row exists,
-- so reclassify the legacy IMPORT header as MANUAL (non-IMPORT requires no batch links). Audited
-- maintenance exception allows the POSTED-document header update.
SET LOCAL app.immutable_maintenance = '0038 legacy import reconciliation (operator-approved: reclassify linked legacy IMPORT adjustment with no import batch as MANUAL)';
UPDATE inventory_ledger.inventory_adjustment
   SET adjustment_source = 'MANUAL', updated_at = now(), version = version + 1
 WHERE adjustment_source = 'IMPORT';
COMMIT;
SELECT 'remaining_import_adjustments' AS item, count(*)::text AS value
  FROM inventory_ledger.inventory_adjustment WHERE adjustment_source = 'IMPORT';
SELECT 'alembic_version' AS item, version_num AS value FROM public.alembic_version;
SQL
    ;;
  delete-legacy-imports)
    if [ "${CONFIRMATION:-}" != "DELETE LEGACY IMPORT ADJUSTMENTS" ]; then
      echo "FATAL: confirmation required: DELETE LEGACY IMPORT ADJUSTMENTS"
      exit 1
    fi
    psql_stdin <<'SQL'
BEGIN;
-- Posts/terminal legacy rows require the audited maintenance exception to delete; drafts ignore it.
SET LOCAL app.immutable_maintenance = '0038 legacy import reconciliation (operator-approved: legacy IMPORT adjustments without batch/row links)';
DELETE FROM inventory_ledger.inventory_adjustment_line l
 USING inventory_ledger.inventory_adjustment a
 WHERE a.tenant_id = l.tenant_id
   AND a.id = l.inventory_adjustment_id
   AND a.adjustment_source = 'IMPORT';
DELETE FROM inventory_ledger.inventory_adjustment WHERE adjustment_source = 'IMPORT';
COMMIT;
SELECT 'remaining_import_adjustments' AS item, count(*)::text AS value
  FROM inventory_ledger.inventory_adjustment WHERE adjustment_source = 'IMPORT';
SELECT 'alembic_version' AS item, version_num AS value FROM public.alembic_version;
SQL
    ;;
  *)
    echo "FATAL: unknown mode '$MODE' (expected inspect|reclassify-legacy-imports|delete-legacy-imports)"
    exit 1
    ;;
esac
