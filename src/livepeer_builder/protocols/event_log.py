"""The event log a store may keep (ISS-46, D75; docs/contracts/events.md). Re-exported from
``livepeer_builder.protocols``."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from livepeer_builder.contracts import EngineEvent


@dataclass(frozen=True)
class LoggedEvents:
    """One read of the log. Every field is of the same moment, so a purge or a new event between two reads
    cannot come between them."""

    events: tuple[EngineEvent, ...]  # in the scope asked for, after the cursor, in order, as stored
    floor: int  # the highest sequence retention has deleted; 0 when it deleted none
    head: int  # the highest sequence of the whole log, whoever's event it is; never shown to a reader
    scoped_head: int  # the highest sequence in the scope asked for; 0 when the scope holds none
    epoch: str  # names this log: a restored database is another one


@runtime_checkable
class EventRepo(Protocol):
    """Optional for a store: the event log (ISS-46). The packaged SQL store has it; with a supplied store
    without it, the engine's feed answers 501."""

    async def events_after(
        self, tenant_id: str, actor_id: str | None, cursor: int, limit: int
    ) -> LoggedEvents:
        """The events after ``cursor`` of a tenant, or of one of its actors. One snapshot: an event is
        missing from it only when it is deleted, and then ``floor`` says so."""
        ...

    async def purge_events(self, before: datetime) -> int:
        """Delete the oldest part of the log, up to the last event from before ``before``, and raise the floor
        to it. Returns how many went. Asked for only when ``LPB_RETENTION_EVENTS_DAYS`` is set."""
        ...

    async def new_epoch(self) -> str:
        """Name the log anew, so every reader that sends its epoch resyncs. Returns the new name."""
        ...
