"""Contracts defined in M2 and implemented later: the events feed (held, D60).

It is part of the public contract now so consumers can design against it. Calling the service that
serves it raises ``NotImplementedInMilestone``. See docs/contracts/events.md. The session contracts,
once here, are ``contracts/sessions.py`` (ISS-27) and are still importable from this module.
"""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from livepeer_builder.contracts.common import Contract

# Moved to contracts/sessions.py (ISS-27); imported here so ``contracts.reserved`` keeps working.
from livepeer_builder.contracts.sessions import Session, SessionRequest, SessionState

EventType = Literal["job.created", "job.finished", "usage.reported", "cost.observed", "cost.corrected"]


class EngineEvent(Contract):
    sequence: int  # the cursor; strictly increasing
    id: str  # stable; consumers drop duplicates on it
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
    next_cursor: int


__all__ = ["EngineEvent", "EventPage", "EventType", "Session", "SessionRequest", "SessionState"]
