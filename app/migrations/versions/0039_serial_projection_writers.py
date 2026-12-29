"""0039 — serial projection writers: bins, IN_TRANSIT, removal position, allocation events (M-18/C-08).

Replaces the 0013 trigger functions that write ``traceability.serial_number`` / ``serial_number_history``
(the 0013 triggers are the only writers; they fire on every ``inventory_transaction_detail`` INSERT and
on commitment-allocation insert/release, so Python cannot intercept them and history is append-only).

Semantics added by this revision
--------------------------------
* **bins**: a serial detail's ``bin_id`` becomes ``serial_number.current_bin_id`` and is written to the
  history row's ``to_bin_id`` (``from_bin_id`` = previous current bin). In-transit and removal events
  have NULL bin; the bin is cleared when the serial leaves its bin/stock (never fabricated).
* **IN_TRANSIT**: T-10 ``TO_FULFILLMENT`` legs put the serial in ``state='IN_TRANSIT'`` at the D-02
  holder = the ``IN_TRANSIT`` line's location (source for DAP, destination for EXW), bin NULL; the
  T-10 source leg also enters IN_TRANSIT (bin cleared) and the following IN_TRANSIT detail moves the
  position to the holder. T-11 ``TO_RECEIPT`` moves through IN_TRANSIT (transit-out) to destination
  on-hand + ``bin_to`` (``AVAILABLE``).
* **removal**: FULFILLED (sales/kit) and removal-only movements (negative adjustment / count variance,
  vendor return, receipt reversal, transfer source leg, ...) clear current location/bin/status; the
  state is ``FULFILLED`` for fulfillment and ``SCRAPPED`` otherwise (no current position). Event names
  stay the existing contract map (``ADJUSTMENT→ADJUSTED``, ``TO_*→MOVED``, ``RETURN/REVERSAL→RETURNED``,
  ``RECEIPT→RECEIVED``, ``FULFILLMENT→FULFILLED``); no new event/state values are added.
* **allocation events**: COMMITTED/RELEASED are non-positioning; they now carry ``to_*`` = current
  position; release only flips ``COMMITTED → AVAILABLE`` and writes a RELEASED event when the serial
  is actually COMMITTED and no active allocation remains (no RELEASED event after FULFILLED/IN_TRANSIT;
  no state clobbering).
* lot expiry guard (TN004), TN001 +/-1 and TN003 numbered-detail guards are preserved unchanged.

No tables/columns/constraints/indexes change; the oracle catalog is unchanged except the head revision.
Downgrade restores the exact 0013 function bodies (triggers stay bound to the same function names).
"""

from __future__ import annotations

from alembic import op

revision = "0039_serial_projection_writers"
down_revision = "0038_import_batch_links"
branch_labels = None
depends_on = None

SCHEMA = "traceability"

