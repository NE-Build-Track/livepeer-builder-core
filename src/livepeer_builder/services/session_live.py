"""One open session's life in the engine (ISS-27): its caller's activity, its limits, and its one ending.

A ``LiveSession`` holds the reservation of an open session. A watcher task waits for the first of:

- funding ending by itself: ``released`` (a renewal answered 404, or livepeer/node's ``session not found``
  to the engine's keepalive) or ``funding_stopped`` (D70 (8));
- ``max_duration_s`` since the session opened;
- ``idle_timeout_s`` with no caller activity: no request or socket open through the proxy, counted from
  the last one that ended.

Whatever ends the session (the watcher, the caller's close, the proxy seeing the orchestrator's
``session not found``, the engine stopping) calls ``end``, which starts the finishing exactly once, in a
task its caller cannot cancel, as a stream's end is (D34). The finishing is the service's
(``SessionService._finish``): stop funding, stop the session at its orchestrator, record.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Literal

from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import Attempt, Job, Session, SessionEnding, SessionRelay
from livepeer_builder.protocols import Reservation

_LOG = logging.getLogger(__name__)
_Limit = Literal["idle", "max_duration"]


@dataclass(frozen=True)
class SessionLimits:
    """Engine-wide session settings (``LPB_*SESSION*``, docs/RELIABILITY.md#configuration)."""

    max_sessions: int | None = None  # open sessions in the engine; None: no cap
    max_per_actor: int | None = None  # open sessions of one actor; None: no cap
    drain_timeout_s: float = 10.0  # how long engine.stop() lets open sessions end before it ends them
    finalize_timeout_s: float = 10.0  # the most the finishing writes may take
    reserve_timeout_s: float = 30.0  # one reserve attempt, from its request to its reply
    check_s: float = 1.0  # how often the limits are looked at; tests make it short
    relay: SessionRelay = "frames"  # how a relayed socket carries its start and end (http/session_relay.py)

    @classmethod
    def of(cls, settings: EngineSettings) -> "SessionLimits":
        return cls(
            max_sessions=settings.max_sessions,
            max_per_actor=settings.max_sessions_per_actor,
            drain_timeout_s=settings.session_drain_timeout_s,
            finalize_timeout_s=settings.stream_finalize_timeout_s,
            reserve_timeout_s=settings.session_reserve_timeout_s,
            relay=settings.session_relay,
        )


class LiveSession:
    def __init__(
        self,
        *,
        session: Session,
        job: Job,
        attempts: list[Attempt],
        reservation: Reservation,
        control_ref: str | None,
        limits: SessionLimits,
        on_end: Callable[["LiveSession", SessionEnding], Awaitable[None]],
    ) -> None:
        self.session = session
        self.job = job
        self.attempts = attempts
        self.reservation = reservation
        self.control_ref = control_ref
        self._limits = limits
        self._on_end = on_end
        self._loop = asyncio.get_running_loop()
        self._opened = self._loop.time()
        self._last_activity = self._opened
        self._connections = 0
        self.ending: SessionEnding | None = None
        self._final: asyncio.Task[None] | None = None
        self.ended = asyncio.Event()
        self._watcher = self._loop.create_task(self._watch(), name=f"lpb-session-{session.id}")

    # -- caller activity ----------------------------------------------------------------------------------

    def touch(self) -> None:
        """The caller did something through the session: its idle time starts again."""
        self._last_activity = self._loop.time()

    @contextlib.contextmanager
    def connection(self) -> Iterator[None]:
        """A request or socket through the proxy, held open: the session is not idle while it lasts."""
        self._connections += 1
        self.touch()
        try:
            yield
        finally:
            self._connections -= 1
            self.touch()

    @property
    def connections(self) -> int:
        return self._connections

    def in_flight(self) -> bool:
        """Whether a request or socket is open through the proxy now, which holds the session at the
        orchestrator by itself: what the engine's keepalive asks."""
        return self._connections > 0

    # -- ending ---------------------------------------------------------------------------------------------

    def end(self, ending: SessionEnding) -> "asyncio.Task[None]":
        """Start ending the session with ``ending``, once. Synchronous, so it happens even if the caller
        is cancelled; await the task (or ``ended``) for the record."""
        if self._final is None:
            self.ending = ending
            self._final = self._loop.create_task(
                self._finish(ending), name=f"lpb-session-end-{self.session.id}"
            )
        return self._final

    @property
    def finished(self) -> bool:
        return self._final is not None

    async def _finish(self, ending: SessionEnding) -> None:
        if self._watcher is not asyncio.current_task():
            self._watcher.cancel()
            await asyncio.wait([self._watcher])
        try:
            await self._on_end(self, ending)
        except Exception:
            _LOG.exception(
                "could not record the end of a session; the next start resolves it",
                extra={"event": "sessions.finish_failed", "job_id": str(self.job.id)},
            )
        finally:
            self.ended.set()

    async def _watch(self) -> None:
        funding = asyncio.ensure_future(self.reservation.funding_ended())
        kept = asyncio.ensure_future(self.reservation.kept_alive(self.in_flight))
        limit = asyncio.ensure_future(self._limit_reached())
        try:
            done, _ = await asyncio.wait({funding, kept, limit}, return_when=asyncio.FIRST_COMPLETED)
            first = funding if funding in done else kept if kept in done else limit
            ending: SessionEnding = first.result()
        finally:
            for task in (funding, kept, limit):
                task.cancel()
            await asyncio.wait([funding, kept, limit])
        self.end(ending)

    async def _limit_reached(self) -> _Limit:
        max_duration = self.session.max_duration_s
        idle = self.session.idle_timeout_s
        assert max_duration is not None
        assert idle is not None
        deadline = self._opened + max_duration
        while True:
            now = self._loop.time()
            if now >= deadline:
                return "max_duration"
            idle_at = None if self._connections else self._last_activity + idle
            if idle_at is not None and now >= idle_at:
                return "idle"
            wake = min(deadline, idle_at if idle_at is not None else deadline, now + self._limits.check_s)
            await asyncio.sleep(max(wake - now, 0))
