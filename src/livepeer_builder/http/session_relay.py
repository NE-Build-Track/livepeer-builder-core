"""How a session's relayed WebSocket carries its start and end (ISS-27; D70 point 2 as amended by Mike and
John on 3 December 2026). Ported from John's b03ebfd9, with the mode the session's own (``Session.relay``)
and not an engine setting: it is the caller's wire protocol.

``verbatim`` (the default) adds no frame, so a runner's protocol reaches its caller unchanged: an OpenAI
Realtime client expects ``session.created`` first. The start is in the upgrade's response headers
(``Livepeer-Job-Id``, ``Livepeer-Session-Id``), and a browser, which cannot read those, already holds both
ids from ``POST /v1/sessions``'s answer. The end is in the close code and reason, and on the session's
record (``GET /v1/sessions/{id}``), which still answers after an abnormal close.

``frames`` sends the engine's first frame, ``{"type": "start", "job_id", "session_id"}``, and its last,
``{"type": "end", "job_id", "reason"}``, around the app's own.

In both modes the caller's socket closes with the code for how the session ended and its name as the
reason, or with the app's own code when the app closed the socket while the session stays open.
"""

import json
from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID

from livepeer_builder.contracts import SessionEnding, SessionRelay

# What ended a relayed socket: the session's ending, or the app closing its socket (``app_closed``).
RelayEnd = SessionEnding | Literal["app_closed"]

JOB_ID_HEADER: Final = "Livepeer-Job-Id"
SESSION_ID_HEADER: Final = "Livepeer-Session-Id"

# RFC 6455 7.4: 1000 normal, 1001 going away, 1011 the server failed, 1012 restarting; 4000 to 4999 are
# private codes. Each ending has its own.
CLOSE_CODES: Final[dict[RelayEnd, int]] = {
    "closed": 1000,
    "app_closed": 1000,  # only when the app's own close code cannot be sent on
    "engine_stopped": 1001,
    "interrupted": 1012,
    "open_failed": 1011,
    "idle": 4001,
    "max_duration": 4002,
    "released": 4003,
    "funding_stopped": 4004,
}
# The codes below 3000 a close frame may carry (RFC 6455 7.4.1, as websockets, which lpb serve runs on,
# checks them); 3000 to 4999 are registered or private. An app's close can deliver any other (aiohttp
# takes 5000 and above), and sending one on raises (Cursor, #229).
_SENDABLE: Final = frozenset({1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014})


@dataclass(frozen=True)
class RelayPlan:
    """The start and end of one relayed socket, by its session's ``relay``. A session's id is its job's."""

    mode: SessionRelay
    session_id: UUID

    def upgrade_headers(self) -> list[tuple[bytes, bytes]]:
        """Headers for the upgrade's answer: the start, in ``verbatim``."""
        if self.mode != "verbatim":
            return []
        ids = str(self.session_id).encode()
        return [(JOB_ID_HEADER.lower().encode(), ids), (SESSION_ID_HEADER.lower().encode(), ids)]

    def start_frame(self) -> str | None:
        """The engine's first frame, before any of the app's, or ``None`` in ``verbatim``."""
        if self.mode != "frames":
            return None
        return _frame("start", self.session_id, session_id=str(self.session_id))

    def end_frame(self, ended: RelayEnd) -> str | None:
        """The engine's last frame, before the close, or ``None`` in ``verbatim``."""
        if self.mode != "frames":
            return None
        return _frame("end", self.session_id, reason=ended)

    @staticmethod
    def close(ended: RelayEnd, app_code: int | None = None) -> tuple[int, str]:
        """The caller's close code and reason: the app's own code when it closed the socket itself, as far
        as a close frame can carry it; else the code for how the session ended, with its name."""
        if ended == "app_closed" and app_code is not None:
            return _sendable(app_code), ended
        return CLOSE_CODES[ended], ended


def _sendable(code: int) -> int:
    """``code`` as a close frame can carry it: no status (1005) is a normal close, 1000; any code a frame
    may not carry (1004, 1006, 1015, 1016 to 2999, 5000 and above) is the server's failure, 1011."""
    if code == 1005:
        return 1000
    return code if code in _SENDABLE or 3000 <= code < 5000 else 1011


def _frame(kind: str, job_id: UUID, **fields: str) -> str:
    return json.dumps({"type": kind, "job_id": str(job_id), **fields}, separators=(",", ":"))
