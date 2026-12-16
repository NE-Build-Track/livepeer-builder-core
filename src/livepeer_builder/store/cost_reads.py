"""Cost reads on one connection, and the snapshot that keeps several of them consistent.

A cost read makes several queries: projections, the jobs none covers, their usage rows and, for
reconciliation, the rows no job claims. Cost sync can commit between any two of them (it matches rows
and stores projections), and a read that mixed states could count a row nowhere (#43 review).
Sync bumps a job's evidence version in the transaction that changes its evidence, and these reads skip
a projection computed from an older version, so even a state between two of sync's commits, or after
a concurrent sync saved an older classification, counts every row once.
``SqlCostSnapshot`` runs every query on one connection inside one transaction that sees a single state:
``REPEATABLE READ`` on PostgreSQL, a read transaction on a SQLite file (WAL). In-memory SQLite has one
connection for everything, so it reads plainly.
"""

import contextlib
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import StaticPool

from livepeer_builder.contracts import Fees, Job, JobCost, UsageRow
from livepeer_builder.store import purged
from livepeer_builder.store import schema as t
from livepeer_builder.store.matching import in_window, jobs_not_covered, projection_current
from livepeer_builder.store.paging import after_job, newest_first
from livepeer_builder.store.pending_costs import read_pending
from livepeer_builder.store.rows import chunks, load_jobs, projection, usage_row


@contextlib.asynccontextmanager
async def snapshot(engine: AsyncEngine) -> AsyncIterator["SqlCostSnapshot"]:
    async with consistent_reads(engine) as conn:
        yield SqlCostSnapshot(conn)


