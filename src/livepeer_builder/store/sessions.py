"""Persistent sessions (ISS-27): ``lpb_sessions``, the ``SessionRepo`` of the packaged store."""

from typing import Any
from uuid import UUID

from sqlalchemy import and_, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import SecretRef, Session
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.errors import InvalidCursor
from livepeer_builder.store import schema as t

NOT_IN_THE_LIST = "the cursor names no session of this list; list again from the first page"

LIVE = ("opening", "open")


class SqlSessions:
    single: AsyncEngine  # one statement, or reads (``store/connections.py``)

    async def create_session(self, session: Session) -> None:
        values = _values(session) | {"id": str(session.id), "job_id": str(session.job_id)}
        values |= {"tenant_id": session.tenant_id, "actor_id": session.actor_id, "app": session.app}
        values |= {"created_at": session.created_at}
        async with self.single.begin() as conn:
            await conn.execute(insert(t.sessions).values(values))

    async def get_session(self, session_id: UUID) -> Session | None:
        async with self.single.connect() as conn:
            row = (
                await conn.execute(select(t.sessions).where(t.sessions.c.id == str(session_id)))
            ).mappings()
            found = row.one_or_none()
        return None if found is None else _session(found)

    async def list_sessions(
        self, tenant_id: str, actor_id: str | None, limit: int = 50, after: UUID | None = None
    ) -> list[Session]:
        """Newest first by ``(created_at, id)``; ``after`` continues after that session, looked up in the
        list's own scope (``InvalidCursor`` when the list holds no such session), as the jobs list pages."""
        scope = [t.sessions.c.tenant_id == tenant_id]
        if actor_id is not None:
            scope.append(t.sessions.c.actor_id == actor_id)
        query = select(t.sessions).where(*scope)
        async with self.single.connect() as conn:
            if after is not None:
                anchor = select(t.sessions.c.created_at).where(t.sessions.c.id == str(after), *scope)
                at = (await conn.execute(anchor)).scalar_one_or_none()
                if at is None:
                    raise InvalidCursor(NOT_IN_THE_LIST)
                created, key = t.sessions.c.created_at, t.sessions.c.id
                query = query.where(or_(created < at, and_(created == at, key < str(after))))
            query = query.order_by(t.sessions.c.created_at.desc(), t.sessions.c.id.desc()).limit(limit)
            return [_session(row) for row in (await conn.execute(query)).mappings()]

    async def save_session(self, session: Session, control_secret_ref: SecretRef | None) -> None:
        ref = None if control_secret_ref is None else control_secret_ref.ref
        values = _values(session) | {"control_secret_ref": ref}
        async with self.single.begin() as conn:
            await conn.execute(update(t.sessions).where(t.sessions.c.id == str(session.id)).values(values))

    async def live_sessions(self) -> list[tuple[Session, SecretRef | None]]:
        query = select(t.sessions).where(t.sessions.c.state.in_(LIVE))
        async with self.single.connect() as conn:
            rows = list((await conn.execute(query)).mappings())
        return [(_session(row), _ref(row["control_secret_ref"])) for row in rows]


def _values(session: Session) -> dict[str, Any]:
    return {
        "state": session.state,
        "ending": session.ending,
        "max_duration_s": session.max_duration_s,
        "idle_timeout_s": session.idle_timeout_s,
        "keepalive_path": session.keepalive_path,
        "relay": session.relay,
        "opened_at": session.opened_at,
        "closed_at": session.closed_at,
    }


def _session(row: Any) -> Session:
    return Session(
        id=UUID(row["id"]),
        job_id=UUID(row["job_id"]),
        tenant_id=row["tenant_id"],
        actor_id=row["actor_id"],
        app=row["app"],
        state=row["state"],
        proxy_path=proxy_path(UUID(row["id"])),
        created_at=row["created_at"],
        opened_at=row["opened_at"],
        closed_at=row["closed_at"],
        max_duration_s=row["max_duration_s"],
        idle_timeout_s=row["idle_timeout_s"],
        keepalive_path=row["keepalive_path"],
        relay=row["relay"],
        ending=row["ending"],
    )


def _ref(value: str | None) -> SecretRef | None:
    return None if value is None else SecretRef(ref=value)
