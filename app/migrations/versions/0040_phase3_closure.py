"""0040 — Phase 3 closure: retire unowned projections, own balance value, posted immutability.

Binding decisions: ``inventory-data-model/phase3/OPEN-DECISIONS.md`` (W1/W4/F2).

A. Retired (dropped) unowned projections / legacy columns
----------------------------------------------------------
* ``inventory_ledger.inventory_balance_lot.qty_committed`` — commitment is derived at the
  (item, location, status, ownership, qty_class, lot/serial) balance key from ``inventory_commitment``
  (D-03); NetSuite only tracks on-hand per bin and never commits per lot/bin.  Dead placeholder.
* ``inventory_ledger.inventory_balance_lot.expiry_date`` — expiry is a lot-master attribute
  (``traceability.lot.expiry_date``); the API ``by-lot`` read joins the lot master instead (NetSuite:
  "On the lot number record, you can identify an expiration date").
* ``traceability.serial_number.customer_ref`` / ``traceability.serial_number_history.customer_ref`` —
  customer linkage belongs to the sales/fulfillment document, not a mutable serial master field; the
  repo has no customer master and no writer (NetSuite exposes serial→customer through the customer
  record / transaction history).
* ``traceability.serial_number.specific_cost`` — the repo's SPECIFIC/LOT costing is implemented by
  identity cost layers per cost object (``costing.cost_layer``); a parallel serial-master cost field
  was never read or written by the cost engine.
* ``inventory_ledger.transfer_order.posted_transaction_id`` (+ partial unique index) — D-09/M-14:
  ``transfer_order_stage_link`` is the provenance authority (one row per line+role); one column
  cannot represent multiple T-11 receipts and had no writer.
* ``inventory_ledger.transfer_order_line.qty_committed`` — the outstanding reservation is derived
  from ``inventory_commitment`` rows (D-03); the column was only stamped once at approval and never
  released.

B. Owned / derived projections (no DDL)
---------------------------------------
* ``inventory_ledger.inventory_balance.value_base`` — now written by the single posting writer
  ``LedgerService._apply_balance_deltas`` as the detail-truth value of the physical units at that
  balance key (``Σ detail.value_base`` over physical lines, analogous to
  ``qty_on_hand = Σ detail.qty_base``).  Costing facts (``item_cost`` / ``cost_ledger_entry`` /
  ``cost_layer``) remain the canonical valuation store (D-07); the balance value is a derived
  position projection checked by C-10.
* ``costing.cost_ledger_entry.period_shifted`` — written from the posting transaction's
  ``period_shifted`` flag (F2), gated by C-20.
* ``costing.cost_variance.fiscal_period_id`` — written at the T-06 variance posting from the
  variance transaction's fiscal period, gated by C-20.

C. Posted immutability (W4 / I-03) — immutable-after-posting, reversal-only
--------------------------------------------------------------------------
NetSuite: "After you void a transaction, you can't make changes that have general ledger impact to
the original transaction, including changing the posting period"; deleting a transaction is only
possible while it is not linked and not in a closed period.  This repo already made the ledger facts
(transaction/line/detail), cost journal, count snapshots and serial history append-only.  This
revision extends that to the **posted documents** and adds a single audited maintenance exception:

* Append-only tables (``inventory_ledger``/``costing``/``traceability``/``counts``/``procurement``/
  ``manufacturing`` ``reject_mutation``): a mutation is allowed only when the session GUC
  ``app.immutable_maintenance`` is set to a non-empty reason inside the transaction.  Every override
  inserts a ``platform.audit_event`` row (``action = immutability.maintenance_override``) carrying
  the table, operation, tenant, row id, reason, db user and txid.  The default remains a hard error.
* Posted ledger documents (``inventory_adjustment``, ``inventory_worksheet``, ``inventory_transfer``,
  ``inventory_distribution``)
  and costing documents (``cogs_adjustment``, ``landed_cost``, ``cost_revaluation``): once
  ``posted_transaction_id IS NOT NULL`` or the status is POSTED/REVERSED/VOID/CLOSED, the **only**
  allowed transition is ``POSTED -> REVERSED``, and that transition may only change the reversal
  audit/scope columns (``status``, ``scope``, ``updated_at``, ``updated_by``, ``version``, plus
  trigger args such as ``vendor_bill_id``); a same-statement business-field edit needs the audited
  maintenance exception.  Terminal rows are frozen; DELETE is denied.  A
  missing link (NULL ``posted_transaction_id`` while POSTED) is treated as posted.
* Consignment ownership transfer: same guard, plus the documented link-completion key
  ``vendor_bill_id`` may be backfilled while the row remains POSTED.
* ``counts.inventory_count``: replaces the existing POSTED-only guard; posted rows are frozen,
  DELETE is denied, terminal rows are frozen (same maintenance exception).
* ``costing.cost_variance``: immutable fact; only ``OPEN -> CLOSED`` (status + detail) is allowed;
  DELETE is denied.
* ``transfer_order`` / ``transfer_order_line`` (multi-stage workflow documents, not single-post
  documents): identity/quantity fields are frozen once the order leaves DRAFT/PENDING_APPROVAL;
  only lifecycle fields (status, fulfilment/receipt status, qty_fulfilled/qty_in_transit/
  qty_received/qty_closed, is_closed, closed_at) may change afterwards; terminal orders/rows are
  frozen; non-DRAFT orders/lines cannot be deleted.  Stage links and the immutable ledger remain
  the posting/provenance authority.
* ``inventory_count_snapshot`` / ``inventory_count_recount`` / ``serial_number_history`` /
  ``cost_ledger_entry`` / ``cost_layer_consumption`` / ``inventory_transaction*`` inherit the
  audited maintenance exception from their schema's ``reject_mutation``.

Downgrade restores the pre-0040 triggers/functions and re-adds the dropped columns/indexes (column
data is not restored — the retirements are irreversible for existing values; fresh rebuild expected).
"""

