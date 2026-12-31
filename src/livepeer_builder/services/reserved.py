"""What stands in for a feature this engine cannot offer. It fails loudly, never silently.

Both features were built in M4; the 501 says why this engine cannot run its own (``unavailable``). Each
checks the caller's permission before it answers 501 (ISS-29, decision 2), as ``JobService.result``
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
from livepeer_builder.protocols import AccessPolicy, SessionReply, SessionSocket


class ReservedEventFeed:
    """EventFeed placeholder, for an engine that keeps no event log (ISS-46): one that runs no jobs, or whose
    supplied store has none."""

    def __init__(self, policy: AccessPolicy | None = None) -> None:
        self._policy = policy

    def checked_by(self, policy: AccessPolicy) -> "ReservedEventFeed":
        return ReservedEventFeed(policy)

    async def after(  # NOSONAR - async by protocol (EventFeed)
        self, actor: ActorContext, cursor: int, limit: int = 500, epoch: str | None = None
    ) -> EventPage:
        del cursor, limit, epoch
        if self._policy is not None:
            self._policy.check(
                actor, Operation.EVENTS_READ, ResourceRef(kind="job", tenant_id=actor.tenant_id)
            )
        raise NotImplementedInMilestone(
            "the events feed",
            "M4",
            "ISS-46",
            unavailable="it runs no jobs, it serves beside an owning engine (LPB_OWNS_WORK=false), or "
            "its supplied store keeps no event log",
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
    ) -> SessionReply:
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
        return NotImplementedInMilestone(
            "persistent sessions",
            "M4",
            "ISS-27",
            unavailable="it runs no jobs, it serves beside an owning engine (LPB_OWNS_WORK=false), or "
            "its supplied transport or store cannot hold a session",
        )