NEW_SYNC_SERIAL_FROM_LEDGER = r"""CREATE OR REPLACE FUNCTION traceability.sync_serial_from_ledger() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            line RECORD;
            identity RECORD;
            new_state text;
            history_event text;
            new_location uuid;
            new_bin uuid;
            new_status uuid;
            new_ownership text;
            qty numeric;
        BEGIN
            SELECT l.item_id, l.movement_type, l.movement_direction, l.location_id, l.inventory_status_id,
                   l.ownership, l.transaction_date, l.qty_class, it.requires_numbering
              INTO line
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction tx
                ON tx.tenant_id = l.tenant_id AND tx.id = l.inventory_transaction_id
              LEFT JOIN item_master.item i ON i.tenant_id = l.tenant_id AND i.id = l.item_id
              LEFT JOIN item_master.item_type_definition it ON it.tenant_id = i.tenant_id AND it.id = i.item_type_id
             WHERE l.tenant_id = NEW.tenant_id AND l.id = NEW.inventory_transaction_line_id;
            qty := NEW.qty_base;
            IF NEW.serial_id IS NOT NULL THEN
                IF abs(qty) <> 1 THEN
                    RAISE EXCEPTION 'TN001: serialized detail qty must be +/-1 (got %)', qty
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
                SELECT * INTO identity FROM traceability.serial_number
                 WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id FOR UPDATE;
                IF identity IS NULL THEN
                    RAISE EXCEPTION 'TN003: serial identity is required for a numbered posting'
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
                -- Lifecycle event follows the declared movement->event map; unknown/transfer movements
                -- are MOVED. ADJUSTMENT/COUNT_VARIANCE stay ADJUSTED even when the serial is removed.
                history_event := CASE upper(coalesce(line.movement_type, ''))
                    WHEN 'RECEIPT' THEN 'RECEIVED'
                    WHEN 'CONSIGNED_RECEIPT' THEN 'RECEIVED'
                    WHEN 'ASSEMBLY_BUILD' THEN 'RECEIVED'
                    WHEN 'WIP_COMPLETION' THEN 'RECEIVED'
                    WHEN 'RETURN' THEN 'RETURNED'
                    WHEN 'REVERSAL' THEN 'RETURNED'
                    WHEN 'ASSEMBLY_UNBUILD' THEN 'RETURNED'
                    WHEN 'FULFILLMENT' THEN 'FULFILLED'
                    WHEN 'KIT_FULFILLMENT' THEN 'FULFILLED'
                    WHEN 'ADJUSTMENT' THEN 'ADJUSTED'
                    WHEN 'WORKSHEET' THEN 'ADJUSTED'
                    WHEN 'COUNT_VARIANCE' THEN 'ADJUSTED'
                    WHEN 'CONSIGNED_ADJUST' THEN 'ADJUSTED'
                    ELSE 'MOVED'
                END;
                -- Default target position: the line location, detail bin, detail status, ownership.
                new_location := line.location_id;
                new_bin := NEW.bin_id;
                new_status := coalesce(NEW.inventory_status_id, line.inventory_status_id);
                new_ownership := coalesce(NEW.ownership, line.ownership);
                IF history_event = 'FULFILLED' THEN
                    -- Sales/kit fulfillment: the serial leaves tracked stock; no current position.
                    new_state := 'FULFILLED';
                    new_location := NULL;
                    new_bin := NULL;
                    new_status := NULL;
                ELSIF line.qty_class = 'IN_TRANSIT' THEN
                    -- T-10 in-transit leg (qty +1) / T-11 transit-out leg (qty -1). The serial is held
                    -- at the D-02 in-transit holder = the IN_TRANSIT line's location (source DAP /
                    -- destination EXW) with no bin while in transit.
                    new_state := 'IN_TRANSIT';
                    new_bin := NULL;
                ELSIF upper(coalesce(line.movement_type, '')) = 'TO_FULFILLMENT' AND qty < 0 THEN
                    -- T-10 source leg: the serial leaves source on-hand for in-transit; the following
                    -- IN_TRANSIT detail moves the current position to the D-02 holder.
                    new_state := 'IN_TRANSIT';
                    new_bin := NULL;
                ELSIF qty > 0 THEN
                    -- Receipt / return / positive adjustment / transfer or status/bin destination leg.
                    new_state := 'AVAILABLE';
                ELSE
                    -- Removal from tracked stock (negative adjustment/count variance, vendor return,
                    -- receipt reversal, transfer source leg): no current position. SCRAPPED is the
                    -- repo's only removal state (the enum has no REMOVED; no ledger movement emits an
                    -- explicit SCRAPPED event, so a NULL to_location_id also means removal).
                    new_state := 'SCRAPPED';
                    new_location := NULL;
                    new_bin := NULL;
                    new_status := NULL;
                END IF;
                PERFORM set_config('traceability.projection_write', 'on', true);
                UPDATE traceability.serial_number
                   SET state = new_state,
                       current_location_id = new_location,
                       current_bin_id = new_bin,
                       current_status_id = new_status,
                       ownership = new_ownership,
                       last_transaction_id = NEW.inventory_transaction_id,
                       updated_at = now(),
                       version = version + 1
                 WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id;
                PERFORM set_config('traceability.projection_write', 'off', true);
                INSERT INTO traceability.serial_number_history
                    (id, tenant_id, serial_id, inventory_transaction_id, inventory_transaction_line_id,
                     event, from_location_id, from_bin_id, from_status_id, to_location_id, to_bin_id, to_status_id,
                     ownership, occurred_at)
                VALUES
                    (gen_random_uuid(), NEW.tenant_id, NEW.serial_id, NEW.inventory_transaction_id,
                     NEW.inventory_transaction_line_id, history_event,
                     identity.current_location_id, identity.current_bin_id, identity.current_status_id,
                     new_location, new_bin, new_status, new_ownership, clock_timestamp());
            ELSIF NEW.lot_id IS NOT NULL THEN
                IF qty < 0 AND EXISTS (
                    SELECT 1 FROM traceability.lot l
                     WHERE l.tenant_id = NEW.tenant_id AND l.id = NEW.lot_id
                       AND l.expiry_date IS NOT NULL AND l.expiry_date < line.transaction_date
                ) AND COALESCE(
                    (SELECT (ts.value #>> '{}')::boolean FROM platform.tenant_setting ts
                      WHERE ts.tenant_id = NEW.tenant_id AND ts.namespace = 'inventory'
                        AND ts.key = 'numbered.require_expiry_for_fefo'), true) THEN
                    RAISE EXCEPTION 'TN004: expired lot cannot be issued (DM-TRACE-05)'
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
            ELSIF line.requires_numbering THEN
                RAISE EXCEPTION 'TN003: lot/serial detail is required for a numbered item'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END $$;"""

