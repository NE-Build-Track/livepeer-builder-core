"""Persistent sessions (ISS-27, D70; docs/contracts/engine.md#persistent-sessions).

A session is a job that holds one paid reservation of a persistent runner. The engine reserves it, keeps
it funded, proxies every request to it and ends it; a caller sees the session and its ``proxy_path``,
never the runner's addresses (D9, P2).
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from livepeer_builder.contracts.common import Contract, StoredText
from livepeer_builder.contracts.operations import OperationRef


class SessionRequest(Contract):
    app: StoredText = Field(min_length=1)
    operation_ref: OperationRef | None = None  # as a job's: never "", at most 200 characters (#113, C19)
    max_duration_s: int = Field(default=3600, gt=0)  # at most LPB_SESSION_MAX_DURATION_S
    idle_timeout_s: int = Field(default=300, gt=0)  # at most LPB_SESSION_MAX_IDLE_S; traffic resets it


# "opening": reserving, before the runner answered. "open": reserved and funded. "closed": ended after it
# was open. "failed": never opened (its job says why).
SessionState = Literal["opening", "open", "closed", "failed"]
# Why a session ended. "closed": its owner closed it. "idle": no traffic for idle_timeout_s.
# "max_duration": it reached max_duration_s. "released": the orchestrator released it (a renewal answered
# 404). "funding_stopped": a renewal was refused for good. "engine_stopped": the engine stopped and closed
# it. "interrupted": the engine stopped without closing it (a restart). "open_failed": it never opened.
SessionEnding = Literal[
    "closed",
    "idle",
    "max_duration",
    "released",
    "funding_stopped",
    "engine_stopped",
    "interrupted",
    "open_failed",
]


class Session(Contract):
    """A persistent runner session. The engine proxies all traffic; clients never see the app URL."""

    id: UUID
    job_id: UUID
    tenant_id: str
    actor_id: str
    app: str
    state: SessionState
    proxy_path: str  # engine-relative path that forwards HTTP, SSE and WebSocket traffic
    created_at: datetime
    opened_at: datetime | None
    closed_at: datetime | None
    max_duration_s: int = 3600
    idle_timeout_s: int = 300
    ending: SessionEnding | None = None  # set when the session ended


PROXY_PATH = "/v1/sessions/{session_id}/app"


def proxy_path(session_id: UUID) -> str:
    return PROXY_PATH.format(session_id=session_id)
