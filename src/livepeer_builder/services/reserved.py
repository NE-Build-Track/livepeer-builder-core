"""Services defined in M2 and implemented later, or held by a decision. They fail loudly, never silently.

Each checks the caller's permission before it answers 501 (ISS-29, decision 2), as ``JobService.result``
did while results were reserved: a caller with no right to the feature learns nothing of its state. The
policy is the engine's final one: ``assemble`` binds each placeholder to it (``checked_by``), so a
decorated policy reaches these as it reaches every service.
"""

from collections.abc import Sequence
from uuid import UUID

from livepeer_builder.contracts import (
    ActorContext,
    EventPage,
    Operation,
    ProxiedRequest,
    ResourceRef,
    Session,
    SessionRequest,
)
from livepeer_builder.errors import NotImplementedInMilestone
from livepeer_builder.protocols import AccessPolicy, ProxiedReply, SessionSocket


class ReservedEventFeed:
    """EventFeed placeholder: versioned events with a retention window and 410 on an expired cursor.
    Held, with no milestone: the M3 scope decision of 21 October 2026 (item 4), kept for M3 by D60."""

    def __init__(self, policy: AccessPolicy | None = None) -> None:
        self._policy = policy

    def checked_by(self, policy: AccessPolicy) -> "ReservedEventFeed":
        return ReservedEventFeed(policy)

    async def after(self, actor: ActorContext, cursor: int, limit: int = 500) -> EventPage:
        del cursor, limit
        if self._policy is not None:
            self._policy.check(
                actor, Operation.EVENTS_READ, ResourceRef(kind="job", tenant_id=actor.tenant_id)
            )
        raise NotImplementedInMilestone(
            "the engine events feed",
            "held",
            "ISS-18",
            held_by="the M3 scope decision of 21 October 2026 (item 4, D60)",
        )


class ReservedSessions:
    """SessionManager placeholder, for an engine that cannot hold persistent sessions (ISS-27): one that runs
    no jobs, or whose supplied transport reserves no persistent runner or whose supplied store keeps no
    sessions. ``jobs.run`` opens, closes and uses a session and ``jobs.read`` reads one (D70 point 3): the
    permission is checked before the 501 (ISS-29)."""

    def __init__(self, policy: AccessPolicy | None = None) -> None:
        self._policy = policy

    def checked_by(self, policy: AccessPolicy) -> "ReservedSessions":
        return ReservedSessions(policy)

    async def open(  # NOSONAR - async by protocol (SessionManager)
        self, actor: ActorContext, request: SessionRequest
    ) -> Session:
        del request
        raise self._refused(actor, Operation.JOBS_RUN)

    async def close(  # NOSONAR - async by protocol (SessionManager)
        self, actor: ActorContext, session_id: UUID
    ) -> Session:
        del session_id
        raise self._refused(actor, Operation.JOBS_RUN)

    async def get(  # NOSONAR - async by protocol (SessionManager)
        self, actor: ActorContext, session_id: UUID
    ) -> Session:
        del session_id
        raise self._refused(actor, Operation.JOBS_READ)

    async def list_sessions(  # NOSONAR - async by protocol (SessionManager)
        self, actor: ActorContext, *, limit: int = 50, cursor: str | None = None
    ) -> Sequence[Session]:
        del limit, cursor
        raise self._refused(actor, Operation.JOBS_READ)

    async def forward(  # NOSONAR - async by protocol (SessionManager)
        self, actor: ActorContext, session_id: UUID, request: ProxiedRequest
    ) -> ProxiedReply:
        del session_id, request
        raise self._refused(actor, Operation.JOBS_RUN)

    async def connect(  # NOSONAR - async by protocol (SessionManager); a refusal, as forward's is
        self, actor: ActorContext, session_id: UUID, request: ProxiedRequest
    ) -> SessionSocket:
        del session_id, request
        raise self._refused(actor, Operation.JOBS_RUN)

    def _refused(self, actor: ActorContext, operation: Operation) -> NotImplementedInMilestone:
        if self._policy is not None:
            resource = ResourceRef(kind="job", tenant_id=actor.tenant_id, owner_actor_id=actor.actor_id)
            self._policy.check(actor, operation, resource)
        return NotImplementedInMilestone("persistent sessions on this engine", "M4", "ISS-27")