OLD_SYNC_SERIAL_FROM_LEDGER = r"""CREATE OR REPLACE FUNCTION traceability.sync_serial_from_ledger() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            line RECORD;
            identity RECORD;
            new_state text;
            history_event text;
            qty numeric;
        BEGIN
            SELECT l.item_id, l.movement_type, l.movement_direction, l.location_id, l.inventory_status_id,
                   l.ownership, l.transaction_date, it.requires_numbering
              INTO line
              FROM inventory_ledger.inventory_transaction_line l
              JOIN inventory_ledger.inventory_transaction tx
                ON tx.tenant_id = l.tenant_id AND tx.id = l.inventory_transaction_id
              LEFT JOIN item_master.item i ON i.tenant_id = l.tenant_id AND i.id = l.item_id
              LEFT JOIN item_master.item_type_definition it ON it.tenant_id = i.tenant_id AND it.id = i.item_type_id
             WHERE l.tenant_id = NEW.tenant_id AND l.id = NEW.inventory_transaction_line_id;
            qty := NEW.qty_base;
            IF NEW.serial_id IS NOT NULL THEN
                IF abs(qty) <> 1 THEN
                    RAISE EXCEPTION 'TN001: serialized detail qty must be +/-1 (got %)', qty
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
                SELECT * INTO identity FROM traceability.serial_number
                 WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id FOR UPDATE;
                IF identity IS NULL THEN
                    RAISE EXCEPTION 'TN003: serial identity is required for a numbered posting'
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
                SELECT CASE
                    WHEN line.movement_type IN ('FULFILLMENT','KIT_FULFILLMENT') THEN 'FULFILLED'
                    WHEN qty > 0 THEN 'AVAILABLE'
                    WHEN identity.state = 'UNKNOWN' THEN 'AVAILABLE'
                    ELSE identity.state
                END INTO new_state;
                history_event := CASE
                    WHEN qty > 0 AND identity.state = 'UNKNOWN' THEN 'RECEIVED'
                    WHEN qty > 0 THEN 'RETURNED'
                    WHEN line.movement_type IN ('FULFILLMENT','KIT_FULFILLMENT') THEN 'FULFILLED'
                    WHEN line.movement_type IN ('ADJUSTMENT','COUNT_VARIANCE') THEN 'ADJUSTED'
                    ELSE 'MOVED'
                END;
                PERFORM set_config('traceability.projection_write', 'on', true);
                UPDATE traceability.serial_number
                   SET state = new_state,
                       current_location_id = line.location_id,
                       current_status_id = line.inventory_status_id,
                       ownership = line.ownership,
                       last_transaction_id = NEW.inventory_transaction_id,
                       updated_at = now(),
                       version = version + 1
                 WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id;
                PERFORM set_config('traceability.projection_write', 'off', true);
                INSERT INTO traceability.serial_number_history
                    (id, tenant_id, serial_id, inventory_transaction_id, inventory_transaction_line_id,
                     event, from_location_id, from_status_id, to_location_id, to_status_id, ownership, occurred_at)
                VALUES
                    (gen_random_uuid(), NEW.tenant_id, NEW.serial_id, NEW.inventory_transaction_id,
                     NEW.inventory_transaction_line_id, history_event, identity.current_location_id,
                     identity.current_status_id, line.location_id, line.inventory_status_id, line.ownership, clock_timestamp());
            ELSIF NEW.lot_id IS NOT NULL THEN
                IF qty < 0 AND EXISTS (
                    SELECT 1 FROM traceability.lot l
                     WHERE l.tenant_id = NEW.tenant_id AND l.id = NEW.lot_id
                       AND l.expiry_date IS NOT NULL AND l.expiry_date < line.transaction_date
                ) AND COALESCE(
                    (SELECT (ts.value #>> '{}')::boolean FROM platform.tenant_setting ts
                      WHERE ts.tenant_id = NEW.tenant_id AND ts.namespace = 'inventory'
                        AND ts.key = 'numbered.require_expiry_for_fefo'), true) THEN
                    RAISE EXCEPTION 'TN004: expired lot cannot be issued (DM-TRACE-05)'
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
            ELSIF line.requires_numbering THEN
                RAISE EXCEPTION 'TN003: lot/serial detail is required for a numbered item'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END $$;"""

