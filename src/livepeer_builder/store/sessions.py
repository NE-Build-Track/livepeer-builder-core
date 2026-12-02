"""Persistent sessions in SQL (``lpb_sessions``): ``SessionRepo`` for ``SqlStore`` (ISS-27)."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import Session, SessionRecord
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.store import schema as t

_UNENDED = ("opening", "open")


class SqlSessions:
    """``SessionRepo`` for ``SqlStore``."""

    engine: AsyncEngine

    async def put_session(self, record: SessionRecord) -> None:
        session = record.session
        values = {
            "job_id": str(session.id),
            "tenant_id": session.tenant_id,
            "actor_id": session.actor_id,
            "app": session.app,
            "state": session.state,
            "ending": session.ending,
            "max_duration_s": session.max_duration_s or 0,
            "idle_timeout_s": session.idle_timeout_s or 0,
            "opened_at": session.opened_at,
            "closed_at": session.closed_at,
            "control_ref": record.control_ref,
        }
        async with self.engine.begin() as conn:
            # paged by its job's creation: the row is written after the job, which it references
            job = select(t.jobs.c.created_at).where(t.jobs.c.id == str(session.id))
            values["created_at"] = (await conn.execute(job)).scalar_one()
            await conn.execute(delete(t.sessions).where(t.sessions.c.job_id == str(session.id)))
            await conn.execute(insert(t.sessions).values(values))

    async def get_session(self, session_id: UUID) -> SessionRecord | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(select(t.sessions).where(t.sessions.c.job_id == str(session_id)))
            ).first()
        return None if row is None else _record(row._mapping)

    async def list_sessions(
        self, tenant_id: str, actor_id: str | None, limit: int = 50, before: datetime | None = None
    ) -> list[SessionRecord]:
        query = select(t.sessions).where(t.sessions.c.tenant_id == tenant_id)
        if actor_id is not None:
            query = query.where(t.sessions.c.actor_id == actor_id)
        if before is not None:
            query = query.where(t.sessions.c.created_at < before)
        query = query.order_by(t.sessions.c.created_at.desc(), t.sessions.c.job_id.desc()).limit(limit)
        async with self.engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        return [_record(row._mapping) for row in rows]

    async def unended_sessions(self) -> list[SessionRecord]:
        query = select(t.sessions).where(t.sessions.c.state.in_(_UNENDED)).order_by(t.sessions.c.created_at)
        async with self.engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        return [_record(row._mapping) for row in rows]


def _record(row: Any) -> SessionRecord:
    session_id = UUID(row["job_id"])
    session = Session(
        id=session_id,
        job_id=session_id,
        tenant_id=row["tenant_id"],
        actor_id=row["actor_id"],
        app=row["app"],
        state=row["state"],
        proxy_path=proxy_path(session_id),
        opened_at=row["opened_at"],
        closed_at=row["closed_at"],
        ending=row["ending"],
        max_duration_s=row["max_duration_s"],
        idle_timeout_s=row["idle_timeout_s"],
    )
    return SessionRecord(session=session, control_ref=row["control_ref"])
