"""A paid reservation on a persistent runner (ISS-27, D70): reserve, proxy, stop.

The one place that knows how a session starts, is used and stops (the seam ISS-48 replaces with a
runner's declared start path). The reserve is the engine's own paid call (``adapters/runner_call.py``):
``POST`` to the runner's discovery URL, which is its orchestrator's reserve route
(livepeer/node ``/apps/{runner_id}/session``), answering the 402 under every rule a job's call follows.
The paid reply is ``{session_id, app_url, control_url}``. Funding keeps running after the reply is
read: it is the SDK's ``run_payments()``, as for any metered call, and its result is read, not dropped.

``app_url`` and ``control_url`` are bearer capabilities: on livepeer/node, ``POST {control_url}/stop``
has no credential check, and ``app_url`` reaches the paid runner. They stay in this module. No error it
raises, and no log line it writes, names them: aiohttp's own error text names the host, so it is never
passed on. ``control_url`` leaves only through ``Reservation.control_url``, which the engine puts in its
secret store so a restart can still stop the session.

The stop is vendored from the SDK's ``stop_runner_session`` (livepeer-python-gateway ``live_runner.py``,
the same ``POST {control_url}/stop`` with an empty body) rather than called: the SDK's request follows
redirects, and its errors carry the stop address.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Final

import aiohttp

from livepeer_builder.adapters.runner_address import as_built, origin, runner_address
from livepeer_builder.adapters.runner_call import PaidRequest, PaymentEvents, SdkRunnerStream, stop_funding
from livepeer_builder.adapters.runner_content_type import headers_as_sent
from livepeer_builder.adapters.session_keepalive import KEEPALIVE_INTERVAL_S, keep_alive, keepalive_path
from livepeer_builder.contracts import CallTimings, Runner
from livepeer_builder.contracts.payments import payable_rate
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.protocols.sessions import FundingEnd

_LOG = logging.getLogger(__name__)

REPLY_LIMIT: Final = 64 * 1024  # a reserve reply is three short strings; a longer one is not read
STOP_TIMEOUT_S: Final = 5.0  # the SDK's ``stop_runner_session`` default
CONNECT_TIMEOUT_S: Final = 10.0  # to the session proxy, for each proxied request
# livepeer/node's own answer when a session it proxied is gone (``orchestrator/http.go``, errSessionNotFound)
_GONE_BODY: Final = {"error": "session not found"}
_GONE_LIMIT: Final = 256  # the most of a 404 read to tell the orchestrator's answer from the runner's
_SESSION_FIELDS: Final = ("session_id", "app_url", "control_url")


async def reserve(
    runner: Runner,
    credential: str | None,
    on_signed: Callable[[str], Awaitable[None]] | None,
    *,
    signer_url: str | None,
    retries: int,
    timeout_s: float,
) -> "SdkReservation":
    """The paid reserve. Raises ``RunnerCallError`` as a job's call does; a paid reply that does not name
    the session is stopped and raised ``http`` with its payment evidence."""
    events = PaymentEvents(on_signed)
    signer = signer_url if credential is not None else None
    paid = PaidRequest(
        runner.url,
        method="POST",
        body=b"",
        app=runner.app,
        rate=payable_rate(runner.price_info),
        signer_url=signer,
        signer_headers={"Authorization": f"Bearer {credential}"} if signer is not None else None,
        retries=retries,
        events=events,
        orchestrator_url=runner.orchestrator_url,
        content_type="application/json",
    )
    try:
        async with asyncio.timeout(timeout_s):
            stream = await paid.open(connect_timeout_s=timeout_s)
    except TimeoutError as error:
        if paid.identifying:
            message = f"the signer did not identify itself within {timeout_s:g}s"
            raise events.error("payment", message, reason="signer_unavailable") from error
        raise events.error("timeout", f"no reserve reply from {runner.url} within {timeout_s:g}s") from error
    funding = stream.keep_funding()
    try:
        async with asyncio.timeout(timeout_s):
            addresses = await _addresses(stream, runner)
    except BaseException:
        await stop_funding(funding)
        raise
    finally:
        await stream.aclose()
    if addresses is None:
        await stop_funding(funding)
        raise events.error(
            "http", f"the reserve reply from {runner.url} did not name a session", status_code=200
        )
    keepalive = keepalive_path(runner.metadata)
    return SdkReservation(*addresses, funding=funding, events=events, keepalive=keepalive)


async def _addresses(stream: SdkRunnerStream, runner: Runner) -> tuple[str, str, str] | None:
    """``(session_id, app_url, control_url)`` from the reserve reply, or ``None`` when it names no
    session the engine may use: a field is missing or empty, or an address is not on the runner's or its
    orchestrator's own host. A reply over ``REPLY_LIMIT`` is not read further."""
    body = bytearray()
    with contextlib.suppress(RunnerCallError):
        async for chunk in stream:
            body += chunk
            if len(body) > REPLY_LIMIT:
                return None
    try:
        data = json.loads(bytes(body))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    values = [data.get(name) for name in _SESSION_FIELDS]
    if not all(isinstance(value, str) and value.strip() for value in values):
        return None
    session_id, app_url, control_url = (str(value).strip() for value in values)
    allowed = {origin(runner.url), origin(runner.orchestrator_url or runner.url)} - {None}
    if origin(app_url) not in allowed or origin(control_url) not in allowed:
        return None
    return session_id, app_url, control_url