from __future__ import annotations

from alembic import op

revision = "0040_phase3_closure"
down_revision = "0039_serial_projection_writers"
branch_labels = None
depends_on = None

SCHEMAS_WITH_REJECT_MUTATION = (
    "inventory_ledger",
    "costing",
    "traceability",
    "counts",
    "procurement",
    "manufacturing",
)

OLD_REJECT_MUTATION = """CREATE OR REPLACE FUNCTION {schema}.reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'append-only table %: % is not permitted', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'integrity_constraint_violation';
        END $$;"""

NEW_REJECT_MUTATION = """CREATE OR REPLACE FUNCTION {schema}.reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            v_reason text;
            v_old jsonb;
        BEGIN
            v_reason := NULLIF(btrim(current_setting('app.immutable_maintenance', true)), '');
            IF v_reason IS NOT NULL THEN
                v_old := to_jsonb(OLD);
                PERFORM platform.log_immutability_override(
                    TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                    (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
                );
                IF TG_OP = 'DELETE' THEN
                    RETURN OLD;
                END IF;
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'append-only table %: % is not permitted (set app.immutable_maintenance to an audited reason for a maintenance exception)', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'integrity_constraint_violation';
        END $$;"""

PLATFORM_HELPER = """CREATE OR REPLACE FUNCTION platform.log_immutability_override(
    p_schema text, p_table text, p_op text, p_tenant uuid, p_row_id text, p_reason text
) RETURNS void LANGUAGE plpgsql AS $$
    BEGIN
        IF p_reason IS NULL OR btrim(p_reason) = '' THEN
            RAISE EXCEPTION 'immutability maintenance override requires a non-empty reason';
        END IF;
        INSERT INTO platform.audit_event
            (id, tenant_id, event_id, actor_type, actor_id, action, resource_type, resource_id,
             diff, source, occurred_at)
        VALUES
            (gen_random_uuid(), p_tenant, gen_random_uuid(), 'SYSTEM', NULL,
             'immutability.maintenance_override', p_schema || '.' || p_table, p_row_id,
             jsonb_build_object(
                 'operation', p_op, 'reason', p_reason, 'db_user', current_user,
                 'txid', txid_current()::text
             ),
             'SYSTEM', now());
    END $$;"""

