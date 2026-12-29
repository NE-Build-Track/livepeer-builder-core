"""Reading the event log and deleting its oldest part (ISS-46, D75): ``EventRepo`` for ``SqlStore``.
``store/events.py`` writes it."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import Select, delete, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import EngineEvent
from livepeer_builder.protocols import LoggedEvents
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import CHUNK


class SqlEvents:
    engine: AsyncEngine  # a transaction of several statements
    single: AsyncEngine  # one statement, or reads (``store/connections.py``)

    async def events_after(
        self, tenant_id: str, actor_id: str | None, cursor: int, limit: int
    ) -> LoggedEvents:
        """One statement, because on PostgreSQL two are two snapshots: a purge committing between a read of
        the floor and a read of the page would delete events that the page then skips, and nobody would
        be told. The joins are outer, so an empty page still says where the log stands."""
        log = t.events.c
        scope = [log.tenant_id == tenant_id]
        if actor_id is not None:
            scope.append(log.actor_id == actor_id)
        found = select(t.events).where(*scope, log.sequence > cursor).order_by(log.sequence).limit(limit)
        page = found.subquery("page")
        scoped_head = select(func.max(log.sequence)).where(*scope).scalar_subquery()
        state = (
            t.event_floor.c.floor.label("log_floor"),
            t.event_log.c.epoch.label("log_epoch"),
            scoped_head.label("log_scoped_head"),
        )
        joined = t.event_floor.join(t.event_log, true()).outerjoin(page, true())
        query = select(*state, page).select_from(joined).order_by(page.c.sequence)
        async with self.single.connect() as conn:
            rows = (await conn.execute(query)).mappings().all()
        if not rows:
            raise RuntimeError("the event log has no counter row: the database was not migrated")
        first = rows[0]
        return LoggedEvents(
            events=tuple(
                EngineEvent.model_validate({name: row[name] for name in EngineEvent.model_fields})
                for row in rows
                if row["sequence"] is not None
            ),
            floor=first["log_floor"],
            scoped_head=first["log_scoped_head"] or 0,
            epoch=first["log_epoch"],
        )

    async def new_epoch(self) -> str:
        epoch = str(uuid4())
        async with self.single.begin() as conn:
            await conn.execute(update(t.event_log).values(epoch=epoch))
        return epoch

    async def purge_events(self, before: datetime) -> int:
        """A prefix goes: every event up to the highest sequence older than ``before``, so what is left has
        no holes although times need not follow sequences. In chunks, as every purge (``store/retention.py``),
        and each raises the floor in the transaction that deletes it, so a reader is told of exactly what is
        gone. It touches neither the counter nor a job: on PostgreSQL no writer waits for it."""
        log, floor = t.events.c.sequence, t.event_floor.c.floor
        last = await self._number(select(func.max(log)).where(t.events.c.occurred_at < before))
        if last is None:
            return 0
        batch = select(log).where(log <= last).order_by(log).limit(CHUNK).subquery()
        deleted = 0
        # read apart from the transaction, which starts with a write: SQLite would refuse it otherwise
        while (upto := await self._number(select(func.max(batch.c.sequence)))) is not None:
            async with self.engine.begin() as conn:
                await conn.execute(update(t.event_floor).where(floor < upto).values(floor=upto))
                deleted += (await conn.execute(delete(t.events).where(log <= upto))).rowcount
        return deleted

    async def _number(self, query: Select[Any]) -> int | None:
        async with self.single.connect() as conn:
            found: int | None = (await conn.execute(query)).scalar_one()
        return found
