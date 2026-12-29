"""P4-3b provenance completeness gate: real-writer positive + corruption negative tests.

Runs ``tools/provenance_checks.py`` as a separate read-only process against a fresh disposable
Postgres migrated to head:

1. **Real writer positive:** the real WIP manufacturing flow (receipt stock -> release -> issue ->
   complete -> close) plus a real ``TYPE_MIGRATION`` boundary link (ITEM -> ITEM) on existing
   item-master rows. All 11 checks pass (8 gates + 3 report-only) with non-zero scope metrics.
2. **Legacy cutover semantics:** pre-cutover rows (registered source without ``LEDGER_SOURCE``,
   unlinked reversal, unregistered legacy label, unknown/orphan legacy link) are report-only
   (R-01/R-03) and do not fail gates; ``--legacy-before`` override moves the cutover.
3. **Negative corruptions:** post-cutover missing source edge, unlinked reversal, unregistered
   source label, mismatched ledger edge, unknown link family, unknown link endpoint, orphan
   boundary link and a missing registry code each fail exactly their own gate (P-00..P-07).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.tests.integration.provenance._helpers import (
    create_temp_db,
    drop_temp_db,
    resolve_test_dsn,
    run_alembic,
    run_provenance_tool,
)

pytestmark = pytest.mark.integration

GATE_IDS = ["P-00", "P-01", "P-02", "P-03", "P-04", "P-05", "P-06", "P-07"]
REPORT_IDS = ["R-01", "R-02", "R-03"]
LEGACY_AT = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)


def _report(proc: Any) -> dict[str, Any]:
    assert proc.returncode in (0, 1), proc.stderr + proc.stdout
    out = proc.stdout.strip()
    assert out, proc.stderr
    return json.loads(out)


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(row for row in report["checks"] if row["id"] == check_id)


async def _insert_txn(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    sequence: int,
    source_doc_type: str | None = None,
    source_doc_id: uuid.UUID | None = None,
    reversal_of_transaction_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> uuid.UUID:
    txn_id = uuid.uuid4()
    created = created_at or datetime.now(UTC)
    await conn.execute(
        """
        INSERT INTO inventory_ledger.inventory_transaction
            (id, tenant_id, transaction_type, transaction_date, posting_at, ledger_sequence,
             source_doc_type, source_doc_id, reversal_of_transaction_id, currency_code, exchange_rate,
             total_qty_base, total_value_base, created_at, updated_at, version)
        VALUES ($1, $2, 'T-07', DATE '2026-12-26', now(), $3, $4, $5, $6, 'USD', 1, 0, 0, $7, $7, 1)
        """,
        txn_id,
        tenant_id,
        sequence,
        source_doc_type,
        source_doc_id,
        reversal_of_transaction_id,
        created,
    )
    return txn_id


async def _insert_link(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    link_type: str,
    from_type: str,
    from_id: uuid.UUID,
    to_type: str,
    to_id: uuid.UUID,
    qty: Any = None,
    amount_base: Any = None,
    created_at: datetime | None = None,
) -> uuid.UUID:
    link_id = uuid.uuid4()
    created = created_at or datetime.now(UTC)
    await conn.execute(
        """
        INSERT INTO platform.document_link
            (id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base,
             created_at, updated_at, version)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $10, 1)
        """,
        link_id,
        tenant_id,
        link_type,
        from_type,
        from_id,
        to_type,
        to_id,
        qty,
        amount_base,
        created,
    )
    return link_id


async def test_real_writer_pass_legacy_report_only_then_corruption_fails_p00_p07() -> None:
    base_dsn = resolve_test_dsn()
    assert base_dsn, "PROVENANCE_TEST_DSN / TEST_DATABASE_URL required"
    db_name, url = await create_temp_db(base_dsn, prefix="inv_p4_prov_gate")
    engine = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        async_url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        engine = create_async_engine(async_url)
        Session = async_sessionmaker(engine, expire_on_commit=False)

        # ---------------------------------------------------------------- real writer tenant
        from app.tests.integration.manufacturing.test_wip_close_real_ledger import (
            _live,
            _run_wip_flow,
            _seed_component_stock,
        )

        async with Session() as session:
            async with await _live(session) as live:
                await _seed_component_stock(live)
                wip = await _run_wip_flow(live, value_issued="100", value_completed="40")
                closed = await live.client.post(
                    f"/api/v1/work-orders/{wip['work_order_id']}/close", json={}, headers=live.headers
                )
                assert closed.status_code == 200, closed.text
                tenant = uuid.UUID(str(live.world["tenant_id"]))
                world = dict(live.world)
            await session.commit()

        conn = await asyncpg.connect(url)
        try:
            # Real boundary link family on real item-master rows (ITEM -> ITEM TYPE_MIGRATION).
            migration_link_id = await _insert_link(
                conn,
                tenant_id=tenant,
                link_type="TYPE_MIGRATION",
                from_type="ITEM",
                from_id=uuid.UUID(str(world["assembly_item_master_id"])),
                to_type="ITEM",
                to_id=uuid.UUID(str(world["component_item_id"])),
            )
            # Another known family exercised without a real pricing world: a legacy COUPON-like
            # target is not needed; P-05/P-06/P-07 use the known TYPE_MIGRATION mapping above.

            proc = run_provenance_tool(url, "--json", "--tenant", str(tenant), "--label", "real-writer")
            report = _report(proc)
            assert proc.returncode == 0, report["summary"]
            assert [c["id"] for c in report["checks"]] == GATE_IDS + REPORT_IDS
            assert report["summary"]["overall"] == "PASS"
            assert report["summary"]["gates"] == 8 and report["summary"]["gates_passed"] == 8
            assert report["summary"]["gate_failures"] == []
            assert report["read_only"]["enforced"] is True
            assert report["read_only"]["observed_transaction_read_only"] == "on"
            assert report["read_only"]["observed_default_transaction_read_only"] == "on"

            p00 = _check(report, "P-00")
            assert p00["status"] == "PASS" and p00["metrics"]["codes_present"] == 35
            assert p00["metrics"]["missing"] == 0 and p00["metrics"]["unexpected"] == 0
            p01 = _check(report, "P-01")
            assert p01["status"] == "PASS" and p01["metrics"]["violations"] == 0
            assert p01["metrics"]["scope_transactions"] >= 1
            p04 = _check(report, "P-04")
            assert p04["status"] == "PASS" and p04["metrics"]["violations"] == 0
            assert p04["metrics"]["ledger_edges_checked"] >= 1
            p05 = _check(report, "P-05")
            assert p05["status"] == "PASS" and p05["violations"] == 0
            assert p05["metrics"]["links_checked"] >= 1
            p06 = _check(report, "P-06")
            assert p06["status"] == "PASS" and p06["metrics"]["violations"] == 0
            p07 = _check(report, "P-07")
            assert p07["status"] == "PASS" and p07["metrics"]["violations"] == 0
            assert p07["metrics"]["links_checked"] >= 2  # WIP ledger edges + TYPE_MIGRATION
            # The real WIP writer was genuinely referenced (not an empty fixture pass).
            referenced = set(_check(report, "R-02")["metrics"]["active_codes_unreferenced"])
            assert "WIP_TRANSACTION" not in referenced and "TRANSFER_ORDER" in referenced

            # ---------------------------------------------------------------- legacy rows
            original = await conn.fetchval(
                "SELECT id FROM inventory_ledger.inventory_transaction t WHERE t.tenant_id = $1 "
                "AND t.reversal_of_transaction_id IS NULL AND NOT EXISTS ("
                "  SELECT 1 FROM inventory_ledger.inventory_transaction r WHERE r.tenant_id = t.tenant_id "
                "  AND r.reversal_of_transaction_id = t.id) ORDER BY t.ledger_sequence LIMIT 1",
                tenant,
            )
            assert original is not None
            await _insert_txn(
                conn,
                tenant_id=tenant,
                sequence=900001,
                source_doc_type="ITEM_RECEIPT",
                source_doc_id=uuid.uuid4(),
                created_at=LEGACY_AT,
            )
            await _insert_txn(
                conn,
                tenant_id=tenant,
                sequence=900002,
                source_doc_type="LEGACY_FREE_TEXT",
                source_doc_id=uuid.uuid4(),
                created_at=LEGACY_AT,
            )
            await _insert_txn(
                conn,
                tenant_id=tenant,
                sequence=900003,
                source_doc_type="ITEM_RECEIPT",
                source_doc_id=uuid.uuid4(),
                reversal_of_transaction_id=original,
                created_at=LEGACY_AT,
            )
            legacy_link_id = await _insert_link(
                conn,
                tenant_id=tenant,
                link_type="LEGACY_FREE_TEXT",
                from_type="LEGACY_DOC",
                from_id=uuid.uuid4(),
                to_type="INVENTORY_TRANSACTION",
                to_id=uuid.uuid4(),
                created_at=LEGACY_AT,
            )
            proc = run_provenance_tool(url, "--json", "--tenant", str(tenant))
            report = _report(proc)
            assert proc.returncode == 0, report["summary"]
            r01 = _check(report, "R-01")["metrics"]
            assert r01["legacy_unlinked_registered_source_txns"] >= 1
            assert r01["legacy_unlinked_reversal_txns"] >= 1
            assert r01["legacy_unregistered_label_txns"] >= 1
            r03 = _check(report, "R-03")["metrics"]
            assert r03["pre_cutover_links"] >= 1
            assert r03["unknown_link_family_links"] >= 1
            assert r03["bad_endpoint_links"] >= 1
            assert r03["orphan_links"] >= 1

            # ---------------------------------------------------------------- post-cutover corruptions
            txn_p01 = await _insert_txn(
                conn,
                tenant_id=tenant,
                sequence=910001,
                source_doc_type="ITEM_RECEIPT",
                source_doc_id=uuid.uuid4(),
            )
            txn_p03 = await _insert_txn(
                conn,
                tenant_id=tenant,
                sequence=910002,
                source_doc_type="FREE_TEXT_SOURCE",
                source_doc_id=uuid.uuid4(),
            )
            original2 = await conn.fetchval(
                "SELECT id FROM inventory_ledger.inventory_transaction t WHERE t.tenant_id = $1 "
                "AND t.reversal_of_transaction_id IS NULL AND NOT EXISTS ("
                "  SELECT 1 FROM inventory_ledger.inventory_transaction r WHERE r.tenant_id = t.tenant_id "
                "  AND r.reversal_of_transaction_id = t.id) ORDER BY t.ledger_sequence LIMIT 1",
                tenant,
            )
            assert original2 is not None
            txn_p02 = await _insert_txn(
                conn,
                tenant_id=tenant,
                sequence=910003,
                reversal_of_transaction_id=original2,
            )
            # Use a real transaction and a real item as targets so each link isolates one check.
            real_txn = await conn.fetchval(
                "SELECT id FROM inventory_ledger.inventory_transaction WHERE tenant_id = $1 "
                "AND source_doc_type = 'WIP_TRANSACTION' ORDER BY ledger_sequence LIMIT 1",
                tenant,
            )
            assert real_txn is not None
            real_item = uuid.UUID(str(world["component_item_id"]))
            bad_edge_id = await _insert_link(
                conn,
                tenant_id=tenant,
                link_type="LEDGER_SOURCE",
                from_type="ITEM_RECEIPT",
                from_id=uuid.uuid4(),
                to_type="INVENTORY_TRANSACTION",
                to_id=real_txn,
                qty=999,
                amount_base=999,
            )
            bad_family_id = await _insert_link(
                conn,
                tenant_id=tenant,
                link_type="FREE_TEXT_LINK",
                from_type="TRANSFER_ORDER",
                from_id=uuid.uuid4(),
                to_type="INVENTORY_TRANSACTION",
                to_id=real_txn,
            )
            await _insert_link(
                conn,
                tenant_id=tenant,
                link_type="TYPE_MIGRATION",
                from_type="ITEM",
                from_id=real_item,
                to_type="MYSTERY_ENTITY",
                to_id=uuid.uuid4(),
            )
            orphan_link_id = await _insert_link(
                conn,
                tenant_id=tenant,
                link_type="TYPE_MIGRATION",
                from_type="ITEM",
                from_id=uuid.uuid4(),
                to_type="ITEM",
                to_id=uuid.uuid4(),
            )

            # Cutover override: treat everything as legacy -> only P-00 stays a gate (still passes).
            proc = run_provenance_tool(
                url,
                "--json",
                "--tenant",
                str(tenant),
                "--exclude",
                "P-00",
                "--legacy-before",
                "2099-01-01T00:00:00Z",
            )
            report = _report(proc)
            assert proc.returncode == 0, report["summary"]
            assert report["summary"]["gate_failures"] == []

            # Retire one registry code: P-00 must fail; P-01..P-07 corruptions fail their own gates.
            await conn.execute("DELETE FROM platform.source_document_type WHERE code = 'SALES_ORDER'")
            proc = run_provenance_tool(url, "--json", "--tenant", str(tenant), "--label", "corrupt")
            report = _report(proc)
            assert proc.returncode == 1, report["summary"]
            assert report["summary"]["overall"] == "FAIL"
            assert report["summary"]["gate_failures"] == GATE_IDS
            assert report["summary"]["gates_failed"] == 8
            for check_id in GATE_IDS:
                assert _check(report, check_id)["violations"] >= 1, check_id

            assert _check(report, "P-00")["metrics"]["missing"] == 1
            assert _check(report, "P-00")["metrics"]["codes_present"] == 34
            p01 = _check(report, "P-01")
            assert p01["metrics"]["violations"] == 1
            assert str(p01["samples"][0]["transaction_id"]) == str(txn_p01)
            p02 = _check(report, "P-02")
            assert p02["metrics"]["violations"] == 1
            assert str(p02["samples"][0]["transaction_id"]) == str(txn_p02)
            p03 = _check(report, "P-03")
            assert p03["metrics"]["violations"] == 1
            assert str(p03["samples"][0]["transaction_id"]) == str(txn_p03)
            assert p03["samples"][0]["reason"] == "unregistered_source_doc_type"
            p04 = _check(report, "P-04")
            assert p04["metrics"]["violations"] >= 2
            assert {"source_header_mismatch", "source_value_mismatch"} <= set(p04["metrics"]["components"])
            assert str(bad_edge_id) in {str(s["link_id"]) for s in p04["samples"]}
            p05 = _check(report, "P-05")
            assert p05["metrics"]["unknown_link_types"] == ["FREE_TEXT_LINK"]
            assert p05["metrics"]["unknown_links"] >= 1
            assert str(bad_family_id) in {str(s["id"]) for s in p05["samples"]}
            p06 = _check(report, "P-06")
            assert "MYSTERY_ENTITY" in p06["metrics"]["unknown_to_types"]
            assert p06["metrics"]["violations"] >= 1
            assert any(s["to_type"] == "MYSTERY_ENTITY" for s in p06["samples"])
            p07 = _check(report, "P-07")
            assert p07["metrics"]["violations"] >= 1
            assert str(orphan_link_id) in {str(s["id"]) for s in p07["samples"]}
            assert str(legacy_link_id) not in {str(s["id"]) for s in p07["samples"]}  # pre-cutover ignored
            assert str(migration_link_id) not in {str(s["id"]) for s in p07["samples"]}
        finally:
            await conn.close()
    finally:
        if engine is not None:
            await engine.dispose()
        await drop_temp_db(base_dsn, db_name)
