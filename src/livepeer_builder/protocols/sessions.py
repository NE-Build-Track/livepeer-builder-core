"""The protocols of persistent sessions (ISS-27, D70): a reservation of a persistent runner, what reaches
its app through the engine's proxy, and where a session's stop address is kept. Re-exported from
``livepeer_builder.protocols``: they live here because that module is at its size limit.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from livepeer_builder.contracts import (
    CallTimings,
    PaymentReport,
    ProxiedRequest,
    Runner,
    SecretRef,
    SessionEnding,
    SessionRelay,
)

OnSigned = Callable[[PaymentReport], Awaitable[None]]  # as livepeer_builder.protocols names it


# How a reservation's funding ended (ISS-27, D70 point 8): the orchestrator released the session (a renewal
# answered 404), or a renewal was refused for good (any other 4xx but 408 and 429).
FundingEnd = Literal["released", "funding_stopped"]


class Reservation(Protocol):
    """One paid reservation of a persistent runner, held by the engine (ISS-27). Its addresses never
    leave the engine (D9, P2): ``control_url`` goes only to the SecretStore, for a stop after a restart."""

    session_id: str
    app_url: str
    control_url: str
    payment_sent: bool
    timings: CallTimings

    @property
    def payments(self) -> tuple[PaymentReport, ...]:
        """Each payment session, in order (D54). Renewals go on counting; final once ``stop`` returned."""
        ...

    async def ended(self) -> FundingEnd | None:
        """Wait for the funding to end and say how: ``None`` for an unfunded runner or the engine's stop."""
        ...

    keepalive: str | None  # the keepalive path the runner declares, or None (ISS-27)

    async def kept_alive(self, path: str, in_flight: Callable[[], bool]) -> None:
        """Keep the session alive through its proxy with ``GET {app_url}{path}`` every 10 s while
        ``in_flight()`` is false, and 2 s after a probe that failed to send or that a 5xx answered, so two
        misses still leave a third inside the node's 30 s. Return once livepeer/node answers 404 ``session
        not found``, or ``proxy not found`` for a released generated proxy (adapters/session_keepalive)."""
        ...

    async def stop(self) -> None:
        """End the funding and tell the orchestrator, once. Never raises."""
        ...

    async def forward(self, request: ProxiedRequest) -> "ProxiedReply":
        """``request`` to the app at ``app_url``, no redirect followed. An app that cannot be reached is
        ``SessionAppUnavailable``; once the reservation is stopped, a reply still streaming ends."""
        ...

    async def connect(self, request: ProxiedRequest) -> "AppSocket":
        """A WebSocket to the app at ``app_url`` + ``request``'s path. An app that cannot be reached, or
        refuses the upgrade, is ``SessionAppUnavailable``; once the reservation is stopped, it closes."""
        ...


class AppSocket(Protocol):
    """A WebSocket to a session's app (ISS-27). Frames are relayed as they are: text as ``str``, binary
    as ``bytes`` (D70 point 2)."""

    @property
    def protocol(self) -> str | None:
        """The subprotocol the app chose, if any."""
        ...

    @property
    def close_code(self) -> int | None:
        """How the app closed it, once ``receive`` has answered ``None``."""
        ...

    async def receive(self) -> str | bytes | None:
        """The app's next frame, or ``None`` once the socket is closed, by the app or by the session's end."""
        ...

    async def send(self, frame: str | bytes) -> None:
        """A frame to the app; one the socket can no longer take is dropped."""
        ...

    async def close(self) -> None: ...


class SessionSocket(AppSocket, Protocol):
    """A socket to a session's app, as the session manager hands it out: it also says how the session
    ended, once it has (``None`` while it is open, or when the app closed the socket itself)."""

    @property
    def ending(self) -> SessionEnding | None: ...

    @property
    def relay(self) -> SessionRelay:
        """How its session's relayed socket carries its start and end."""
        ...


class ProxiedReply(Protocol):
    """A session app's answer, streamed: its status, its headers as ``from_app`` passes them, its body."""

    status_code: int
    headers: tuple[tuple[str, str], ...]

    def chunks(self) -> AsyncIterator[bytes]:
        """The body as it arrives; it ends early, without an error, when the session ends under it."""
        ...

    async def aclose(self) -> None: ...


class SessionReply(ProxiedReply, Protocol):
    """An answer as ``SessionManager.forward`` hands it on. ``cut_off`` is true once ``chunks`` has ended
    in a session that had ended: the app may have had more to say."""

    cut_off: bool


class SessionAddresses(Protocol):
    """Where the engine keeps a session's stop address (ISS-27, P2), never on a record, for a stop after
    a restart. The default keeps it in the engine's SecretStore under the session's own name. The work
    half names this, and not the SecretStore, which holds payment keys (D84)."""

    async def keep(self, session_id: UUID, address: str) -> SecretRef: ...

    async def read(self, ref: SecretRef) -> str: ...

    async def forget(self, ref: SecretRef) -> None: ...


@runtime_checkable
class ReservationTransport(Protocol):
    """A transport that also reserves persistent runners (ISS-27), as ``StreamingRunnerTransport`` also
    streams: the engine opens no session without one. ``reserve`` is the paid call to the runner's
    reserve route (D53, D54, D52's refusals), and the payment loop it starts keeps the reservation
    funded until it is stopped or released. A paid answer the engine cannot use raises
    ``RunnerCallError`` with the payment evidence, after stopping what it reserved."""

    async def reserve(
        self,
        runner: Runner,
        credential: str | None,
        on_signed: OnSigned | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> Reservation: ...

    async def stop_reserved(self, control_url: str) -> None:
        """Tell the orchestrator to stop a session the engine holds no reservation for any more: one a
        restart found, by the stop address kept in the SecretStore. Never raises."""
        ...