POSTED_DOC_GUARD = """CREATE OR REPLACE FUNCTION {schema}.guard_posted_document() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        v_reason text;
        v_old jsonb;
        v_new jsonb;
        v_status text;
        v_changed text[];
        v_allowed text[];
    BEGIN
        v_old := to_jsonb(OLD);
        v_status := v_old->>'status';
        v_new := CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE to_jsonb(NEW) END;
        -- Not posted and not terminal: drafts stay freely editable (and deletable).
        IF NOT ((v_old->>'posted_transaction_id') IS NOT NULL
                OR v_status IN ('POSTED', 'REVERSED', 'VOID', 'CLOSED')) THEN
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END IF;
        v_reason := NULLIF(btrim(current_setting('app.immutable_maintenance', true)), '');
        IF v_reason IS NOT NULL THEN
            PERFORM platform.log_immutability_override(
                TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
            );
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END IF;
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'posted/terminal document % cannot be deleted; reverse it or use an audited maintenance exception (app.immutable_maintenance)', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        -- The single reversal-only transition after posting. M1: restrict it to the reversal
        -- audit/scope fields -- a same-statement business-field edit (e.g. memo) must not ride
        -- the status change without an audited maintenance exception. ``scope`` is required by
        -- cost_revaluation reversal (adds reversal_transaction_id to scope); adjustment/worksheet/
        -- transfer/landed/cogs/consignment writers only change status + audit columns.
        IF v_status = 'POSTED' AND (v_new->>'status') = 'REVERSED' THEN
            v_allowed := ARRAY['status', 'scope', 'updated_at', 'updated_by', 'version']
                || ARRAY(SELECT jsonb_array_elements_text(COALESCE(to_jsonb(TG_ARGV), '[]'::jsonb)));
            SELECT ARRAY(SELECT key FROM jsonb_object_keys(v_new) AS key WHERE v_new->key IS DISTINCT FROM v_old->key)
              INTO v_changed;
            IF v_changed <@ v_allowed THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'document % POSTED -> REVERSED may only change status/scope/audit columns; a business-field edit requires an audited maintenance exception (app.immutable_maintenance)', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        IF v_status IN ('REVERSED', 'VOID', 'CLOSED') THEN
            RAISE EXCEPTION 'document % in terminal status % is immutable (audited maintenance exception required)', TG_TABLE_NAME, v_status
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        -- Link-completion keys allowed by trigger argument while the row stays POSTED.
        v_allowed := ARRAY['updated_at', 'updated_by', 'version']
            || ARRAY(SELECT jsonb_array_elements_text(COALESCE(to_jsonb(TG_ARGV), '[]'::jsonb)));
        SELECT ARRAY(SELECT key FROM jsonb_object_keys(v_new) AS key WHERE v_new->key IS DISTINCT FROM v_old->key)
          INTO v_changed;
        IF (v_new->>'status') = v_status AND v_changed <@ v_allowed THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'document % in status % is immutable after posting: only POSTED -> REVERSED is allowed (audited maintenance exception required)', TG_TABLE_NAME, v_status
            USING ERRCODE = 'integrity_constraint_violation';
    END $$;"""

