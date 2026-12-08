"""The ended jobs whose cost is still pending (ISS-28, D71 Q4): ``PendingCostReads`` of the packaged store.

A job's cost is pending once it ended while one of its manifests that may have charged (not ``unpaid``)
waits for usage: ``unmatched``, or ``matched`` to a Batteries session no ``applied`` usage row carries yet.
The same rule cost classification applies to one job (``services/cost_classes.py``), here as one query
over every job, so health and reconciliation need no live classification pass.

Classification reads a stored projection that still stands for the job instead of computing it again, so
this does too: a job whose standing projection is not ``pending`` is not pending, whatever its usage rows
say now. ``LPB_RETENTION_USAGE_DAYS`` deletes rows and keeps their jobs (#231 review).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import FromClause, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from livepeer_builder.store import schema as t
from livepeer_builder.store.matching import ENDED, projection_stands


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
    sessions, usage, attempts = t.payment_sessions, t.usage_rows, t.attempts
    arrived = exists().where(
        usage.c.payment_session_id == sessions.c.payment_session_id, usage.c.status == "applied"
    )
    paid: FromClause = sessions
    if allocation_id is not None:
        on_attempt = and_(
            attempts.c.job_id == sessions.c.job_id, attempts.c.number == sessions.c.attempt_number
        )
        paid = sessions.join(attempts, on_attempt)
    waiting = (
        select(sessions.c.job_id)
        .select_from(paid)
        .where(
            sessions.c.payment_state != "unpaid",
            or_(
                sessions.c.match_status == "unmatched",
                and_(sessions.c.match_status == "matched", ~arrived),
            ),
        )
    )
    if allocation_id is not None:
        waiting = waiting.where(attempts.c.allocation_id == allocation_id)
    settled = exists().where(
        t.cost_projections.c.job_id == t.jobs.c.id,
        projection_stands(),
        t.cost_projections.c.status != "pending",
    )
    scope = [
        t.jobs.c.state.in_(ENDED),
        t.jobs.c.completed_at < ended_before,
        t.jobs.c.id.in_(waiting.distinct()),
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
    engine: AsyncEngine

    async def pending_costs_ended_before(
        self,
        ended_before: datetime,
        tenant_id: str | None = None,
        actor_id: str | None = None,
        limit: int = 100,
    ) -> tuple[int, list[tuple[UUID, datetime]]]:
        async with self.engine.connect() as conn:
            return await read_pending(conn, ended_before, tenant_id, actor_id, limit)