NEW_SYNC_SERIAL_FROM_COMMITMENT = r"""CREATE OR REPLACE FUNCTION traceability.sync_serial_from_commitment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            identity RECORD;
        BEGIN
            IF NEW.serial_id IS NULL THEN
                RETURN NEW;
            END IF;
            IF NEW.qty <> 1 THEN
                RAISE EXCEPTION 'TN001: a serialized commitment allocation must be exactly one unit'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            SELECT * INTO identity FROM traceability.serial_number
             WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id FOR UPDATE;
            IF identity IS NULL THEN
                RAISE EXCEPTION 'TN003: serial identity is required for a commitment allocation'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            PERFORM set_config('traceability.projection_write', 'on', true);
            UPDATE traceability.serial_number
               SET state = 'COMMITTED', updated_at = now(), version = version + 1
             WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id;
            PERFORM set_config('traceability.projection_write', 'off', true);
            -- COMMITTED is an allocation (non-positioning) event: it never moves location/bin/status.
            INSERT INTO traceability.serial_number_history
                (id, tenant_id, serial_id, event, from_location_id, from_bin_id, from_status_id,
                 to_location_id, to_bin_id, to_status_id, ownership, occurred_at)
            VALUES
                (gen_random_uuid(), NEW.tenant_id, NEW.serial_id, 'COMMITTED',
                 identity.current_location_id, identity.current_bin_id, identity.current_status_id,
                 identity.current_location_id, identity.current_bin_id, identity.current_status_id,
                 identity.ownership, clock_timestamp());
            RETURN NEW;
        END $$;"""

OLD_SYNC_SERIAL_FROM_COMMITMENT = r"""CREATE OR REPLACE FUNCTION traceability.sync_serial_from_commitment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            identity RECORD;
        BEGIN
            IF NEW.serial_id IS NULL THEN
                RETURN NEW;
            END IF;
            IF NEW.qty <> 1 THEN
                RAISE EXCEPTION 'TN001: a serialized commitment allocation must be exactly one unit'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            SELECT * INTO identity FROM traceability.serial_number
             WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id FOR UPDATE;
            IF identity IS NULL THEN
                RAISE EXCEPTION 'TN003: serial identity is required for a commitment allocation'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            PERFORM set_config('traceability.projection_write', 'on', true);
            UPDATE traceability.serial_number
               SET state = 'COMMITTED', updated_at = now(), version = version + 1
             WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id;
            PERFORM set_config('traceability.projection_write', 'off', true);
            INSERT INTO traceability.serial_number_history
                (id, tenant_id, serial_id, event, from_location_id, from_status_id, ownership, occurred_at)
            VALUES
                (gen_random_uuid(), NEW.tenant_id, NEW.serial_id, 'COMMITTED',
                 identity.current_location_id, identity.current_status_id, identity.ownership, clock_timestamp());
            RETURN NEW;
        END $$;"""

NEW_RELEASE_SERIAL_FROM_COMMITMENT = r"""CREATE OR REPLACE FUNCTION traceability.release_serial_from_commitment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            active_count integer;
            identity RECORD;
        BEGIN
            IF NEW.serial_id IS NULL OR NEW.released_at IS NULL OR OLD.released_at IS NOT NULL THEN
                RETURN NEW;
            END IF;
            SELECT count(*) INTO active_count FROM inventory_ledger.inventory_commitment_allocation a
             WHERE a.tenant_id = NEW.tenant_id AND a.serial_id = NEW.serial_id
               AND a.released_at IS NULL AND a.allocation_seq <> NEW.allocation_seq;
            IF active_count = 0 THEN
                SELECT * INTO identity FROM traceability.serial_number
                 WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id FOR UPDATE;
                -- Only a COMMITTED serial is released back to AVAILABLE. FULFILLED / IN_TRANSIT /
                -- SCRAPPED serials keep their state and get no RELEASED event (e.g. the allocation is
                -- retired after the fulfillment detail already moved the serial to FULFILLED).
                IF identity.id IS NOT NULL AND identity.state = 'COMMITTED' THEN
                    PERFORM set_config('traceability.projection_write', 'on', true);
                    UPDATE traceability.serial_number
                       SET state = 'AVAILABLE', updated_at = now(), version = version + 1
                     WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id;
                    PERFORM set_config('traceability.projection_write', 'off', true);
                    -- RELEASED is an allocation (non-positioning) event: position is unchanged.
                    INSERT INTO traceability.serial_number_history
                        (id, tenant_id, serial_id, event, from_location_id, from_bin_id, from_status_id,
                         to_location_id, to_bin_id, to_status_id, ownership, occurred_at)
                    VALUES
                        (gen_random_uuid(), NEW.tenant_id, NEW.serial_id, 'RELEASED',
                         identity.current_location_id, identity.current_bin_id, identity.current_status_id,
                         identity.current_location_id, identity.current_bin_id, identity.current_status_id,
                         identity.ownership, clock_timestamp());
                END IF;
            END IF;
            RETURN NEW;
        END $$;"""

