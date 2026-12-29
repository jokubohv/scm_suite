"""Service-level pagination checks for balances/commitments/counts (no DB)."""

from __future__ import annotations

import uuid

import pytest

from app.core.pagination import decode_offset_cursor
from app.modules.counts.errors import CountsValidationError
from app.modules.counts.service import CountsService
from app.modules.inventory_ledger.documents import LedgerDocuments
from app.modules.inventory_ledger.service import LedgerService


class _FakeLedger(LedgerService):
    def __init__(self, rows: list[dict]) -> None:
        super().__init__(None, uuid.UUID("00000000-0000-0000-0000-000000000001"))  # type: ignore[arg-type]
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []

    async def _all(self, sql: str, **params):  # type: ignore[override]
        self.calls.append((sql, params))
        return self.rows


async def test_balances_returns_next_cursor_and_uses_offset() -> None:
    rows = [{"id": str(uuid.uuid4()), "item_id": "i"} for _ in range(2)]
    ledger = _FakeLedger(rows)
    page = await ledger.balances(limit=1)
    assert len(page["items"]) == 1
    assert page["next_cursor"] is not None
    assert decode_offset_cursor(page["next_cursor"]) == 1
    sql, params = ledger.calls[0]
    assert "OFFSET :offset" in sql and params["offset"] == 0 and params["limit"] == 2

    ledger.rows = rows[:1]
    page2 = await ledger.balances(limit=1, cursor=page["next_cursor"])
    assert page2["next_cursor"] is None
    assert ledger.calls[1][1]["offset"] == 1


class _FakeDocuments(LedgerDocuments):
    def __init__(self, rows: list[dict]) -> None:
        self.tenant_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []

    async def _all(self, sql: str, **params):  # type: ignore[override]
        self.calls.append((sql, params))
        return self.rows


async def test_commitments_returns_next_cursor_and_uses_offset() -> None:
    docs = _FakeDocuments([{"id": "c1"}, {"id": "c2"}])
    page = await docs.list_commitments(limit=1)
    assert page["next_cursor"] is not None and decode_offset_cursor(page["next_cursor"]) == 1
    assert "OFFSET :offset" in docs.calls[0][0]
    assert docs.calls[0][1]["limit"] == 2


class _FakeCountRepo:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def list_counts(self, **kwargs):
        self.calls.append(kwargs)
        return [{"id": "c1"}, {"id": "c2"}]

    async def count_counts(self, **kwargs):
        return 7


async def test_counts_paging_returns_total_count_and_next_cursor() -> None:
    service = object.__new__(CountsService)
    service.repo = _FakeCountRepo()
    page = await service.list_counts(status="OPEN", limit=1)
    assert page["count"] == 7
    assert len(page["items"]) == 1
    assert page["next_cursor"] is not None
    assert service.repo.calls[0]["limit"] == 2 and service.repo.calls[0]["offset"] == 0

    with pytest.raises(CountsValidationError):
        await service.list_counts(status="OPEN", limit=1, cursor="bad-cursor")
