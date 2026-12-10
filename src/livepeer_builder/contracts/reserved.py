"""Contracts defined in M2 and implemented later: the events feed (held, D60). Persistent sessions moved to
``contracts/sessions.py`` with ISS-27, and are named here too so existing imports keep working.

They are part of the public contract now so consumers can design against them. Calling the
services that serve them raises ``NotImplementedInMilestone``. See docs/contracts/events.md and
docs/contracts/engine.md#persistent-sessions.
"""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from livepeer_builder.contracts.common import Contract
from livepeer_builder.contracts.sessions import Session as Session
from livepeer_builder.contracts.sessions import SessionRequest as SessionRequest
from livepeer_builder.contracts.sessions import SessionState as SessionState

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
