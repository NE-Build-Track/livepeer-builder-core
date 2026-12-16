"""The versioned events feed (ISS-46, D10, D75). See docs/contracts/events.md."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from livepeer_builder.contracts.common import Contract

EventType = Literal["job.created", "job.finished", "usage.reported", "cost.observed", "cost.corrected"]


class EngineEvent(Contract):
    sequence: int  # the cursor; strictly increasing
    # Stable, and unique within one epoch: consumers drop duplicates on it, and forget the ids they hold when
    # they resync, because a restored database issues the same ids again.
    id: str
    type: EventType
    schema_version: int
    occurred_at: datetime
    tenant_id: str
    actor_id: str
    job_id: UUID
    operation_ref: str | None
    payload: dict[str, Any]  # the Job for job events; the JobCost (with cost classes) for cost events


class EventPage(Contract):
    events: tuple[EngineEvent, ...]
    next_cursor: int  # send it as the next ``after``; unchanged when the page is empty
    # Names the log these events are from; send it back as ``epoch``. It changes when a database is restored,
    # and the reader is then told to resync. None from a supplied feed that has none.
    epoch: str | None = None
