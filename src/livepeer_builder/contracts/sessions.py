"""Persistent runner sessions (ISS-27, D70; docs/contracts/engine.md#persistent-sessions).

A session is a job that holds one paid reservation on a persistent runner. The engine reserves it, keeps
it funded, proxies every request to it and ends it. A caller sees ``proxy_path`` and never the runner's
own addresses (``app_url``, ``control_url``), which are bearer capabilities on livepeer/node: whoever
holds them can use or stop the paid session.
"""

from datetime import datetime
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import Field

from livepeer_builder.contracts.common import Contract, StoredText
from livepeer_builder.contracts.operations import OperationRef

# The longest a session may stay open, and the longest it may go without caller activity, unless the
# request asks for less. ``IDLE_TIMEOUT_S`` is the one place the idle default is set: 30 s, livepeer/node's
# own idle timeout (John's proposal of 2 December 2026, pending Mike; the guide had 300). Caller activity
# only: a request or socket open through the proxy, or a relayed request; never the engine's keepalives.
MAX_DURATION_S: Final = 3600
IDLE_TIMEOUT_S: Final = 30


class SessionRequest(Contract):
    app: Annotated[StoredText, Field(min_length=1)]  # a runner app that persistent runners serve
    operation_ref: OperationRef | None = None  # as a job's: never "", at most 200 characters (#113, C19)
    max_duration_s: int = Field(default=MAX_DURATION_S, gt=0)
    idle_timeout_s: int = Field(default=IDLE_TIMEOUT_S, gt=0)


SessionState = Literal["opening", "open", "closed", "failed"]

# How a session ended (D70). ``closed``: its caller closed it. ``idle``: nobody used it for
# ``idle_timeout_s``. ``max_duration``: it reached ``max_duration_s``. ``released``: the orchestrator
# released it (a renewal, or the session proxy, answered that the session is gone). ``funding_stopped``:
# a renewal was refused for good. ``engine_stopped``: the engine stopped while it was open.
# ``interrupted``: the engine restarted while it was open. ``open_failed``: it never opened.
# How a relayed socket carries its start and end (``LPB_SESSION_RELAY``, ``http/session_relay.py``):
# ``frames`` is D70 (2); ``verbatim`` adds no frame (John, 2 December 2026, pending Mike).
SessionRelay = Literal["frames", "verbatim"]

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
    """A persistent runner session. The engine proxies all traffic; clients never see the app URL.

    ``id`` is the id of the session's job, ``job_id``: one session is one job (mode ``session``), whose
    attempts, payment evidence and cost are read like any job's."""

    id: UUID
    job_id: UUID
    tenant_id: str
    actor_id: str
    app: str
    state: SessionState
    proxy_path: str  # engine-relative path that forwards HTTP, SSE and WebSocket traffic
    opened_at: datetime | None
    closed_at: datetime | None
    ending: SessionEnding | None = None  # set once the session has ended
    max_duration_s: int | None = None
    idle_timeout_s: int | None = None


def proxy_path(session_id: UUID) -> str:
    """Where a session's traffic goes on the engine: ``{proxy_path}/{path}`` reaches the runner's
    ``{app_url}/{path}``."""
    return f"/v1/sessions/{session_id}/app"


class SessionRecord(Contract):
    """A session as the engine stores it (``SessionRepo``): the session, and the name of the secret that
    holds its ``control_url`` while it may be open, so a restart can still stop it. ``None`` once the
    secret is deleted, and for a session that never opened."""

    session: Session
    control_ref: str | None = None
