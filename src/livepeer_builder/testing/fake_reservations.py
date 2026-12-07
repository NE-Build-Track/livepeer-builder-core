"""``ScriptedReservations``: a runner transport that also reserves persistent runners (ISS-27), scripted.

A test opts in by supplying it as the engine's transport: the engine then opens sessions
(``SessionService``), where a transport that cannot reserve leaves ``sessions.open`` reserved. Each
``reserve`` takes the next of ``reservations``: a ``ScriptedReservation``, which reports its manifests
to the engine's recorder as the real reserve does before its paid request (D54), or a ``RunnerCallError``
the reserve raises. A reservation's funding runs until the test ends it (``release``, ``stop_funding``)
or the engine stops it.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from livepeer_builder.contracts import CallTimings, Runner
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.protocols import FundingEnd, OnSigned
from livepeer_builder.testing.fakes import ScriptedStreamTransport, report_signed


@dataclass
class ScriptedReservation:
    session_id: str = "s-1"
    manifest_ids: tuple[str, ...] = ("manifest-1",)
    payment_sent: bool = True
    app_url: str = "https://orch.example/session/s-1/app"
    control_url: str = "https://orch.example/session/s-1/control"
    timings: CallTimings = field(default_factory=CallTimings)
    stops: int = 0  # how often the engine stopped it
    keepalive: str | None = None  # the keepalive path the runner declares
    kept: list[str] = field(default_factory=list)  # the paths the engine kept it alive with
    _funding: "asyncio.Future[FundingEnd | None] | None" = None
    _gone: asyncio.Event = field(default_factory=asyncio.Event)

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
        if not self._funded().done():
            self._funded().set_result(None)  # the engine's own stop: no funding end to report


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
        await report_signed(on_signed, step.manifest_ids, step.payment_sent)  # signed before the request
        if isinstance(step, RunnerCallError):
            raise step
        self.reserved.append(step)
        return step

    async def stop_reserved(  # NOSONAR - async by protocol (ReservationTransport)
        self, control_url: str
    ) -> None:
        self.stopped_addresses.append(control_url)
