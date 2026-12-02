"""The ended jobs whose cost is still pending (ISS-28, D71 Q4): ``PendingCostReads`` of the packaged store.

A job's cost is pending once it ended while one of its manifests that may have charged (not ``unpaid``)
waits for usage: ``unmatched``, or ``matched`` to a Batteries session no ``applied`` usage row carries yet.
The same rule cost classification applies to one job (``services/cost_classes.py``), here as one query
over every job, so health and reconciliation need no live classification pass.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.store import schema as t
from livepeer_builder.store.matching import ENDED


class SqlPendingCosts:
    engine: AsyncEngine

    async def pending_costs_ended_before(
        self,
        ended_before: datetime,
        tenant_id: str | None = None,
        actor_id: str | None = None,
        limit: int = 100,
    ) -> tuple[int, list[tuple[UUID, datetime]]]:
        sessions, usage = t.payment_sessions, t.usage_rows
        arrived = exists().where(
            usage.c.payment_session_id == sessions.c.payment_session_id, usage.c.status == "applied"
        )
        waiting = (
            select(sessions.c.job_id)
            .where(
                sessions.c.payment_state != "unpaid",
                or_(
                    sessions.c.match_status == "unmatched",
                    and_(sessions.c.match_status == "matched", ~arrived),
                ),
            )
            .distinct()
        )
        scope = [t.jobs.c.state.in_(ENDED), t.jobs.c.completed_at < ended_before, t.jobs.c.id.in_(waiting)]
        if tenant_id is not None:
            scope.append(t.jobs.c.tenant_id == tenant_id)
        if actor_id is not None:
            scope.append(t.jobs.c.actor_id == actor_id)
        oldest = select(t.jobs.c.id, t.jobs.c.completed_at).where(*scope)
        oldest = oldest.order_by(t.jobs.c.completed_at, t.jobs.c.id).limit(limit)
        async with self.engine.connect() as conn:
            count = (await conn.execute(select(func.count()).select_from(t.jobs).where(*scope))).scalar_one()
            listed = [(UUID(row.id), row.completed_at) for row in await conn.execute(oldest)]
        return int(count), listed
