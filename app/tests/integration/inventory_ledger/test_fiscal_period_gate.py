"""M-23 / C-20 fiscal-period gate integration tests (disposable Postgres).

Covers: OPEN period resolution + backdating flag, CLOSED/LOCKED/missing-period rejection,
tenant-flag closed-period correction (earliest later OPEN period, period_shifted), reversal
period rules (original date when OPEN, else earliest OPEN period with original date preserved),
and the repo-default monthly calendar for tenants without an explicit finance calendar.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.tests.integration.inventory_ledger.conftest import seed_world

pytestmark = pytest.mark.integration


async def _period(
    db_session, tenant_id, key: str, start: str, end: str, status: str = "OPEN"
) -> uuid.UUID:
    period_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO platform.fiscal_period (id, tenant_id, period_key, start_date, end_date, status) "
            "VALUES (:id, :tenant, :key, :start, :end, :status)"
        ),
        {
            "id": period_id, "tenant": tenant_id, "key": key,
            "start": date.fromisoformat(start), "end": date.fromisoformat(end), "status": status,
        },
    )
    return period_id


async def _set_period_status(db_session, period_id: uuid.UUID, status: str) -> None:
    await db_session.execute(
        text("UPDATE platform.fiscal_period SET status = :status WHERE id = :id"),
        {"status": status, "id": period_id},
    )


async def _set_shift_flag(db_session, tenant_id, enabled: bool) -> None:
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type) "
            "VALUES (:id, :tenant, 'inventory', 'inventory.post_to_open_period_when_closed', CAST(:value AS jsonb), 'BOOLEAN') "
            "ON CONFLICT ON CONSTRAINT uq_tenant_setting_scope DO UPDATE SET value = EXCLUDED.value"
        ),
        {"id": uuid.uuid4(), "tenant": tenant_id, "value": "true" if enabled else "false"},
    )


def _movement(world, qty: str) -> dict:
    return {
        "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]), "qty": qty,
        "movement_type": "ADJUSTMENT", "source_line_ref": "1",
    }


async def _post(client, world, *, key: str, transaction_date: str, qty: str = "5"):
    return await client.post(
        "/api/v1/inventory-transactions",
        json={"posting_type": "T-07", "transaction_date": transaction_date, "movements": [_movement(world, qty)]},
        headers=world["headers"] | {"Idempotency-Key": key},
    )


async def _txn(db_session, transaction_id: str):
    row = (
        await db_session.execute(
            text("SELECT * FROM inventory_ledger.inventory_transaction WHERE id = :id"),
            {"id": uuid.UUID(str(transaction_id))},
        )
    ).mappings().first()
    assert row is not None
    return row


async def _lines(db_session, transaction_id: str):
    return (
        await db_session.execute(
            text(
                "SELECT * FROM inventory_ledger.inventory_transaction_line "
                "WHERE inventory_transaction_id = :id ORDER BY line_number"
            ),
            {"id": uuid.UUID(str(transaction_id))},
        )
    ).mappings().all()


async def _details(db_session, transaction_id: str):
    return (
        await db_session.execute(
            text(
                "SELECT * FROM inventory_ledger.inventory_transaction_detail "
                "WHERE inventory_transaction_id = :id ORDER BY qty_base, value_base"
            ),
            {"id": uuid.UUID(str(transaction_id))},
        )
    ).mappings().all()


async def _on_hand(db_session, world) -> Decimal:
    value = await db_session.execute(
        text(
            "SELECT COALESCE(SUM(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
            "WHERE tenant_id = :tenant AND item_id = :item"
        ),
        {"tenant": world["tenant_id"], "item": world["item_id"]},
    )
    return Decimal(str(value.scalar_one()))


async def _reverse(client, world, transaction_id: str, *, key: str, reason: str = "fiscal test reversal"):
    return await client.post(
        f"/api/v1/inventory-transactions/{transaction_id}/reverse",
        json={"reason": reason},
        headers=world["headers"] | {"Idempotency-Key": key},
    )


# --------------------------------------------------------------------------- OPEN + backdating


async def test_open_period_is_written_and_backdated_flag_is_consistent(ledger_client, world, db_session):
    tenant = world["tenant_id"]
    october = await _period(db_session, tenant, "2026-10", "2026-10-01", "2026-10-31", "OPEN")

    first = await _post(ledger_client, world, key="fp-open-1", transaction_date="2026-10-23")
    assert first.status_code == 201, first.text
    txn1 = await _txn(db_session, first.json()["transaction_id"])
    assert txn1["fiscal_period_id"] == october
    assert txn1["transaction_date"] == date(2026, 10, 23)
    assert txn1["is_backdated"] is False
    assert txn1["backdated_original_date"] is None
    assert txn1["period_shifted"] is False

    # Earlier than the tenant's latest posted date, still in an OPEN period -> posts + is_backdated.
    earlier = await _post(ledger_client, world, key="fp-backdate-1", transaction_date="2026-10-20", qty="2")
    assert earlier.status_code == 201, earlier.text
    txn2 = await _txn(db_session, earlier.json()["transaction_id"])
    assert txn2["fiscal_period_id"] == october
    assert txn2["transaction_date"] == date(2026, 10, 20)
    assert txn2["is_backdated"] is True
    assert txn2["backdated_original_date"] == date(2026, 10, 20)
    assert txn2["period_shifted"] is False
    lines2 = await _lines(db_session, earlier.json()["transaction_id"])
    assert [line["transaction_date"] for line in lines2] == [date(2026, 10, 20)]
    details2 = await _details(db_session, earlier.json()["transaction_id"])
    assert details2 and all(detail["transaction_date"] == date(2026, 10, 20) for detail in details2)

    # Equal / later than the latest date -> not backdated.
    same = await _post(ledger_client, world, key="fp-open-same", transaction_date="2026-10-23")
    assert same.status_code == 201, same.text
    assert (await _txn(db_session, same.json()["transaction_id"]))["is_backdated"] is False
    later = await _post(ledger_client, world, key="fp-open-later", transaction_date="2026-10-25")
    assert later.status_code == 201, later.text
    txn4 = await _txn(db_session, later.json()["transaction_id"])
    assert txn4["fiscal_period_id"] == october
    assert txn4["is_backdated"] is False and txn4["backdated_original_date"] is None

    # The API exposes the resolved fields; replay returns the same identity.
    fetched = await ledger_client.get(
        f"/api/v1/inventory-transactions/{earlier.json()['transaction_id']}", headers=world["headers"]
    )
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()
    assert body["fiscal_period_id"] == str(october)
    assert body["is_backdated"] is True and body["backdated_original_date"] == "2026-10-20"
    assert body["period_shifted"] is False
    replay = await _post(ledger_client, world, key="fp-backdate-1", transaction_date="2026-10-20", qty="2")
    assert replay.status_code == 201, replay.text
    assert replay.json()["transaction_id"] == earlier.json()["transaction_id"]
    assert replay.json()["fiscal_period_id"] == str(october)
    assert await _on_hand(db_session, world) == Decimal("5") + Decimal("2") + Decimal("5") + Decimal("5")


# --------------------------------------------------------------------------- CLOSED / LOCKED / missing


@pytest.mark.parametrize(
    ("transaction_date", "expected_code", "message_fragment"),
    [
        ("2026-11-05", "FISCAL_PERIOD_CLOSED", "2026-11 is CLOSED"),
        ("2026-12-05", "FISCAL_PERIOD_LOCKED", "2026-12 is LOCKED"),
        ("2027-01-15", "FISCAL_PERIOD_NOT_FOUND", "no fiscal period covers 2027-01-15"),
    ],
)
async def test_closed_locked_and_missing_periods_block_posting(
    ledger_client, world, db_session, transaction_date, expected_code, message_fragment
):
    tenant = world["tenant_id"]
    await _period(db_session, tenant, "2026-10", "2026-10-01", "2026-10-31", "OPEN")
    await _period(db_session, tenant, "2026-11", "2026-11-01", "2026-11-30", "CLOSED")
    await _period(db_session, tenant, "2026-12", "2026-12-01", "2026-12-31", "LOCKED")

    blocked = await _post(ledger_client, world, key=f"fp-block-{transaction_date}", transaction_date=transaction_date)
    assert blocked.status_code == 409, blocked.text
    error = blocked.json()
    assert error["code"] == expected_code, error
    assert message_fragment in error["message"], error
    # Nothing was written: no transaction, no balance row, and the ledger sequence is untouched.
    assert int(await db_session.scalar(text(
        "SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant"
    ), {"tenant": tenant})) == 0
    assert await _on_hand(db_session, world) == 0
    statuses = dict((await db_session.execute(text(
        "SELECT period_key, status FROM platform.fiscal_period WHERE tenant_id = :tenant"
    ), {"tenant": tenant})).all())
    assert statuses == {"2026-10": "OPEN", "2026-11": "CLOSED", "2026-12": "LOCKED"}

    # A later posting into the OPEN October period gets ledger_sequence 1 (no gaps from rejections).
    allowed = await _post(ledger_client, world, key=f"fp-allowed-{transaction_date}", transaction_date="2026-10-15")
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["ledger_sequence"] == 1
    assert (await _txn(db_session, allowed.json()["transaction_id"]))["fiscal_period_id"] is not None


# --------------------------------------------------------------------------- closed-period correction


async def test_overlapping_explicit_periods_are_rejected_as_ambiguous(ledger_client, world, db_session):
    tenant = world["tenant_id"]
    first = await _period(db_session, tenant, "2026-10-A", "2026-10-01", "2026-10-15", "OPEN")
    await _period(db_session, tenant, "2026-10-B", "2026-10-10", "2026-10-31", "OPEN")

    ambiguous = await _post(ledger_client, world, key="fp-ambiguous", transaction_date="2026-10-12")
    assert ambiguous.status_code == 409, ambiguous.text
    assert ambiguous.json()["code"] == "FISCAL_PERIOD_AMBIGUOUS"
    assert "multiple fiscal periods cover 2026-10-12" in ambiguous.json()["message"]
    assert int(await db_session.scalar(text(
        "SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant"
    ), {"tenant": tenant})) == 0

    # A date covered by exactly one period is unambiguous and posts (sequence 1: no gap).
    clear = await _post(ledger_client, world, key="fp-ambiguous-clear", transaction_date="2026-10-05")
    assert clear.status_code == 201, clear.text
    assert clear.json()["ledger_sequence"] == 1
    assert (await _txn(db_session, clear.json()["transaction_id"]))["fiscal_period_id"] == first


async def test_closed_period_correction_shifts_to_earliest_later_open_period(ledger_client, world, db_session):
    tenant = world["tenant_id"]
    await _period(db_session, tenant, "2026-09", "2026-09-01", "2026-09-30", "CLOSED")
    await _period(db_session, tenant, "2026-10", "2026-10-01", "2026-10-31", "CLOSED")
    november = await _period(db_session, tenant, "2026-11", "2026-11-01", "2026-11-30", "OPEN")
    december = await _period(db_session, tenant, "2026-12", "2026-12-01", "2026-12-31", "OPEN")
    await _set_shift_flag(db_session, tenant, True)

    shifted = await _post(ledger_client, world, key="fp-shift-1", transaction_date="2026-10-15")
    assert shifted.status_code == 201, shifted.text
    txn = await _txn(db_session, shifted.json()["transaction_id"])
    # Earliest OPEN period strictly after the requested date -> November (not September/December).
    assert txn["fiscal_period_id"] == november
    assert txn["transaction_date"] == date(2026, 11, 1)
    assert txn["is_backdated"] is True
    assert txn["backdated_original_date"] == date(2026, 10, 15)
    assert txn["period_shifted"] is True
    lines = await _lines(db_session, shifted.json()["transaction_id"])
    assert [line["transaction_date"] for line in lines] == [date(2026, 11, 1)]
    details = await _details(db_session, shifted.json()["transaction_id"])
    assert details and all(detail["transaction_date"] == date(2026, 11, 1) for detail in details)

    # A normal later OPEN posting (Dec) is not backdated.
    later_open = await _post(ledger_client, world, key="fp-shift-open-dec", transaction_date="2026-12-05")
    assert later_open.status_code == 201, later_open.text
    txn_dec = await _txn(db_session, later_open.json()["transaction_id"])
    assert txn_dec["fiscal_period_id"] == december and txn_dec["is_backdated"] is False

    # An OPEN posting earlier than the latest posted date is backdated but NOT period-shifted.
    backdated = await _post(ledger_client, world, key="fp-shift-backdated", transaction_date="2026-11-15")
    assert backdated.status_code == 201, backdated.text
    txn_bd = await _txn(db_session, backdated.json()["transaction_id"])
    assert txn_bd["fiscal_period_id"] == november
    assert txn_bd["transaction_date"] == date(2026, 11, 15)
    assert txn_bd["is_backdated"] is True
    assert txn_bd["backdated_original_date"] == date(2026, 11, 15)
    assert txn_bd["period_shifted"] is False

    # LOCKED is never shifted, even with the flag on.
    await _period(db_session, tenant, "2027-01", "2027-01-01", "2027-01-31", "LOCKED")
    locked = await _post(ledger_client, world, key="fp-shift-locked", transaction_date="2027-01-10")
    assert locked.status_code == 409, locked.text
    assert locked.json()["code"] == "FISCAL_PERIOD_LOCKED"

    # Flag off: a CLOSED target is rejected again.
    await _set_shift_flag(db_session, tenant, False)
    rejected = await _post(ledger_client, world, key="fp-shift-off", transaction_date="2026-10-20")
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "FISCAL_PERIOD_CLOSED"

    # Flag on but no later OPEN period -> explicit closed-period error, nothing written.
    other = await seed_world(db_session, code_prefix="FPCLOSE")
    await _period(db_session, other["tenant_id"], "2026-10", "2026-10-01", "2026-10-31", "CLOSED")
    await _set_shift_flag(db_session, other["tenant_id"], True)
    no_target = await _post(ledger_client, other, key="fp-shift-none", transaction_date="2026-10-15")
    assert no_target.status_code == 409, no_target.text
    assert no_target.json()["code"] == "FISCAL_PERIOD_CLOSED"
    assert "no later OPEN fiscal period" in no_target.json()["message"]
    assert int(await db_session.scalar(text(
        "SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant"
    ), {"tenant": other["tenant_id"]})) == 0


# --------------------------------------------------------------------------- reversal rules (R-06)


async def test_reversal_uses_original_date_when_open_and_shifts_when_closed(ledger_client, world, db_session):
    tenant = world["tenant_id"]
    october = await _period(db_session, tenant, "2026-10", "2026-10-01", "2026-10-31", "OPEN")
    november = await _period(db_session, tenant, "2026-11", "2026-11-01", "2026-11-30", "OPEN")

    posted = await _post(ledger_client, world, key="fp-rev-post-1", transaction_date="2026-10-23")
    assert posted.status_code == 201, posted.text
    reversed_open = await _reverse(ledger_client, world, posted.json()["transaction_id"], key="fp-rev-1")
    assert reversed_open.status_code == 200, reversed_open.text
    rev1 = await _txn(db_session, reversed_open.json()["transaction_id"])
    assert rev1["fiscal_period_id"] == october
    assert rev1["transaction_date"] == date(2026, 10, 23)  # original date, period OPEN
    assert rev1["is_backdated"] is False and rev1["backdated_original_date"] is None
    assert rev1["period_shifted"] is False
    assert rev1["reversal_of_transaction_id"] == uuid.UUID(posted.json()["transaction_id"])
    assert await _on_hand(db_session, world) == 0

    # Post another October transaction, then close October: reversal must move to the earliest OPEN
    # period after the original date and preserve the original date in backdated_original_date.
    second = await _post(ledger_client, world, key="fp-rev-post-2", transaction_date="2026-10-24", qty="3")
    assert second.status_code == 201, second.text
    await _set_period_status(db_session, october, "CLOSED")
    reversed_closed = await _reverse(ledger_client, world, second.json()["transaction_id"], key="fp-rev-2")
    assert reversed_closed.status_code == 200, reversed_closed.text
    rev2 = await _txn(db_session, reversed_closed.json()["transaction_id"])
    assert rev2["fiscal_period_id"] == november
    assert rev2["transaction_date"] == date(2026, 11, 1)
    assert rev2["is_backdated"] is True
    assert rev2["backdated_original_date"] == date(2026, 10, 24)
    assert rev2["period_shifted"] is True
    assert rev2["reversal_of_transaction_id"] == uuid.UUID(second.json()["transaction_id"])
    assert await _on_hand(db_session, world) == 0

    # No OPEN period at/after the original date -> reversal is rejected, nothing is posted.
    lonely = await seed_world(db_session, code_prefix="FPNOREV")
    july = await _period(db_session, lonely["tenant_id"], "2026-07", "2026-07-01", "2026-07-31", "OPEN")
    receipt = await _post(ledger_client, lonely, key="fp-rev-post-3", transaction_date="2026-07-10", qty="4")
    assert receipt.status_code == 201, receipt.text
    await _set_period_status(db_session, july, "CLOSED")
    rejected = await _reverse(ledger_client, lonely, receipt.json()["transaction_id"], key="fp-rev-3")
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "FISCAL_PERIOD_CLOSED"
    assert "cannot reverse" in rejected.json()["message"]
    assert await _on_hand(db_session, lonely) == Decimal("4")
    assert int(await db_session.scalar(text(
        "SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant"
    ), {"tenant": lonely["tenant_id"]})) == 1


# --------------------------------------------------------------------------- default monthly calendar


async def test_unconfigured_tenant_gets_default_monthly_period_and_explicit_calendar_wins(
    ledger_client, world, db_session
):
    tenant = world["tenant_id"]
    first = await _post(ledger_client, world, key="fp-auto-1", transaction_date="2026-10-23")
    assert first.status_code == 201, first.text
    oct_row = (await db_session.execute(text(
        "SELECT id, period_key, start_date, end_date, status FROM platform.fiscal_period "
        "WHERE tenant_id = :tenant AND period_key = 'AUTO-2026-10'"
    ), {"tenant": tenant})).mappings().first()
    assert oct_row is not None
    assert oct_row["status"] == "OPEN"
    assert oct_row["start_date"] == date(2026, 10, 1) and oct_row["end_date"] == date(2026, 10, 31)
    txn = await _txn(db_session, first.json()["transaction_id"])
    assert txn["fiscal_period_id"] == oct_row["id"]
    assert txn["is_backdated"] is False and txn["period_shifted"] is False

    second = await _post(ledger_client, world, key="fp-auto-2", transaction_date="2026-11-05", qty="2")
    assert second.status_code == 201, second.text
    txn2 = await _txn(db_session, second.json()["transaction_id"])
    nov_id = await db_session.scalar(text(
        "SELECT id FROM platform.fiscal_period WHERE tenant_id = :tenant AND period_key = 'AUTO-2026-11'"
    ), {"tenant": tenant})
    assert nov_id is not None and txn2["fiscal_period_id"] == nov_id
    assert txn2["is_backdated"] is False

    # Backdated within the default calendar: earlier OPEN month, flag set, no explicit shift.
    third = await _post(ledger_client, world, key="fp-auto-3", transaction_date="2026-10-01", qty="1")
    assert third.status_code == 201, third.text
    txn3 = await _txn(db_session, third.json()["transaction_id"])
    assert txn3["fiscal_period_id"] == oct_row["id"]
    assert txn3["is_backdated"] is True and txn3["backdated_original_date"] == date(2026, 10, 1)
    assert txn3["period_shifted"] is False

    # Once an EXPLICIT finance calendar exists it wins over AUTO rows: dates it does not cover are
    # rejected (the AUTO rows are ignored), and its OPEN period is used when covered.
    explicit = await _period(db_session, tenant, "FY27-01", "2027-01-01", "2027-01-31", "OPEN")
    uncovered = await _post(ledger_client, world, key="fp-auto-4", transaction_date="2026-12-15")
    assert uncovered.status_code == 409, uncovered.text
    assert uncovered.json()["code"] == "FISCAL_PERIOD_NOT_FOUND"
    covered = await _post(ledger_client, world, key="fp-auto-5", transaction_date="2027-01-10")
    assert covered.status_code == 201, covered.text
    txn5 = await _txn(db_session, covered.json()["transaction_id"])
    assert txn5["fiscal_period_id"] == explicit
    assert txn5["is_backdated"] is False
    # AUTO rows are kept for historical rows (not deleted by precedence).
    assert int(await db_session.scalar(text(
        "SELECT count(*) FROM platform.fiscal_period WHERE tenant_id = :tenant AND period_key LIKE 'AUTO-%'"
    ), {"tenant": tenant})) == 2


async def test_reversal_of_legacy_transaction_without_period_materialises_default_month(
    ledger_client, world, db_session
):
    """A pre-gate row (NULL fiscal_period_id, no AUTO row) in a no-calendar tenant is reversible."""
    tenant = world["tenant_id"]
    txn_id, line_id = uuid.uuid4(), uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, total_qty_base, total_value_base) "
            "VALUES (:id, :tenant, 'T-07', DATE '2026-08-15', 1, 5, 0)"
        ),
        {"id": txn_id, "tenant": tenant},
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction_line "
            "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, inventory_status_id, "
            " qty_uom, qty_base, value_base, movement_type, transaction_date) "
            "VALUES (:id, :tenant, :txn, 1, :item, :location, :status, 1, 5, 0, 'ADJUSTMENT', DATE '2026-08-15')"
        ),
        {
            "id": line_id, "tenant": tenant, "txn": txn_id, "item": world["item_id"],
            "location": world["location_id"], "status": world["status_id"],
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_balance "
            "(id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, qty_on_hand, "
            " qty_committed, qty_on_order, qty_backordered, value_base, created_at, updated_at, version) "
            "VALUES (:id, :tenant, :item, :location, :status, 'OWNED', 'ON_HAND', 5, 0, 0, 0, 0, now(), now(), 1)"
        ),
        {
            "id": uuid.uuid4(), "tenant": tenant, "item": world["item_id"],
            "location": world["location_id"], "status": world["status_id"],
        },
    )
    legacy = await _txn(db_session, str(txn_id))
    assert legacy["fiscal_period_id"] is None

    reversed_resp = await _reverse(ledger_client, world, str(txn_id), key="fp-legacy-rev")
    assert reversed_resp.status_code == 200, reversed_resp.text
    rev = await _txn(db_session, reversed_resp.json()["transaction_id"])
    period_key = await db_session.scalar(
        text("SELECT period_key FROM platform.fiscal_period WHERE id = :id"), {"id": rev["fiscal_period_id"]}
    )
    assert period_key == "AUTO-2026-08"
    assert rev["transaction_date"] == date(2026, 8, 15)
    assert rev["is_backdated"] is False
    assert rev["backdated_original_date"] is None
    assert rev["period_shifted"] is False
    assert await _on_hand(db_session, world) == 0