class SdkSessionReply:
    """A proxied answer, as it arrives. A small 404 is read first, to tell the orchestrator's
    ``session not found`` from the runner's own 404; the bytes read are still the caller's."""

    def __init__(self, response: aiohttp.ClientResponse, head: bytes, gone: bool) -> None:
        self._response = response
        self._head = head
        self._gone = gone

    @property
    def status_code(self) -> int:
        return self._response.status

    @property
    def headers(self) -> tuple[tuple[str, str], ...]:
        return headers_as_sent(self._response.raw_headers)

    @property
    def session_gone(self) -> bool:
        return self._gone

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[bytes]:
        if self._head:
            yield self._head
        try:
            async for chunk in self._response.content.iter_any():
                yield chunk
        except (aiohttp.ClientError, OSError) as error:
            raise _unreachable(error) from None

    async def aclose(self) -> None:
        self._response.close()


class SdkSessionSocket:
    def __init__(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        self._socket = socket
        self._reason = ""

    @property
    def subprotocol(self) -> str | None:
        return self._socket.protocol

    @property
    def close_code(self) -> int | None:
        return self._socket.close_code

    @property
    def close_reason(self) -> str:
        return self._reason

    async def receive(self) -> str | bytes | None:
        while True:
            message = await self._socket.receive()
            if message.type == aiohttp.WSMsgType.TEXT:
                return str(message.data)
            if message.type == aiohttp.WSMsgType.BINARY:
                return bytes(message.data)
            if message.type == aiohttp.WSMsgType.CLOSE:
                self._reason = message.extra if isinstance(message.extra, str) else ""
            if message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                return None

    async def send(self, data: str | bytes) -> None:
        if isinstance(data, str):
            await self._socket.send_str(data)
        else:
            await self._socket.send_bytes(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        with contextlib.suppress(Exception):
            await self._socket.close(code=code, message=reason.encode())


class SdkReservation:
    """A held reservation (``protocols.Reservation``)."""

    def __init__(
        self,
        session_id: str,
        app_url: str,
        control_url: str,
        *,
        funding: asyncio.Task[Any] | None,
        events: PaymentEvents,
        keepalive: str | None = None,
    ) -> None:
        self._session_id = session_id
        self._app_url = app_url.rstrip("/")
        self._control_url = control_url.rstrip("/")
        self._funding = funding
        self._events = events
        self._never: asyncio.Future[FundingEnd] = asyncio.get_running_loop().create_future()
        self._http: aiohttp.ClientSession | None = None
        self._stopped = False
        self._stopping: asyncio.Future[None] | None = None
        self.keepalive = keepalive  # the runner's declared keepalive path, or None
        self.keepalive_interval_s = KEEPALIVE_INTERVAL_S

    @property
    def manifest_ids(self) -> tuple[str, ...]:
        return self._events.ids

    @property
    def payment_sent(self) -> bool:
        return self._events.signed

    @property
    def timings(self) -> CallTimings | None:
        return self._events.timer.timings

    @property
    def control_url(self) -> str:
        return self._control_url

    async def kept_alive(self, in_flight: Callable[[], bool]) -> FundingEnd:
        """Keep the session alive while nothing is open through the proxy, and return ``released`` once
        livepeer/node says it is gone (ISS-27, delta (b), pending Mike). A runner that declares no
        keepalive path is never sent one, and this never returns: cancel it."""
        if self.keepalive is None:
            return await asyncio.shield(self._never)  # cancelling this wait leaves ``_never`` to ``stop``
        return await keep_alive(
            self._app_url, self.keepalive, in_flight=in_flight, interval_s=self.keepalive_interval_s
        )

    async def funding_ended(self) -> FundingEnd:
        """``released`` when a renewal answered 404, ``funding_stopped`` for any other ending of the SDK
        loop. A reservation with nothing to fund (a fixed price) never returns."""
        funding = self._funding
        if funding is None:
            return await asyncio.shield(self._never)
        await asyncio.wait([funding])
        if not funding.cancelled() and funding.exception() is None and funding.result() is True:
            return "released"
        return "funding_stopped"

    def _client(self) -> aiohttp.ClientSession:
        if self._stopped:
            raise RunnerCallError("http", "the session is stopped", payment_sent=False)
        if self._http is None:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=CONNECT_TIMEOUT_S, sock_read=None)
            self._http = aiohttp.ClientSession(timeout=timeout, auto_decompress=False)
        return self._http

    def _address(self, path: str, query: str) -> str:
        try:
            address = runner_address(self._app_url, path)
        except RunnerCallError:
            raise RunnerCallError(
                "http", f"the path {path!r} leaves the session", payment_sent=False
            ) from None
        return f"{address}?{query}" if query else address

    async def request(
        self,
        method: str,
        path: str,
        query: str,
        headers: tuple[tuple[str, str], ...],
        body: AsyncIterator[bytes] | bytes,
    ) -> SdkSessionReply:
        address = self._address(path, query)
        try:
            response = await self._client().request(
                method,
                as_built(address),
                data=body,
                headers=list(headers),
                allow_redirects=False,
                skip_auto_headers=("User-Agent", "Content-Type"),
            )
        except (aiohttp.ClientError, OSError) as error:
            raise _unreachable(error) from None
        head, gone = b"", False
        if response.status == 404 and (response.content_length or 0) <= _GONE_LIMIT:
            try:
                head = await response.content.read(_GONE_LIMIT + 1)
            except (aiohttp.ClientError, OSError) as error:
                response.close()
                raise _unreachable(error) from None
            gone = _is_gone(head)
        return SdkSessionReply(response, head, gone)

    async def websocket(
        self, path: str, query: str, headers: tuple[tuple[str, str], ...], subprotocols: tuple[str, ...]
    ) -> SdkSessionSocket:
        address = self._address(path, query)
        try:
            socket = await self._client().ws_connect(
                as_built(address), headers=list(headers), protocols=subprotocols, autoping=True
            )
        except aiohttp.WSServerHandshakeError as error:
            raise RunnerCallError(
                "http", "the session refused the WebSocket", payment_sent=False, status_code=error.status
            ) from None
        except (aiohttp.ClientError, OSError) as error:
            raise _unreachable(error) from None
        return SdkSessionSocket(socket)

    async def stop(self) -> None:
        """Stop funding, then ``POST {control_url}/stop`` once. A 404 is a session already released.
        Every other failure is logged without the address, and the reservation is still stopped here.

        Every caller awaits the one stop, whichever ending asked first, and a caller cancelled while it
        waits does not cancel it (ISS-27, delta (a), pending Mike): the SDK's loop never stops by itself
        while the signer answers 482, so a stop cut short would leave it calling the signer."""
        self._stopped = True
        if self._stopping is None:
            self._stopping = asyncio.ensure_future(self._stop())
        await asyncio.shield(self._stopping)

    async def _stop(self) -> None:
        await stop_funding(self._funding)
        try:
            await stop_reserved(self._control_url)
        except Exception as error:
            _LOG.warning(
                "could not stop a session at its orchestrator",
                extra={"event": "sessions.stop_failed", "error_type": type(error).__name__},
            )
        finally:
            if self._http is not None:
                await self._http.close()
            if not self._never.done():
                self._never.cancel()


async def stop_reserved(control_url: str) -> None:
    """``POST {control_url}/stop`` with no redirect. 2xx and 404 are a stopped session; anything else
    raises ``RunnerCallError`` naming the status only."""
    if origin(control_url) is None:
        raise RunnerCallError("http", "the stored stop address cannot be read", payment_sent=False)
    timeout = aiohttp.ClientTimeout(total=STOP_TIMEOUT_S)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as http,
            http.post(as_built(control_url.rstrip("/") + "/stop"), data=b"", allow_redirects=False) as answer,
        ):
            status = answer.status
    except (aiohttp.ClientError, OSError) as error:
        raise _unreachable(error) from None
    if status >= 300 and status != 404:
        raise RunnerCallError("http", f"the session stop answered HTTP {status}", payment_sent=False)


def _is_gone(head: bytes) -> bool:
    try:
        return bool(json.loads(head) == _GONE_BODY)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False


def _unreachable(error: BaseException) -> RunnerCallError:
    """aiohttp's text names the host it dialed, which here is a session address: only the kind is kept."""
    return RunnerCallError(
        "unreachable", f"the session could not be reached ({type(error).__name__})", payment_sent=False
    )