TRANSFER_ORDER_GUARD = """CREATE OR REPLACE FUNCTION inventory_ledger.guard_transfer_order() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        v_reason text;
        v_old jsonb;
        v_new jsonb;
        v_status text;
        v_changed text[];
        v_allowed text[];
    BEGIN
        v_old := to_jsonb(OLD);
        v_status := v_old->>'status';
        IF TG_OP = 'DELETE' THEN
            IF v_status = 'DRAFT' THEN
                RETURN OLD;
            END IF;
            v_reason := NULLIF(btrim(current_setting('app.immutable_maintenance', true)), '');
            IF v_reason IS NOT NULL THEN
                PERFORM platform.log_immutability_override(
                    TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                    (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
                );
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'transfer_order in status % cannot be deleted (only DRAFT may be deleted; audited maintenance exception required)', v_status
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        IF v_status IN ('DRAFT', 'PENDING_APPROVAL') THEN
            RETURN NEW;
        END IF;
        v_reason := NULLIF(btrim(current_setting('app.immutable_maintenance', true)), '');
        IF v_reason IS NOT NULL THEN
            PERFORM platform.log_immutability_override(
                TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
            );
            RETURN NEW;
        END IF;
        IF v_status IN ('CLOSED', 'CANCELLED') THEN
            RAISE EXCEPTION 'transfer_order in terminal status % is immutable (audited maintenance exception required)', v_status
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        v_new := to_jsonb(NEW);
        v_allowed := ARRAY['status', 'fulfilment_status', 'receipt_status', 'closed_at',
                           'updated_at', 'updated_by', 'version'];
        SELECT ARRAY(SELECT key FROM jsonb_object_keys(v_new) AS key WHERE v_new->key IS DISTINCT FROM v_old->key)
          INTO v_changed;
        IF NOT (v_changed <@ v_allowed) THEN
            RAISE EXCEPTION 'transfer_order identity/quantity fields are immutable after approval (audited maintenance exception required)'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        IF (v_new->>'status') IS DISTINCT FROM v_status AND NOT (
            (v_status = 'APPROVED' AND (v_new->>'status') IN ('FULFILLED', 'CLOSED', 'CANCELLED'))
            OR (v_status = 'FULFILLED' AND (v_new->>'status') IN ('CLOSED', 'CANCELLED'))
        ) THEN
            RAISE EXCEPTION 'invalid transfer_order status transition % -> %', v_status, v_new->>'status'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN NEW;
    END $$;"""

TRANSFER_ORDER_LINE_GUARD = """CREATE OR REPLACE FUNCTION inventory_ledger.guard_transfer_order_line() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        v_reason text;
        v_old jsonb;
        v_new jsonb;
        v_status text;
        v_changed text[];
        v_allowed text[];
    BEGIN
        v_old := to_jsonb(OLD);
        SELECT status INTO v_status
          FROM inventory_ledger.transfer_order
         WHERE tenant_id = (v_old->>'tenant_id')::uuid AND id = (v_old->>'transfer_order_id')::uuid;
        IF TG_OP = 'DELETE' THEN
            IF v_status = 'DRAFT' THEN
                RETURN OLD;
            END IF;
            v_reason := NULLIF(btrim(current_setting('app.immutable_maintenance', true)), '');
            IF v_reason IS NOT NULL THEN
                PERFORM platform.log_immutability_override(
                    TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                    (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
                );
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'transfer_order_line of a non-DRAFT order cannot be deleted (audited maintenance exception required)'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        IF v_status IS NULL OR v_status IN ('DRAFT', 'PENDING_APPROVAL') THEN
            RETURN NEW;
        END IF;
        v_reason := NULLIF(btrim(current_setting('app.immutable_maintenance', true)), '');
        IF v_reason IS NOT NULL THEN
            PERFORM platform.log_immutability_override(
                TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
            );
            RETURN NEW;
        END IF;
        IF v_status IN ('CLOSED', 'CANCELLED') THEN
            RAISE EXCEPTION 'transfer_order_line of a terminal order (%) is immutable (audited maintenance exception required)', v_status
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        v_new := to_jsonb(NEW);
        v_allowed := ARRAY['qty_fulfilled', 'qty_in_transit', 'qty_received', 'qty_closed', 'is_closed',
                           'updated_at', 'updated_by', 'version'];
        SELECT ARRAY(SELECT key FROM jsonb_object_keys(v_new) AS key WHERE v_new->key IS DISTINCT FROM v_old->key)
          INTO v_changed;
        IF NOT (v_changed <@ v_allowed) THEN
            RAISE EXCEPTION 'transfer_order_line identity/qty_requested fields are immutable after approval (audited maintenance exception required)'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN NEW;
    END $$;"""

