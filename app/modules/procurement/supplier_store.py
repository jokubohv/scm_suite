"""Company-bound supplier records. Callers own the transaction and business policy."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Table, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.procurement import tables as t
from app.modules.procurement.errors import InvalidStateTransition, NotFound
from app.modules.procurement.service import ProcurementService

Row = dict[str, Any]
connection, offer, order, sync = t.REVISION_0049_TABLES


def now() -> datetime:
    return datetime.now(UTC)


class SupplierStore:
    def __init__(self, session: AsyncSession, tenant_id: str, actor_id: str | None = None):
        self.db = session
        self.tenant = UUID(tenant_id)
        self.actor = UUID(actor_id) if actor_id else None
        self.procurement = ProcurementService(session, self.tenant)

    def query(self, table: Table):
        return select(table).where(table.c.tenant_id == self.tenant)

    async def lookup(self, table: Table, *, lock: bool = False, **where: Any) -> Row | None:
        query = self.query(table).filter_by(**where)
        result = (await self.db.execute(query.with_for_update() if lock else query)).mappings().one_or_none()
        return dict(result) if result else None

    async def require(self, table: Table, ident: UUID, *, lock: bool = False) -> Row:
        row = await self.lookup(table, id=ident, lock=lock)
        if not row:
            raise NotFound(f"{table.name} not found")
        return row

    async def add(self, table: Table, **values: Any) -> Row:
        statement = (
            insert(table)
            .values(id=uuid4(), tenant_id=self.tenant, created_by=self.actor, updated_by=self.actor, **values)
            .returning(table)
        )
        return dict((await self.db.execute(statement)).mappings().one())

    async def change(self, table: Table, row: Row, **values: Any) -> Row:
        statement = (
            update(table)
            .where(table.c.tenant_id == self.tenant, table.c.id == row["id"], table.c.version == row["version"])
            .values(**values, version=table.c.version + 1, updated_by=self.actor)
            .returning(table)
        )
        result = (await self.db.execute(statement)).mappings().one_or_none()
        if not result:
            raise InvalidStateTransition("Record changed. Reload and retry.", code="STALE_VERSION")
        return dict(result)

    async def audit(self, event: str, table: Table, row: Row) -> None:
        await self.procurement._audit(
            "supplier." + event,
            table.fullname,
            row["id"],
            {"version": row["version"], "status": row.get("status")},
            self.actor,
        )

    async def enabled(self, ident: UUID, *, lock: bool = False) -> Row:
        await self.procurement._require_enabled()
        row = await self.require(connection, ident, lock=lock)
        if row["status"] != "ENABLED" or (await self.require(t.vendor, row["vendor_id"]))["is_inactive"]:
            raise InvalidStateTransition("Supplier connection or vendor is inactive")
        return row

    async def check_version(self, row: Row) -> Row:
        current = await self.enabled(row["id"], lock=True)
        if current["version"] != row["version"]:
            raise InvalidStateTransition("Supplier account changed")
        return current


Factory = async_sessionmaker[AsyncSession]


@asynccontextmanager
async def transaction(tenant_id: str, factory: Factory) -> AsyncIterator[SupplierStore]:
    async with factory.begin() as db:
        await db.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": str(UUID(tenant_id))})
        yield SupplierStore(db, tenant_id)
