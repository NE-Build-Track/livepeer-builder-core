"""The events feed (ISS-46, D75; docs/contracts/events.md): the store's log, as one reader may see it.

An actor reads its own events. An admin or an auditor reads every actor's, of its own tenant, as they read
the jobs list. A page is what is after a cursor, and never a hole: a cursor the log cannot continue from is
refused (``CursorExpired``), and the reader rebuilds what it holds and goes on from ``resume_after``.
"""

from livepeer_builder.contracts import ActorContext, EngineEvent, EventPage, Operation, ResourceRef
from livepeer_builder.errors import CursorExpired, InvalidRequest
from livepeer_builder.protocols import AccessPolicy, EventRepo
from livepeer_builder.services.ownership import sees_every_actor
from livepeer_builder.services.redaction import ManifestRedaction

MAX_LIMIT = 1000
_BIGGEST = 2**63 - 1  # what the databases' integers hold; a larger cursor is past any log's end all the same


class StoreEventFeed:
    """``EventFeed`` over a store that keeps the log."""

    def __init__(self, store: EventRepo, policy: AccessPolicy, redaction: ManifestRedaction) -> None:
        self._store = store
        self._policy = policy
        self._redaction = redaction

    async def after(
        self, actor: ActorContext, cursor: int, limit: int = 500, epoch: str | None = None
    ) -> EventPage:
        target = None if sees_every_actor(actor) else actor.actor_id
        owner = ResourceRef(kind="job", tenant_id=actor.tenant_id, owner_actor_id=target)
        self._policy.check(actor, Operation.EVENTS_READ, owner)  # first, before any lookup (D44)
        if cursor < 0:
            raise InvalidRequest("after is 0, or the next_cursor of an earlier page")
        if not 1 <= limit <= MAX_LIMIT:
            raise InvalidRequest(f"limit is from 1 to {MAX_LIMIT}")
        answer = await self._read(actor, target, cursor, limit, epoch)
        if isinstance(answer, CursorExpired):
            raise answer  # raised here, where no frame of its traceback holds the events as stored
        return answer

    async def _read(
        self, actor: ActorContext, target: str | None, cursor: int, limit: int, epoch: str | None
    ) -> EventPage | CursorExpired:
        """The page, or why there is none. The refusal is returned and not raised: the store reads the events
        with the floor, and a session job's are redacted only in a page that is shown (#295 review)."""
        found = await self._store.events_after(actor.tenant_id, target, min(cursor, _BIGGEST), limit)
        # A cursor of this reader's is the number of an event it was shown, or a resume_after. So it is never
        # past this, and the refusal does not say where the log ends (#295 review). The floor is one for
        # every reader (D75 point 4).
        resume_after = max(found.scoped_head, found.floor)
        refused = None
        if epoch is not None and epoch != found.epoch:
            refused = "it is from another log: the database was restored"
        elif cursor < found.floor:
            refused = "events after it are no longer kept"
        elif cursor > resume_after:  # only a log that was restored can be behind its readers
            refused = "it is past your last event: the database was restored"
        if refused is not None:
            return CursorExpired(
                f"the cursor cannot be continued from: {refused}; resync, then read on from resume_after",
                floor=found.floor,
                resume_after=resume_after,
                epoch=found.epoch,
            )
        return EventPage(
            events=tuple(self._shown(actor, event) for event in found.events),
            # An empty page says nothing of where the log stands: that would be other tenants' volume.
            next_cursor=found.events[-1].sequence if found.events else cursor,
            epoch=found.epoch,
        )

    def _shown(self, reader: ActorContext, event: EngineEvent) -> EngineEvent:
        """A payload is kept as it was stored. A session job's hides its manifests here, as every other read
        of the job does (D70 point 6)."""
        payload = self._redaction.job_payload(reader, event.payload)
        return event if payload is event.payload else event.model_copy(update={"payload": payload})
