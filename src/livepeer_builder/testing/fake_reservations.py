"""``ScriptedReservations``: a runner transport that also reserves persistent runners (ISS-27), scripted.

A test opts in by supplying it as the engine's transport: the engine then opens sessions
(``SessionService``), where a transport that cannot reserve leaves ``sessions.open`` reserved. Each
``reserve`` takes the next of ``reservations``: a ``ScriptedReservation``, which reports its manifests
to the engine's recorder as the real reserve does before its paid request (D54), or a ``RunnerCallError``
the reserve raises. A reservation's funding runs until the test ends it (``release``, ``stop_funding``)
or the engine stops it.

A reservation's ``forward`` answers each proxied request with the next of its ``replies``, or with an
echo when none is left: status 200, the request's body and content type. ``forwarded`` records what the
app received. A ``ScriptedReply`` with ``held`` set keeps streaming until the test sets it or the
reservation is stopped, as a server-sent event stream does.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

from livepeer_builder.contracts import (
    CallTimings,
    PaymentReport,
    ProxiedRequest,
    Runner,
    SessionEnding,
    SessionRelay,
)
from livepeer_builder.contracts.sessions import from_app
from livepeer_builder.errors import RunnerCallError, SessionAppUnavailable
from livepeer_builder.protocols import FundingEnd, OnSigned
from livepeer_builder.testing.fakes import ScriptedStreamTransport
from livepeer_builder.testing.signing import paid, signed_as


@dataclass
class ScriptedReply:
    status_code: int = 200
    headers: tuple[tuple[str, str], ...] = (("content-type", "text/plain"),)
    parts: tuple[bytes | Exception, ...] = (b"ok",)  # an Exception is raised there: the app broke off
    held: asyncio.Event | None = None  # set by the test: the stream ends after its parts


class ScriptedProxiedReply:
    def __init__(self, script: ScriptedReply, stopped: asyncio.Event) -> None:
        self.status_code, self.headers = script.status_code, from_app(script.headers)
        self._script, self._stopped = script, stopped
        self.closed = False
        self.cut_off = False

    async def chunks(self) -> AsyncIterator[bytes]:
        for part in self._script.parts:
            if isinstance(part, Exception):
                raise part
            yield part
        if self._script.held is not None:
            ends = [asyncio.ensure_future(event.wait()) for event in (self._script.held, self._stopped)]
            try:
                await asyncio.wait(ends, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiting in ends:
                    waiting.cancel()
            self.cut_off = not self._script.held.is_set()

    async def aclose(self) -> None:  # NOSONAR - async by protocol (ProxiedReply)
        self.closed = True


@dataclass
class ScriptedSocket:
    """A session app's WebSocket: it sends its ``greeting`` frames, then echoes each frame it receives
    (``echo``), until the test closes it from the app's side (``close_from_app``) or the session ends."""

    greeting: tuple[str | bytes, ...] = ()
    echo: bool = True
    protocol: str | None = None
    close_code: int | None = None
    ending: SessionEnding | None = None  # set by the FakeEngine as the session ends
    relay: SessionRelay = "verbatim"  # its session's, set by the FakeEngine as it connects
    received: list[str | bytes] = field(default_factory=list)
    request: ProxiedRequest | None = None  # what the engine asked for
    _frames: "asyncio.Queue[str | bytes | None]" = field(default_factory=asyncio.Queue)
    _ended: asyncio.Event | None = None

    def opened(self, request: ProxiedRequest, ended: asyncio.Event) -> "ScriptedSocket":
        self.request, self._ended = request, ended
        for frame in self.greeting:
            self._frames.put_nowait(frame)
        return self

    def close_from_app(self, code: int = 1000) -> None:
        self.close_code = code
        self._frames.put_nowait(None)

    async def receive(self) -> str | bytes | None:
        if self.close_code is not None and self._frames.empty():
            return None
        assert self._ended is not None
        next_frame = asyncio.ensure_future(self._frames.get())
        ending = asyncio.ensure_future(self._ended.wait())
        try:
            await asyncio.wait({next_frame, ending}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ending.cancel()
        if not next_frame.done():  # the session ended: its client closed the socket
            next_frame.cancel()
            self.close_code = self.close_code or 1006
            return None
        frame = next_frame.result()
        if frame is None:
            return None
        return frame

    async def send(self, frame: str | bytes) -> None:  # NOSONAR - async by protocol (AppSocket)
        self.received.append(frame)
        if self.echo and self.close_code is None:
            self._frames.put_nowait(frame)

    async def close(self) -> None:  # NOSONAR - async by protocol (AppSocket)
        if self.close_code is None:
            self.close_code = 1000


def echo(request: ProxiedRequest) -> ScriptedReply:
    kind = dict(request.headers).get("content-type", "application/octet-stream")
    return ScriptedReply(headers=(("content-type", kind),), parts=(request.body,) if request.body else ())


@dataclass
class ScriptedReservation:
    session_id: str = "s-1"
    manifest_ids: tuple[str, ...] = ("manifest-1",)
    payment_sent: bool = True
    app_url: str = "https://orch.example/session/s-1/app"
    control_url: str = "https://orch.example/session/s-1/control"
    timings: CallTimings = field(default_factory=CallTimings)
    stops: int = 0  # how often the engine stopped it
    replies: list[ScriptedReply | SessionAppUnavailable] = field(default_factory=list)
    forwarded: list[ProxiedRequest] = field(default_factory=list)
    sockets: list[ScriptedSocket | SessionAppUnavailable] = field(default_factory=list)  # else an echo
    connected: list[ScriptedSocket] = field(default_factory=list)
    _funding: "asyncio.Future[FundingEnd | None] | None" = None
    _stopped: asyncio.Event = field(default_factory=asyncio.Event)
    signed: tuple[PaymentReport, ...] | None = None  # as the transport told the engine, once reserved
    keepalive: str | None = None  # the keepalive path the runner declares
    kept: list[str] = field(default_factory=list)  # the paths the engine kept it alive with
    _gone: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def payments(self) -> tuple[PaymentReport, ...]:
        return paid(*self.manifest_ids) if self.signed is None else self.signed

    def _funded(self) -> "asyncio.Future[FundingEnd | None]":
        if self._funding is None:
            self._funding = asyncio.get_running_loop().create_future()
        return self._funding

    def release(self) -> None:
        """The orchestrator released the session: a renewal answered 404."""
        if not self._funded().done():
            self._funded().set_result("released")

    def gone(self) -> None:
        """The node answered a keepalive 404 ``session not found``: the session is gone."""
        self._gone.set()

    def stop_funding(self) -> None:
        """A renewal was refused for good."""
        if not self._funded().done():
            self._funded().set_result("funding_stopped")

    async def ended(self) -> FundingEnd | None:
        return await asyncio.shield(self._funded())

    async def kept_alive(self, path: str, in_flight: Callable[[], bool]) -> None:
        self.kept.append(path)
        await self._gone.wait()

    async def stop(self) -> None:  # NOSONAR - async by protocol (Reservation)
        self.stops += 1
        self._stopped.set()
        if not self._funded().done():
            self._funded().set_result(None)  # the engine's own stop: no funding end to report

    async def forward(  # NOSONAR - async by protocol (Reservation)
        self, request: ProxiedRequest
    ) -> ScriptedProxiedReply:
        if self._stopped.is_set():
            raise SessionAppUnavailable("the session has ended")
        self.forwarded.append(request)
        step = self.replies.pop(0) if self.replies else echo(request)
        if isinstance(step, SessionAppUnavailable):
            raise step
        return ScriptedProxiedReply(step, self._stopped)

    async def connect(  # NOSONAR - async by protocol (Reservation)
        self, request: ProxiedRequest
    ) -> ScriptedSocket:
        if self._stopped.is_set():
            raise SessionAppUnavailable("the session has ended")
        step = self.sockets.pop(0) if self.sockets else ScriptedSocket()
        if isinstance(step, SessionAppUnavailable):
            raise step
        self.connected.append(step.opened(request, self._stopped))
        return step


@dataclass
class ScriptedReservations(ScriptedStreamTransport):
    reservations: list[ScriptedReservation | RunnerCallError] = field(default_factory=list)
    reserved: list[ScriptedReservation] = field(default_factory=list)
    stopped_addresses: list[str] = field(default_factory=list)  # stop_reserved, after a restart

    async def reserve(
        self,
        runner: Runner,
        credential: str | None,
        on_signed: OnSigned | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> ScriptedReservation:
        del timeout_s
        self.calls.append((runner.url, credential))
        if not self.reservations:
            raise AssertionError("ScriptedReservations ran out of reservations")
        step = self.reservations.pop(0)
        # signed before the request
        signed = await self.signs.report(on_signed, step.payments, step.payment_sent)
        if isinstance(step, RunnerCallError):
            raise signed_as(step, signed)
        step.signed = signed
        self.reserved.append(step)
        return step

    async def stop_reserved(  # NOSONAR - async by protocol (ReservationTransport)
        self, control_url: str
    ) -> None:
        self.stopped_addresses.append(control_url)
