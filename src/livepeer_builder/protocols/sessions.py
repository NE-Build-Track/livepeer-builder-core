"""What a persistent session needs from the transport (ISS-27, D70). Re-exported from
``livepeer_builder.protocols``.

``ReservationTransport`` is optional for a transport, as ``StreamingRunnerTransport`` is (D33): the engine
asks with ``isinstance``, and one without it opens no session. ``SdkRunnerTransport`` has it
(``adapters/reservation.py``), the one place that knows how a session starts, is used and stops.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from livepeer_builder.contracts import CallTimings, Runner, SecretRef

# How funding ended without the engine stopping it: the orchestrator released the session (a renewal
# answered 404), or a renewal was refused for good (any other 4xx but 408 and 429) (D70 (8)).
FundingEnd = Literal["released", "funding_stopped"]


class SessionReply(Protocol):
    """A runner's answer to one request through the session proxy, as it arrives.

    ``session_gone`` is true when the answer is the orchestrator's own: the session is no longer there
    (livepeer/node's ``404 {"error":"session not found"}``). The reply is still the caller's."""

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> tuple[tuple[str, str], ...]: ...

    @property
    def session_gone(self) -> bool: ...

    def __aiter__(self) -> AsyncIterator[bytes]: ...

    async def aclose(self) -> None: ...


class SessionSocket(Protocol):
    """A WebSocket to the runner through the session proxy. ``receive`` returns ``None`` once the runner
    closed it, and ``close_code`` and ``close_reason`` then say how."""

    @property
    def subprotocol(self) -> str | None: ...

    @property
    def close_code(self) -> int | None: ...

    @property
    def close_reason(self) -> str: ...

    async def receive(self) -> str | bytes | None: ...

    async def send(self, data: str | bytes) -> None: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...


class Reservation(Protocol):
    """One paid reservation on a persistent runner, held by the engine. It holds the runner's session
    addresses, which never leave it: no method returns them, and no error names them.

    ``funding_ended`` waits until funding ends by itself and says how; it never returns while the session
    is funded. ``stop`` stops funding first, then asks the orchestrator to release the session, and is
    idempotent: a session the orchestrator already released is stopped."""

    @property
    def manifest_ids(self) -> tuple[str, ...]: ...

    @property
    def payment_sent(self) -> bool: ...

    @property
    def timings(self) -> CallTimings | None: ...

    @property
    def control_url(self) -> str:
        """For the engine's secret store only, so a restart can stop the session. Never logged."""
        ...

    async def funding_ended(self) -> FundingEnd: ...

    async def kept_alive(self, in_flight: Callable[[], bool]) -> FundingEnd:
        """Keep the session alive while ``in_flight()`` is false, and return ``released`` once the
        orchestrator says it is gone. Never returns for a runner that declares no keepalive path."""
        ...

    async def request(
        self,
        method: str,
        path: str,
        query: str,
        headers: tuple[tuple[str, str], ...],
        body: AsyncIterator[bytes] | bytes,
    ) -> SessionReply: ...

    async def websocket(
        self, path: str, query: str, headers: tuple[tuple[str, str], ...], subprotocols: tuple[str, ...]
    ) -> SessionSocket: ...

    async def stop(self) -> None: ...


@runtime_checkable
class ReservationTransport(Protocol):
    """A transport that can reserve a persistent runner (ISS-27).

    ``reserve`` is the paid call to the runner's reserve route (its discovery URL): the 402 is answered as
    for a job, under the same rules (D52 to D55), ``on_signed`` is awaited for each signature, and errors
    are ``RunnerCallError`` with the payment evidence. On success funding keeps running until the
    reservation is stopped. A reply without its session addresses after payment is stopped and raised
    ``RunnerCallError`` (``http``, paid)."""

    async def reserve(
        self,
        runner: Runner,
        credential: str | None,
        on_signed: Callable[[str], Awaitable[None]] | None = None,
        *,
        timeout_s: float,
    ) -> Reservation: ...

    async def stop_reserved(self, control_url: str) -> None:
        """Stop a reservation the engine no longer holds in memory (after a restart), from its stored stop
        address. Best effort: raises on a failure, which the caller logs."""
        ...


class SessionAddresses(Protocol):
    """Where the engine keeps a session's stop address (ISS-27, P2), never on a record, for a stop after a
    restart. The default keeps it in the engine's SecretStore under the session's own name
    (``runtime/session_addresses.py``). The work half names this, and not the SecretStore, which holds
    payment keys (D84); Mike's slice 3 has the same port."""

    async def keep(self, session_id: UUID, address: str) -> SecretRef: ...

    async def read(self, ref: SecretRef) -> str: ...

    async def forget(self, ref: SecretRef) -> None: ...