COST_VARIANCE_GUARD = """CREATE OR REPLACE FUNCTION costing.guard_cost_variance() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        v_reason text;
        v_old jsonb;
        v_new jsonb;
        v_changed text[];
    BEGIN
        v_old := to_jsonb(OLD);
        v_reason := NULLIF(btrim(current_setting('app.immutable_maintenance', true)), '');
        IF TG_OP = 'DELETE' THEN
            IF v_reason IS NOT NULL THEN
                PERFORM platform.log_immutability_override(
                    TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                    (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
                );
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'cost_variance rows are immutable facts; DELETE is not permitted (audited maintenance exception required)'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        IF v_reason IS NOT NULL THEN
            PERFORM platform.log_immutability_override(
                TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP,
                (v_old->>'tenant_id')::uuid, v_old->>'id', v_reason
            );
            RETURN NEW;
        END IF;
        v_new := to_jsonb(NEW);
        SELECT ARRAY(SELECT key FROM jsonb_object_keys(v_new) AS key WHERE v_new->key IS DISTINCT FROM v_old->key)
          INTO v_changed;
        IF (v_old->>'status') = 'OPEN' AND (v_new->>'status') = 'CLOSED'
           AND v_changed <@ ARRAY['status', 'detail', 'updated_at', 'updated_by', 'version'] THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'cost_variance rows are immutable except OPEN -> CLOSED (audited maintenance exception required)'
            USING ERRCODE = 'integrity_constraint_violation';
    END $$;"""


def _replace_reject_mutation() -> None:
    for schema in SCHEMAS_WITH_REJECT_MUTATION:
        op.execute(NEW_REJECT_MUTATION.format(schema=schema))


def _restore_reject_mutation() -> None:
    for schema in SCHEMAS_WITH_REJECT_MUTATION:
        op.execute(OLD_REJECT_MUTATION.format(schema=schema))


def _install_posted_guards() -> None:
    op.execute(PLATFORM_HELPER)
    for schema in ("inventory_ledger", "costing", "counts", "consigned"):
        op.execute(POSTED_DOC_GUARD.format(schema=schema))
    op.execute(TRANSFER_ORDER_GUARD)
    op.execute(TRANSFER_ORDER_LINE_GUARD)
    op.execute(COST_VARIANCE_GUARD)

    triggers = [
        ("inventory_ledger", "inventory_adjustment", "trg_inventory_adjustment_posted_guard", ""),
        ("inventory_ledger", "inventory_worksheet", "trg_inventory_worksheet_posted_guard", ""),
        ("inventory_ledger", "inventory_transfer", "trg_inventory_transfer_posted_guard", ""),
        ("inventory_ledger", "inventory_distribution", "trg_inventory_distribution_posted_guard", ""),
        ("costing", "cogs_adjustment", "trg_cogs_adjustment_posted_guard", ""),
        ("costing", "landed_cost", "trg_landed_cost_posted_guard", ""),
        ("costing", "cost_revaluation", "trg_cost_revaluation_posted_guard", ""),
        ("consigned", "consignment_ownership_transfer", "trg_consignment_transfer_posted_guard", "'vendor_bill_id'"),
    ]
    for schema, table, name, args in triggers:
        op.execute(f'DROP TRIGGER IF EXISTS {name} ON {schema}."{table}"')
        suffix = f" EXECUTE FUNCTION {schema}.guard_posted_document({args})" if args else f" EXECUTE FUNCTION {schema}.guard_posted_document()"
        op.execute(
            f'CREATE TRIGGER {name} BEFORE UPDATE OR DELETE ON {schema}."{table}" FOR EACH ROW{suffix}'
        )
    op.execute('DROP TRIGGER IF EXISTS trg_cost_variance_guard ON costing."cost_variance"')
    op.execute(
        'CREATE TRIGGER trg_cost_variance_guard BEFORE UPDATE OR DELETE ON costing."cost_variance" '
        "FOR EACH ROW EXECUTE FUNCTION costing.guard_cost_variance()"
    )
    op.execute('DROP TRIGGER IF EXISTS trg_transfer_order_guard ON inventory_ledger."transfer_order"')
    op.execute(
        'CREATE TRIGGER trg_transfer_order_guard BEFORE UPDATE OR DELETE ON inventory_ledger."transfer_order" '
        "FOR EACH ROW EXECUTE FUNCTION inventory_ledger.guard_transfer_order()"
    )
    op.execute('DROP TRIGGER IF EXISTS trg_transfer_order_line_guard ON inventory_ledger."transfer_order_line"')
    op.execute(
        'CREATE TRIGGER trg_transfer_order_line_guard BEFORE UPDATE OR DELETE ON inventory_ledger."transfer_order_line" '
        "FOR EACH ROW EXECUTE FUNCTION inventory_ledger.guard_transfer_order_line()"
    )

    # counts.inventory_count: replace the POSTED-only UPDATE guard with the posted-document guard
    # (also covers DELETE and terminal rows; same maintenance exception).
    op.execute('DROP TRIGGER IF EXISTS trg_inventory_count_posted_immutable ON counts."inventory_count"')
    op.execute(
        'CREATE TRIGGER trg_inventory_count_posted_immutable BEFORE UPDATE OR DELETE ON counts."inventory_count" '
        "FOR EACH ROW EXECUTE FUNCTION counts.guard_posted_document()"
    )
    op.execute('DROP FUNCTION IF EXISTS counts.reject_posted_count_change()')