OLD_RELEASE_SERIAL_FROM_COMMITMENT = r"""CREATE OR REPLACE FUNCTION traceability.release_serial_from_commitment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            active_count integer;
            identity RECORD;
        BEGIN
            IF NEW.serial_id IS NULL OR NEW.released_at IS NULL OR OLD.released_at IS NOT NULL THEN
                RETURN NEW;
            END IF;
            SELECT count(*) INTO active_count FROM inventory_ledger.inventory_commitment_allocation a
             WHERE a.tenant_id = NEW.tenant_id AND a.serial_id = NEW.serial_id
               AND a.released_at IS NULL AND a.allocation_seq <> NEW.allocation_seq;
            IF active_count = 0 THEN
                SELECT * INTO identity FROM traceability.serial_number
                 WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id FOR UPDATE;
                PERFORM set_config('traceability.projection_write', 'on', true);
                UPDATE traceability.serial_number
                   SET state = 'AVAILABLE', updated_at = now(), version = version + 1
                 WHERE tenant_id = NEW.tenant_id AND id = NEW.serial_id AND state = 'COMMITTED';
                PERFORM set_config('traceability.projection_write', 'off', true);
                INSERT INTO traceability.serial_number_history
                    (id, tenant_id, serial_id, event, from_location_id, from_status_id, ownership, occurred_at)
                VALUES
                    (gen_random_uuid(), NEW.tenant_id, NEW.serial_id, 'RELEASED',
                     identity.current_location_id, identity.current_status_id, identity.ownership, clock_timestamp());
            END IF;
            RETURN NEW;
        END $$;"""


def _triggers_sql() -> list[str]:
    """(Re)bind the 0013 triggers to the replaced functions (idempotent; same names/tables)."""
    return [
        "DROP TRIGGER IF EXISTS trg_numbered_detail_sync ON inventory_ledger.inventory_transaction_detail",
        "CREATE TRIGGER trg_numbered_detail_sync AFTER INSERT ON inventory_ledger.inventory_transaction_detail "
        "FOR EACH ROW EXECUTE FUNCTION traceability.sync_serial_from_ledger()",
        "DROP TRIGGER IF EXISTS trg_numbered_allocation_sync ON inventory_ledger.inventory_commitment_allocation",
        "CREATE TRIGGER trg_numbered_allocation_sync AFTER INSERT ON inventory_ledger.inventory_commitment_allocation "
        "FOR EACH ROW EXECUTE FUNCTION traceability.sync_serial_from_commitment()",
        "DROP TRIGGER IF EXISTS trg_numbered_allocation_release ON inventory_ledger.inventory_commitment_allocation",
        "CREATE TRIGGER trg_numbered_allocation_release AFTER UPDATE OF released_at "
        "ON inventory_ledger.inventory_commitment_allocation "
        "FOR EACH ROW EXECUTE FUNCTION traceability.release_serial_from_commitment()",
    ]


def upgrade() -> None:
    # CREATE OR REPLACE keeps the function OIDs, so the 0013 triggers stay bound; re-creating the
    # triggers is guarded/idempotent and also repairs a DB where a trigger was manually dropped.
    op.execute(NEW_SYNC_SERIAL_FROM_LEDGER)
    op.execute(NEW_SYNC_SERIAL_FROM_COMMITMENT)
    op.execute(NEW_RELEASE_SERIAL_FROM_COMMITMENT)
    for statement in _triggers_sql():
        op.execute(statement)


def downgrade() -> None:
    # Exact 0013 shapes (old trigger semantics, no bins/IN_TRANSIT). Triggers remain bound by name.
    op.execute(OLD_SYNC_SERIAL_FROM_LEDGER)
    op.execute(OLD_SYNC_SERIAL_FROM_COMMITMENT)
    op.execute(OLD_RELEASE_SERIAL_FROM_COMMITMENT)