@contextlib.asynccontextmanager
async def consistent_reads(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A connection whose every read sees the same moment of the database."""
    async with engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn = await conn.execution_options(isolation_level="REPEATABLE READ")
            async with conn.begin():
                yield conn
        elif isinstance(engine.sync_engine.pool, StaticPool):
            yield conn  # in-memory: one shared connection, no separate snapshot
        else:
            await conn.exec_driver_sql("BEGIN")  # the snapshot is taken at the first read
            try:
                yield conn
            finally:
                await conn.exec_driver_sql("ROLLBACK")  # read only


class SqlCostSnapshot:
    """The ``CostSnapshot`` reads, all on one connection (see ``snapshot``)."""

    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    async def job_with_projection(self, job_id: UUID) -> tuple[Job, JobCost | None] | None:
        rows = list((await self._conn.execute(select(t.jobs).where(t.jobs.c.id == str(job_id)))).mappings())
        if not rows:
            return None
        [job] = await load_jobs(self._conn, rows)
        return job, await get_projection(self._conn, job_id, fresh=True)

    async def projections_and_unprojected(
        self, tenant_id: str, actor_id: str | None, start: datetime, end: datetime
    ) -> tuple[list[tuple[str, JobCost]], list[Job]]:
        window = in_window(tenant_id, actor_id, start, end)
        stored = (
            select(t.cost_projections, t.jobs.c.app)
            .join(t.jobs, t.jobs.c.id == t.cost_projections.c.job_id)
            .where(*window, projection_current())
        )
        projections = [(row["app"], projection(row)) for row in (await self._conn.execute(stored)).mappings()]
        selected = (
            select(t.jobs.c.id)
            .outerjoin(t.cost_projections, t.cost_projections.c.job_id == t.jobs.c.id)
            .where(*window, jobs_not_covered())
        )
        query = select(t.jobs).where(t.jobs.c.id.in_(selected)).order_by(t.jobs.c.created_at)
        return projections, await load_jobs(self._conn, list((await self._conn.execute(query)).mappings()))

    async def recent_with_projections(
        self, tenant_id: str, actor_id: str | None, limit: int, after: UUID | None = None
    ) -> list[tuple[Job, JobCost | None]]:
        query = select(t.jobs).where(t.jobs.c.tenant_id == tenant_id)
        if actor_id is not None:
            query = query.where(t.jobs.c.actor_id == actor_id)
        if after is not None:  # the next page (ISS-29)
            query = await after_job(self._conn, query, tenant_id, actor_id, after)
        query = newest_first(query).limit(limit)
        jobs = await load_jobs(self._conn, list((await self._conn.execute(query)).mappings()))
        costs: dict[UUID, JobCost] = {}
        if jobs:
            stored = (
                select(t.cost_projections)
                .join(t.jobs, t.jobs.c.id == t.cost_projections.c.job_id)
                .where(t.cost_projections.c.job_id.in_([str(j.id) for j in jobs]), projection_current())
            )
            for row in (await self._conn.execute(stored)).mappings():
                cost = projection(row)
                costs[cost.job_id] = cost
        return [(job, costs.get(job.id)) for job in jobs]

    async def attempt_allocations(self, tenant_id: str, actor_id: str | None) -> dict[tuple[UUID, int], str]:
        """The allocation that paid each attempt of the actor's jobs (the tenant's with no actor), for
        the attempts that record one (#115, C9)."""
        attempts = t.attempts.c
        query = (
            select(attempts.job_id, attempts.number, attempts.allocation_id)
            .join(t.jobs, t.jobs.c.id == attempts.job_id)
            .where(t.jobs.c.tenant_id == tenant_id, attempts.allocation_id.is_not(None))
        )
        if actor_id is not None:
            query = query.where(t.jobs.c.actor_id == actor_id)
        found = await self._conn.execute(query)
        return {(UUID(job_id), number): allocation_id for job_id, number, allocation_id in found}

    async def pending_costs_for(
        self,
        allocation_id: str,
        ended_before: datetime,
        tenant_id: str,
        actor_id: str | None,
        limit: int = 100,
    ) -> tuple[int, list[tuple[UUID, datetime]]]:
        """The overdue pending costs ``allocation_id`` paid for, in this snapshot (ISS-28, D71 Q4)."""
        return await read_pending(self._conn, ended_before, tenant_id, actor_id, limit, allocation_id)

    async def usage_for_payment_sessions(self, payment_session_ids: Sequence[str]) -> list[UsageRow]:
        return await usage_for_payment_sessions(self._conn, payment_session_ids)

    async def unattributed_usage(self, allocation_id: str) -> list[UsageRow]:
        return await unattributed_usage(self._conn, allocation_id)

    async def purged_fees(self, allocation_id: str) -> Fees:
        return await purged.purged_fees(self._conn, allocation_id)


async def get_projection(conn: AsyncConnection, job_id: UUID, *, fresh: bool = False) -> JobCost | None:
    """The stored projection. ``fresh`` leaves out one computed from older evidence than the job's."""
    query = select(t.cost_projections).where(t.cost_projections.c.job_id == str(job_id))
    if fresh:
        query = query.join(t.jobs, t.jobs.c.id == t.cost_projections.c.job_id).where(projection_current())
    row = (await conn.execute(query)).mappings().first()
    return None if row is None else projection(row)


async def usage_for_payment_sessions(
    conn: AsyncConnection, payment_session_ids: Sequence[str]
) -> list[UsageRow]:
    rows: list[UsageRow] = []
    for chunk in chunks(list(payment_session_ids)):
        query = select(t.usage_rows).where(t.usage_rows.c.payment_session_id.in_(chunk))
        rows.extend(usage_row(row) for row in (await conn.execute(query)).mappings())
    return rows


async def unattributed_usage(conn: AsyncConnection, allocation_id: str) -> list[UsageRow]:
    """Applied rows no job claims, kept or purged (``store/purged.py`` says where each row is counted)."""
    query = select(t.usage_rows).where(
        t.usage_rows.c.allocation_id == allocation_id,
        t.usage_rows.c.status == "applied",
        ~purged.attributed(),
        ~purged.counted(),
        ~purged.of_purged_job(),
    )
    return [usage_row(row) for row in (await conn.execute(query)).mappings()]
