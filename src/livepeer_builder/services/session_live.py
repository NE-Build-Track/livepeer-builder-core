"""A session this process holds open, the rules of its clock and its traffic (ISS-27; engine.md).

``services/sessions.py`` opens, watches and ends sessions; this holds what one open session is while it
lives and when its watcher looks again. Idle counts the caller's traffic through the proxy only: before
the first, the setup deadline; after it, ``idle_timeout_s``, which does not run while a request or socket
is open or while the engine's keepalive holds the session. ``max_duration_s`` is then the backstop, and a
session held by its keepalive alone for long is logged once (agreed by Mike and John, 2 and 3 December).
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

from livepeer_builder.contracts import Attempt, Job, SecretRef, Session, SessionEnding, SessionRelay
from livepeer_builder.protocols import AppSocket, ProxiedReply, Reservation

_LOG = logging.getLogger(__name__)

SETUP_DEADLINE_S = 10.0  # a session its caller has not used within this of the open ends idle
HELD_WARNING_S = 900.0  # a session only the keepalive holds, with no caller traffic this long, is logged


@dataclass
class LiveSession:
    """A session this process holds open: its reservation, its job's attempts and its watcher."""

    session: Session
    job: Job
    reservation: Reservation
    secret: SecretRef  # where its stop address is kept
    attempts: list[Attempt]
    last_activity: float  # on the event loop's clock: when it opened, then its caller's latest traffic
    opened: float = 0.0  # when it opened, on the event loop's clock: max_duration_s counts from here
    in_flight: int = 0  # requests and sockets open through the proxy: they hold it at the node, no idle
    ended_as: SessionEnding | None = None  # set as it ends, before its sockets close
    closing: asyncio.Event = field(default_factory=asyncio.Event)
    ending: SessionEnding = "closed"  # what a close means: the owner's, or the engine's stop
    used: bool = False  # its caller has sent traffic: until then the setup deadline counts, not idle
    nudged: asyncio.Event = field(default_factory=asyncio.Event)  # the caller's traffic: look again
    warned: bool = False  # logged as held by the keepalive alone since its caller's last traffic
    watcher: "asyncio.Task[Session] | None" = None


def traffic(live: LiveSession) -> None:
    """The caller's traffic: the idle timer starts again, and the watcher looks again."""
    live.last_activity = asyncio.get_running_loop().time()
    live.used, live.warned = True, False
    live.nudged.set()


def next_look(live: LiveSession, ends_at: float) -> float:
    """When the watcher looks again, on the event loop's clock, unless the caller's traffic wakes it."""
    times = [ends_at]
    if not live.used:
        times.append(live.opened + min(SETUP_DEADLINE_S, live.session.idle_timeout_s))
    elif live.in_flight:
        pass  # an open request or socket holds it; its end is traffic, which wakes the watcher
    elif live.session.keepalive_path is None:
        times.append(live.last_activity + live.session.idle_timeout_s)
    elif not live.warned:
        times.append(live.last_activity + HELD_WARNING_S)
    return min(times)


def is_idle(live: LiveSession, now: float) -> bool:
    """Idle counts the caller's traffic only. Before its first, the setup deadline; after it, the idle
    limit, which does not run while a request or socket is open or while the keepalive holds the session:
    max_duration_s is then the backstop, so a peer-to-peer call is not ended mid-call (ISS-27)."""
    if not live.used:
        return now >= live.opened + min(SETUP_DEADLINE_S, live.session.idle_timeout_s)
    if live.in_flight or live.session.keepalive_path is not None:
        return False
    return now >= live.last_activity + live.session.idle_timeout_s


def warn_if_held(live: LiveSession, now: float) -> None:
    """A session only the keepalive holds, with no caller traffic for HELD_WARNING_S, is logged once: a
    runner that never stops a session its caller left keeps it paid for until max_duration_s."""
    if live.warned or live.in_flight or live.session.keepalive_path is None:
        return
    if live.used and now >= live.last_activity + HELD_WARNING_S:
        live.warned = True
        _LOG.warning(
            "a session is held by its keepalive alone",
            extra={
                "event": "sessions.held_by_keepalive",
                "session_id": str(live.session.id),
                "quiet_s": round(now - live.last_activity),
            },
        )


class StreamingReply:
    """A proxied answer whose end, however it comes, tells the session its request is done."""

    def __init__(
        self, reply: ProxiedReply, done: Callable[[], None], ending: Callable[[], SessionEnding | None]
    ) -> None:
        self.cut_off = False
        self._ending = ending
        self.status_code = reply.status_code
        self.headers = reply.headers
        self._reply = reply
        self._done: Callable[[], None] | None = done

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._reply.chunks():
                yield chunk
            self.cut_off = self._ending() is not None  # set before the stop that ends an answer early
        finally:
            self._finish()

    async def aclose(self) -> None:
        try:
            await self._reply.aclose()
        finally:
            self._finish()

    def _finish(self) -> None:
        done, self._done = self._done, None
        if done is not None:
            done()


class RelayedSocket:
    """A socket to a session's app that counts as traffic: every frame restarts the idle timer, and its
    close tells the session that one of its requests is done."""

    def __init__(
        self,
        socket: AppSocket,
        done: Callable[[], None],
        traffic: Callable[[], None],
        ending: Callable[[], SessionEnding | None],
        relay: SessionRelay = "verbatim",
    ) -> None:
        self._socket = socket
        self.protocol = socket.protocol
        self.relay: SessionRelay = relay
        self._traffic, self._ending = traffic, ending
        self._done: Callable[[], None] | None = done

    @property
    def ending(self) -> SessionEnding | None:
        return self._ending()

    @property
    def close_code(self) -> int | None:
        return self._socket.close_code

    async def receive(self) -> str | bytes | None:
        frame = await self._socket.receive()
        if frame is None:
            self._finish()
        else:
            self._traffic()
        return frame

    async def send(self, frame: str | bytes) -> None:
        self._traffic()
        await self._socket.send(frame)

    async def close(self) -> None:
        try:
            await self._socket.close()
        finally:
            self._finish()

    def _finish(self) -> None:
        done, self._done = self._done, None
        if done is not None:
            done()
