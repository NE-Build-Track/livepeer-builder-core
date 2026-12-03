"""Keyset paging over jobs (ISS-29, D72 point 3): newest first by ``(created_at, id)``.

A page continues after the job its cursor names, so jobs created at the same instant are neither skipped
nor repeated, however many there are. The named job is looked up in the same scope as the list (the
tenant, and the actor when the list is one actor's), so a cursor can never reach another list's items,
and one that names a job the list does not hold, another actor's or one retention deleted, is
``InvalidCursor``.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from livepeer_builder.errors import InvalidCursor
from livepeer_builder.store import schema as t

NOT_IN_THE_LIST = "the cursor names no job of this list; list again from the first page"


def newest_first(query: Select[Any]) -> Select[Any]:
    return query.order_by(t.jobs.c.created_at.desc(), t.jobs.c.id.desc())


async def after_job(
    conn: AsyncConnection, query: Select[Any], tenant_id: str, actor_id: str | None, after: UUID
) -> Select[Any]:
    """``query`` narrowed to the jobs after ``after`` in the list's order."""
    anchor = select(t.jobs.c.created_at).where(t.jobs.c.id == str(after), t.jobs.c.tenant_id == tenant_id)
    if actor_id is not None:
        anchor = anchor.where(t.jobs.c.actor_id == actor_id)
    at = (await conn.execute(anchor)).scalar_one_or_none()
    if at is None:
        raise InvalidCursor(NOT_IN_THE_LIST)
    earlier = or_(t.jobs.c.created_at < at, and_(t.jobs.c.created_at == at, t.jobs.c.id < str(after)))
    return query.where(earlier)
