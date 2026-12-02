"""How a session's relayed WebSocket carries its start and end (ISS-27), by ``LPB_SESSION_RELAY``.

``frames`` (D70 (2), the accepted decision): the engine sends a first frame,
``{"type": "start", "job_id", "session_id"}``, and a last one, ``{"type": "end", "job_id", "reason"}``,
around the runner's own frames.

``verbatim`` (John, 2 December 2026, pending Mike's acceptance): no frame is added, so a runner's protocol
reaches its caller unchanged. The start is in the upgrade's response headers (``Livepeer-Job-Id``,
``Livepeer-Session-Id``); the end is in the close code and reason.

In both modes the caller's socket closes with ``close``: the runner's own code and reason when the runner
closed the socket while the session stays open, otherwise the code for how the session ended, with its
name as the reason.
"""

import json
from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID

from livepeer_builder.contracts import SessionEnding, SessionRelay

# What ended a relayed socket: the session's ending, or the runner closing the socket (``socket_closed``).
RelayEnd = SessionEnding | Literal["socket_closed"]

JOB_ID_HEADER: Final = "Livepeer-Job-Id"
SESSION_ID_HEADER: Final = "Livepeer-Session-Id"

# RFC 6455 7.4: 1000 normal, 1001 going away, 1011 the server failed, 1012 restarting; 4000 to 4999 are
# private codes.
CLOSE_CODES: Final[dict[RelayEnd, int]] = {
    "closed": 1000,
    "socket_closed": 1000,  # only when the runner's own close code cannot be sent on
    "engine_stopped": 1001,
    "interrupted": 1012,
    "open_failed": 1011,
    "idle": 4001,
    "max_duration": 4002,
    "released": 4003,
    "funding_stopped": 4004,
}
_UNSENDABLE: Final = {1005: 1000, 1006: 1011, 1015: 1011}  # codes a close frame may not carry
_REASON_LIMIT: Final = 123  # bytes of UTF-8 a close frame's reason may carry


@dataclass(frozen=True)
class SessionRelayPlan:
    """The start and end of one relayed socket. ``mode`` is ``EngineSettings.session_relay``."""

    mode: SessionRelay
    job_id: UUID
    session_id: UUID

    def upgrade_headers(self) -> list[tuple[bytes, bytes]]:
        """Headers for the upgrade's response (``websocket.accept``): the start, in ``verbatim``."""
        if self.mode != "verbatim":
            return []
        return [
            (JOB_ID_HEADER.lower().encode(), str(self.job_id).encode()),
            (SESSION_ID_HEADER.lower().encode(), str(self.session_id).encode()),
        ]

    def start_frame(self) -> str | None:
        """The engine's first frame, sent before any of the runner's, or ``None`` in ``verbatim``."""
        if self.mode != "frames":
            return None
        return _frame("start", self.job_id, session_id=str(self.session_id))

    def end_frame(self, ended: RelayEnd) -> str | None:
        """The engine's last frame, sent before the close, or ``None`` in ``verbatim``."""
        if self.mode != "frames":
            return None
        return _frame("end", self.job_id, reason=ended)

    @staticmethod
    def close(ended: RelayEnd, runner_code: int | None = None, runner_reason: str = "") -> tuple[int, str]:
        """The caller's close code and reason. ``socket_closed`` passes the runner's on, as far as a
        close frame can carry them."""
        if ended == "socket_closed" and runner_code is not None:
            return _UNSENDABLE.get(runner_code, runner_code), _clip(runner_reason)
        return CLOSE_CODES[ended], ended


def _frame(kind: str, job_id: UUID, **fields: str) -> str:
    return json.dumps({"type": kind, "job_id": str(job_id), **fields}, separators=(",", ":"))


def _clip(reason: str) -> str:
    encoded = reason.encode()
    if len(encoded) <= _REASON_LIMIT:
        return reason
    return encoded[:_REASON_LIMIT].decode(errors="ignore")
