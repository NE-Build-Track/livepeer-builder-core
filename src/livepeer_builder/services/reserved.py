"""Services defined in M2 and implemented later, or held by a decision. They fail loudly, never silently.

Each checks the caller's permission before it answers 501 (ISS-29, decision 2), as ``JobService.result``
did while results were reserved: a caller with no right to the feature learns nothing of its state. The
policy is the engine's final one: ``assemble`` binds each placeholder to it (``checked_by``), so a
decorated policy reaches these as it reaches every service.
"""

from uuid import UUID

from livepeer_builder.contracts import (
    ActorContext,
    EventPage,
    Operation,
    ResourceRef,
    Session,
    SessionRequest,
)
from livepeer_builder.errors import NotImplementedInMilestone
from livepeer_builder.protocols import AccessPolicy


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
    """SessionManager placeholder: engine-proxied persistent sessions (M4, ISS-27). ``jobs.run`` opens and
    closes a session (D70 point 3)."""

    def __init__(self, policy: AccessPolicy | None = None) -> None:
        self._policy = policy

    def checked_by(self, policy: AccessPolicy) -> "ReservedSessions":
        return ReservedSessions(policy)

    async def open(self, actor: ActorContext, request: SessionRequest) -> Session:
        del request
        self._may_run(actor)
        raise NotImplementedInMilestone("persistent sessions", "M4", "ISS-27")

    async def close(self, actor: ActorContext, session_id: UUID) -> Session:
        del session_id
        self._may_run(actor)
        raise NotImplementedInMilestone("persistent sessions", "M4", "ISS-27")

    def _may_run(self, actor: ActorContext) -> None:
        if self._policy is not None:
            resource = ResourceRef(kind="job", tenant_id=actor.tenant_id, owner_actor_id=actor.actor_id)
            self._policy.check(actor, Operation.JOBS_RUN, resource)