def _restore_count_guard() -> None:
    op.execute('DROP TRIGGER IF EXISTS trg_inventory_count_posted_immutable ON counts."inventory_count"')
    op.execute(
        """
        CREATE OR REPLACE FUNCTION counts.reject_posted_count_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status = 'POSTED' THEN
                RAISE EXCEPTION 'posted inventory_count is immutable (DM-CNT-02/DM-GLOBAL-07)';
            END IF;
            IF OLD.posted_transaction_id IS NOT NULL AND NEW.posted_transaction_id IS DISTINCT FROM OLD.posted_transaction_id THEN
                RAISE EXCEPTION 'posted_transaction_id is immutable (DM-GLOBAL-07)';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    op.execute(
        'CREATE TRIGGER trg_inventory_count_posted_immutable BEFORE UPDATE ON counts."inventory_count" '
        "FOR EACH ROW EXECUTE FUNCTION counts.reject_posted_count_change()"
    )


def _drop_posted_guards() -> None:
    for schema, table, name in [
        ("inventory_ledger", "inventory_adjustment", "trg_inventory_adjustment_posted_guard"),
        ("inventory_ledger", "inventory_worksheet", "trg_inventory_worksheet_posted_guard"),
        ("inventory_ledger", "inventory_transfer", "trg_inventory_transfer_posted_guard"),
        ("inventory_ledger", "inventory_distribution", "trg_inventory_distribution_posted_guard"),
        ("costing", "cogs_adjustment", "trg_cogs_adjustment_posted_guard"),
        ("costing", "landed_cost", "trg_landed_cost_posted_guard"),
        ("costing", "cost_revaluation", "trg_cost_revaluation_posted_guard"),
        ("consigned", "consignment_ownership_transfer", "trg_consignment_transfer_posted_guard"),
    ]:
        op.execute(f'DROP TRIGGER IF EXISTS {name} ON {schema}."{table}"')
    op.execute('DROP TRIGGER IF EXISTS trg_cost_variance_guard ON costing."cost_variance"')
    op.execute('DROP TRIGGER IF EXISTS trg_transfer_order_guard ON inventory_ledger."transfer_order"')
    op.execute('DROP TRIGGER IF EXISTS trg_transfer_order_line_guard ON inventory_ledger."transfer_order_line"')
    for schema, fn in [
        ("inventory_ledger", "guard_posted_document"),
        ("costing", "guard_posted_document"),
        ("counts", "guard_posted_document"),
        ("consigned", "guard_posted_document"),
    ]:
        op.execute(f"DROP FUNCTION IF EXISTS {schema}.{fn}()")
    op.execute("DROP FUNCTION IF EXISTS inventory_ledger.guard_transfer_order()")
    op.execute("DROP FUNCTION IF EXISTS inventory_ledger.guard_transfer_order_line()")
    op.execute("DROP FUNCTION IF EXISTS costing.guard_cost_variance()")


def _retire_columns() -> None:
    op.execute("ALTER TABLE inventory_ledger.inventory_balance_lot DROP CONSTRAINT IF EXISTS ck_balance_lot_committed")
    op.execute("DROP INDEX IF EXISTS inventory_ledger.ix_balance_lot_expiry")
    op.execute("ALTER TABLE inventory_ledger.inventory_balance_lot DROP COLUMN IF EXISTS qty_committed")
    op.execute("ALTER TABLE inventory_ledger.inventory_balance_lot DROP COLUMN IF EXISTS expiry_date")

    op.execute("ALTER TABLE traceability.serial_number DROP CONSTRAINT IF EXISTS ck_serial_number_ck_serial_specific_cost")
    op.execute("ALTER TABLE traceability.serial_number DROP COLUMN IF EXISTS specific_cost")
    op.execute("ALTER TABLE traceability.serial_number DROP COLUMN IF EXISTS customer_ref")
    op.execute("ALTER TABLE traceability.serial_number_history DROP COLUMN IF EXISTS customer_ref")

    op.execute("DROP INDEX IF EXISTS inventory_ledger.uq_transfer_order_posted_txn")
    op.execute("ALTER TABLE inventory_ledger.transfer_order DROP COLUMN IF EXISTS posted_transaction_id")
    op.execute("ALTER TABLE inventory_ledger.transfer_order_line DROP COLUMN IF EXISTS qty_committed")


def _restore_columns() -> None:
    op.execute(
        "ALTER TABLE inventory_ledger.transfer_order_line ADD COLUMN IF NOT EXISTS qty_committed NUMERIC(38,12) NOT NULL DEFAULT 0"
    )
    op.execute("ALTER TABLE inventory_ledger.transfer_order ADD COLUMN IF NOT EXISTS posted_transaction_id uuid")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_transfer_order_posted_txn ON inventory_ledger.transfer_order "
        "(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL"
    )

    op.execute("ALTER TABLE traceability.serial_number_history ADD COLUMN IF NOT EXISTS customer_ref text")
    op.execute("ALTER TABLE traceability.serial_number ADD COLUMN IF NOT EXISTS customer_ref text")
    op.execute("ALTER TABLE traceability.serial_number ADD COLUMN IF NOT EXISTS specific_cost NUMERIC(38,12)")
    op.execute(
        "ALTER TABLE traceability.serial_number ADD CONSTRAINT ck_serial_number_ck_serial_specific_cost "
        "CHECK (specific_cost IS NULL OR specific_cost >= 0)"
    )

    op.execute("ALTER TABLE inventory_ledger.inventory_balance_lot ADD COLUMN IF NOT EXISTS expiry_date date")
    op.execute(
        "ALTER TABLE inventory_ledger.inventory_balance_lot ADD COLUMN IF NOT EXISTS qty_committed NUMERIC(38,12) NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE inventory_ledger.inventory_balance_lot ADD CONSTRAINT ck_balance_lot_committed CHECK (qty_committed >= 0)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_balance_lot_expiry ON inventory_ledger.inventory_balance_lot "
        "(tenant_id, item_id, expiry_date)"
    )


OLD_V17_SQL = """SELECT bl.tenant_id, l.id AS lot_id, l.item_id, i.item_number, i.display_name AS item_name,
       l.lot_number, l.expiry_date, l.is_active,
       bl.location_id, loc.code AS location_code,
       bl.inventory_status_id, st.code AS status_code,
       bl.qty_on_hand, bl.qty_committed, (bl.qty_on_hand - bl.qty_committed) AS qty_available
  FROM traceability.lot l
  LEFT JOIN inventory_ledger.inventory_balance_lot bl
    ON bl.tenant_id = l.tenant_id AND bl.lot_id = l.id
  LEFT JOIN item_master.item i ON i.tenant_id = l.tenant_id AND i.id = l.item_id
  LEFT JOIN traceability.location loc ON loc.tenant_id = bl.tenant_id AND loc.id = bl.location_id
  LEFT JOIN traceability.inventory_status st ON st.tenant_id = bl.tenant_id AND st.id = bl.inventory_status_id
 WHERE l.expiry_date IS NOT NULL"""

OLD_V18_SQL = """SELECT h.tenant_id, h.id AS history_id, h.serial_id, sn.serial_number,
       sn.item_id, i.item_number, i.display_name AS item_name,
       h.inventory_transaction_id AS transaction_id, h.inventory_transaction_line_id AS line_id,
       h.event,
       h.from_location_id, fl.code AS from_location_code,
       h.from_bin_id, h.from_status_id,
       h.to_location_id, tl.code AS to_location_code,
       h.to_bin_id, h.to_status_id, h.ownership, h.customer_ref, h.occurred_at
  FROM traceability.serial_number_history h
  LEFT JOIN traceability.serial_number sn ON sn.tenant_id = h.tenant_id AND sn.id = h.serial_id
  LEFT JOIN item_master.item i ON i.tenant_id = sn.tenant_id AND i.id = sn.item_id
  LEFT JOIN traceability.location fl ON fl.tenant_id = h.tenant_id AND fl.id = h.from_location_id
  LEFT JOIN traceability.location tl ON tl.tenant_id = h.tenant_id AND tl.id = h.to_location_id"""


def _recreate_view(name: str, sql: str) -> None:
    op.execute(f'DROP VIEW IF EXISTS reporting."{name}" CASCADE')
    op.execute(f'CREATE VIEW reporting."{name}" WITH (security_invoker=true) AS {sql}')
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') THEN "
        f"EXECUTE 'GRANT SELECT ON reporting.\"{name}\" TO platform_app'; END IF; END $$;"
    )


def _recreate_views() -> None:
    """Recreate the two reporting views that projected retired columns (V-17 / V-18)."""
    from app.modules.reporting.views import VIEWS

    by_name = {view.name: view for view in VIEWS}
    for view_name in ("v_lot_expiry", "v_serial_history"):
        _recreate_view(view_name, by_name[view_name].sql)


def _drop_affected_views() -> None:
    for name in ("v_lot_expiry", "v_serial_history"):
        op.execute(f'DROP VIEW IF EXISTS reporting."{name}" CASCADE')


def upgrade() -> None:
    # 1. Audited maintenance exception for append-only tables (all six owning schemas).
    _replace_reject_mutation()
    # 2. Posted-document / fact immutability guards + audit helper.
    _install_posted_guards()
    # 3. Reporting views V-17/V-18 project the retired columns: drop before the column DROP.
    _drop_affected_views()
    # 4. Retire unowned legacy columns (W1).
    _retire_columns()
    # 5. Recreate V-17/V-18 without the retired columns.
    _recreate_views()


def downgrade() -> None:
    # 1. Restore columns/indexes/checks (values are not restored).
    _restore_columns()
    # 2. Restore reporting views (old definitions read the restored columns).
    _recreate_view("v_lot_expiry", OLD_V17_SQL)
    _recreate_view("v_serial_history", OLD_V18_SQL)
    # 3. Rebind the count trigger to its old function first, then remove the new guards and
    #    restore the pre-0040 reject_mutation bodies.
    _restore_count_guard()
    _drop_posted_guards()
    _restore_reject_mutation()
    op.execute("DROP FUNCTION IF EXISTS platform.log_immutability_override(text, text, text, uuid, text, text)")
