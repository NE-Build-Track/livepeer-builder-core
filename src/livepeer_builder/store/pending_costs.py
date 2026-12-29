"""The ended jobs whose cost is still pending (ISS-28, D71 Q4): ``PendingCostReads`` of the packaged store.

A job's cost is pending once it ended while one of its payment sessions has a charge to come, or may have: the
rule cost classification applies to one job (``services/cost_classes.py``), here as one query over every job
(``store/charges.py``), so health and reconciliation need no live classification pass. The query starts from
the jobs whose cost is open, which have an index of their own.

Classification reads a stored projection that still stands for the job instead of computing it again, so
this does too: a job whose standing projection is not ``pending`` is not pending, whatever its usage rows
say now. ``LPB_RETENTION_USAGE_DAYS`` deletes rows and keeps their jobs (#231 review).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import FromClause, and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from livepeer_builder.store import schema as t
from livepeer_builder.store.charges import waiting
from livepeer_builder.store.evidence import open_and_ended, projection_stands


async def read_pending(
    conn: AsyncConnection,
    ended_before: datetime,
    tenant_id: str | None = None,
    actor_id: str | None = None,
    limit: int = 100,
    allocation_id: str | None = None,
) -> tuple[int, list[tuple[UUID, datetime]]]:
    """How many ended jobs' costs are still pending, ended before ``ended_before``, and the oldest of them.
    With ``allocation_id``, only those whose waiting payment session is on an attempt it paid (#115, C9)."""
    sessions, attempts = t.payment_sessions, t.attempts
    paid: FromClause = sessions
    if allocation_id is not None:
        on_attempt = and_(
            attempts.c.job_id == sessions.c.job_id, attempts.c.number == sessions.c.attempt_number
        )
        paid = sessions.join(attempts, on_attempt)
    still = select(sessions.c.job_id).select_from(paid).where(waiting())
    if allocation_id is not None:
        still = still.where(attempts.c.allocation_id == allocation_id)
    settled = exists().where(
        t.cost_projections.c.job_id == t.jobs.c.id,
        projection_stands(),
        t.cost_projections.c.status != "pending",
    )
    scope = [
        open_and_ended(),
        t.jobs.c.completed_at < ended_before,
        t.jobs.c.id.in_(still.distinct()),
        ~settled,
    ]
    if tenant_id is not None:
        scope.append(t.jobs.c.tenant_id == tenant_id)
    if actor_id is not None:
        scope.append(t.jobs.c.actor_id == actor_id)
    oldest = select(t.jobs.c.id, t.jobs.c.completed_at).where(*scope)
    oldest = oldest.order_by(t.jobs.c.completed_at, t.jobs.c.id).limit(limit)
    count = (await conn.execute(select(func.count()).select_from(t.jobs).where(*scope))).scalar_one()
    listed = [(UUID(row.id), row.completed_at) for row in await conn.execute(oldest)]
    return int(count), listed


class SqlPendingCosts:
    single: AsyncEngine  # one statement, or reads (``store/connections.py``)

    async def pending_costs_ended_before(
        self,
        ended_before: datetime,
        tenant_id: str | None = None,
        actor_id: str | None = None,
        limit: int = 100,
    ) -> tuple[int, list[tuple[UUID, datetime]]]:
        async with self.single.connect() as conn:
            return await read_pending(conn, ended_before, tenant_id, actor_id, limit)
