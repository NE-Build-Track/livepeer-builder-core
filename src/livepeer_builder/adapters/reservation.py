# Portions of this file are adapted from livepeer-python-gateway (src/livepeer_gateway/selection.py,
# ``reserve_session``, and src/livepeer_gateway/live_runner.py, ``stop_runner_session``, at 7dc2a07),
# https://github.com/livepeer/livepeer-python-gateway, under this license:
#
# MIT License
#
# Copyright (c) 2026 Livepeer Foundation
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""The engine's own reserve of a persistent runner (ISS-27, D70; ``protocols.ReservationTransport``).

The SDK's ``reserve_session`` runs its own discovery and pays inside its cursor, so it cannot keep D54,
D52 and D55, or D43. The engine reserves through its own paid call (``PaidRequest``): a ``POST`` to the
runner's reserve route (its discovery URL), paid as any job is, and answered with the session's
``session_id``, ``app_url`` and ``control_url``. The answer is read as the SDK reads it, and both
addresses must be on the runner's own origin or its orchestrator's, as a challenge's payment address must.
The payment loop the paid call starts keeps running for the reservation, and its result says how the
session ended: a renewal 404 is ``released``, any other 4xx but 408 and 429 ``funding_stopped`` (Q8).

The addresses never leave the engine (D9, P2): the reservation holds them, and a caller sees the engine's
proxy path only. ``forward`` sends one proxied request to ``app_url`` on the reservation's own HTTP
client, which follows no redirect and does not decompress, so the caller gets the app's bytes as the app
wrote them; the answer streams back as it arrives. ``stop`` ends the funding, closes that client (a reply
still streaming ends there) and posts to ``{control_url}/stop`` once, as the SDK's ``stop_runner_session``
does, without following a redirect. It never raises: a session the orchestrator did not hear stop lapses
when its credit runs out.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from livepeer_builder.adapters.payment_events import PaymentEvents, translated
from livepeer_builder.adapters.reply_body import ReplyBody, read_reply
from livepeer_builder.adapters.runner_address import as_built, origin, runner_address
from livepeer_builder.adapters.runner_call import PaidRequest, stop_funding
from livepeer_builder.adapters.session_keepalive import KEEPALIVE_INTERVAL_S, keep_alive, keepalive_path
from livepeer_builder.contracts import CallTimings, PaymentReport, ProxiedRequest, Runner
from livepeer_builder.contracts.sessions import from_app
from livepeer_builder.errors import InvalidRequest, RunnerCallError, SessionAppUnavailable
from livepeer_builder.protocols import FundingEnd
from livepeer_builder.utils import under_zone

_LOG = logging.getLogger(__name__)
RESERVE_LIMIT = 64 * 1024  # a reserve answer is three addresses; more is not one
STOP_TIMEOUT_S = 5.0  # the SDK's stop_runner_session default
SOCKET_FRAME_LIMIT = 16 * 1024 * 1024  # the largest frame relayed from an app, as uvicorn's own default
PROXY_CONNECT_S = 10.0  # connecting to a session's app; its answer then streams for as long as it lasts
SOCKET_CLOSE_S = 2.0  # how long a socket's close waits for the app to answer it
NO_STATUS = 1005  # RFC 6455 7.1.5: the app closed with no status code, a normal close
_FIELDS = ("session_id", "app_url", "control_url")


class SdkReservation:
    """One paid reservation, held by the engine until it is stopped or the orchestrator releases it."""

    def __init__(
        self,
        session_id: str,
        app_url: str,
        control_url: str,
        events: PaymentEvents,
        funding: "asyncio.Task[Any] | None",
        keepalive: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.keepalive = keepalive  # the keepalive path the runner declares, or None
        self.keepalive_interval_s = KEEPALIVE_INTERVAL_S
        self.app_url = app_url  # never on a record or in a log (P2)
        self.control_url = control_url  # to the SecretStore only, for a stop after a restart
        self._events = events
        self.payment_sent = events.signed
        self.timings: CallTimings = events.timer.timings
        self._funding = funding
        self._stopped = False
        self._client: aiohttp.ClientSession | None = None  # the proxy's, opened by its first request
        self._stopping: asyncio.Future[None] | None = None

    @property
    def payments(self) -> tuple[PaymentReport, ...]:
        """With the renewals signed so far; final once ``stop`` has returned."""
        return self._events.payments

    async def ended(self) -> FundingEnd | None:
        """How the funding ended, once it has: ``released`` or ``funding_stopped``. ``None`` for a free
        runner, which is not funded, and for a reservation the engine stopped."""
        funding = self._funding
        if funding is None:
            return None
        await asyncio.wait([funding])  # a cancel of the caller stays the caller's; the funding runs on
        if funding.cancelled():
            return None  # the engine's own stop
        return "released" if funding.result() else "funding_stopped"

    async def kept_alive(self, path: str, in_flight: Callable[[], bool]) -> None:
        """Keep the session alive through its proxy with ``GET {app_url}{path}`` while ``in_flight()`` is
        false, and return once livepeer/node answers that it is gone (``adapters/session_keepalive.py``)."""
        await keep_alive(self.app_url, path, in_flight=in_flight, interval_s=self.keepalive_interval_s)

    async def stop(self) -> None:
        """End the funding, then tell the orchestrator, once. Best effort: errors are logged.

        Every caller awaits the one stop, whichever ending asked first, and a caller cancelled while it
        waits does not cancel it: while the session's credit covers the next interval the signer answers
        482 and the SDK's loop skips the cycle without asking the orchestrator, so it never stops by
        itself, and a stop cut short would leave it paying (ported from John's 893b235c)."""
        self._stopped = True
        if self._stopping is None:
            self._stopping = asyncio.ensure_future(self._stop())
        await asyncio.shield(self._stopping)

    async def _stop(self) -> None:
        await stop_funding(self._funding)
        self._events.ended()
        if self._client is not None:
            await self._client.close()
        await post_stop(self.control_url)

    async def forward(self, request: ProxiedRequest) -> "SdkProxiedReply":
        """``request`` to the app. No connection, or one that broke before the answer began, is
        ``SessionAppUnavailable``; the app's own answer, whatever its status, is the reply."""
        if self._stopped:
            raise SessionAppUnavailable("the session has ended")
        address = self._app_address(request)
        client = self._proxy_client()
        try:
            response = await client.request(
                request.method,
                as_built(address),
                headers=list(request.headers),
                data=request.body or None,
                allow_redirects=False,
                # nothing the caller left out: no Content-Type for a body that had none
                skip_auto_headers=("Accept-Encoding", "User-Agent", "Content-Type"),
            )
        except (aiohttp.ClientError, OSError) as error:  # TimeoutError is an OSError
            # the error's text names the address (P2): the caller is told what happened, not where
            raise SessionAppUnavailable(
                f"the session's app could not be reached ({type(error).__name__})"
            ) from None
        return SdkProxiedReply(response, lambda: self._stopped)

    async def connect(self, request: ProxiedRequest) -> "SdkAppSocket":
        """A WebSocket to the app: ``ws://`` or ``wss://`` for its ``http`` or ``https`` address. Frames are
        relayed as they are; aiohttp answers pings. The caller's subprotocols are offered to the app."""
        if self._stopped:
            raise SessionAppUnavailable("the session has ended")
        address = self._app_address(request)
        client = self._proxy_client()
        url = as_built("ws" + address.removeprefix("http"))  # http → ws, https → wss; sent as written
        offered = dict(request.headers).get("sec-websocket-protocol", "")
        protocols = tuple(name.strip() for name in offered.split(",") if name.strip())
        sent = [(name, value) for name, value in request.headers if name != "sec-websocket-protocol"]
        try:
            socket = await client.ws_connect(
                url,
                headers=sent,
                protocols=protocols,
                max_msg_size=SOCKET_FRAME_LIMIT,
                autoping=True,
                autoclose=False,  # SdkAppSocket answers the app's close: aiohttp's own waits on a code of 0
                timeout=aiohttp.ClientWSTimeout(ws_close=SOCKET_CLOSE_S),
            )
        except _Redirected:
            redirected = "the session's app answered the socket with a redirect, which is not followed"
            raise SessionAppUnavailable(redirected) from None
        except (aiohttp.ClientError, OSError) as error:  # a refused upgrade is a WSServerHandshakeError
            unreached = f"the session's app refused or did not answer the socket ({type(error).__name__})"
            raise SessionAppUnavailable(unreached) from None
        return SdkAppSocket(socket)

    def _app_address(self, request: ProxiedRequest) -> str:
        """The app's address with the request's path and query, built as a runner call's is (#113, C3):
        sent as written, never decoded or resolved. One that cannot be sent is the caller's 400, in words
        that do not name the app (P2)."""
        target = request.path + (f"?{request.query}" if request.query else "")
        try:
            return runner_address(self.app_url, target)
        except RunnerCallError:
            raise InvalidRequest("the proxied path or query cannot be sent as written") from None

    def _proxy_client(self) -> aiohttp.ClientSession:
        if self._client is None:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=PROXY_CONNECT_S)
            # no cookie of its own: from_app and to_app keep the app's cookies from the caller and back
            jar = aiohttp.DummyCookieJar()
            # ws_connect follows redirects and takes no allow_redirects: this refuses each one before it is
            # followed, so a handshake never leaves the app's address (requests pass allow_redirects=False)
            hops = aiohttp.TraceConfig()
            hops.on_request_redirect.append(_refuse_redirect)
            self._client = aiohttp.ClientSession(
                timeout=timeout, auto_decompress=False, cookie_jar=jar, trace_configs=[hops]
            )
            self._client._retry_connection = False  # the caller's one attempt goes out once, never twice
        return self._client


class _Redirected(Exception):
    """A redirect the session proxy does not follow: it follows none, a socket's handshake included."""


async def _refuse_redirect(  # NOSONAR - async: aiohttp awaits each trace callback
    _: object, __: object, hop: aiohttp.TraceRequestRedirectParams
) -> None:
    hop.response.close()  # nothing more is read from it, and nothing is sent where it points
    raise _Redirected


class SdkAppSocket:
    """A WebSocket to a session's app, closed with the reservation's client when the session ends."""

    def __init__(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        self._socket = socket
        self.protocol: str | None = socket.protocol
        self.close_code: int | None = None

    async def receive(self) -> str | bytes | None:
        while True:
            message = await self._socket.receive()
            if message.type == aiohttp.WSMsgType.TEXT:
                return str(message.data)
            if message.type == aiohttp.WSMsgType.BINARY:
                return bytes(message.data)
            if message.type in (aiohttp.WSMsgType.PING, aiohttp.WSMsgType.PONG):
                continue
            if message.type == aiohttp.WSMsgType.CLOSE:  # the app's own close: its code, 0 for none (#229)
                self.close_code = int(message.data) or NO_STATUS
                return None
            self.close_code = self._socket.close_code  # CLOSING, CLOSED or ERROR: the socket is done
            return None

    async def send(self, frame: str | bytes) -> None:
        with contextlib.suppress(aiohttp.ClientError, ConnectionError, RuntimeError):  # closed meanwhile
            if isinstance(frame, str):
                await self._socket.send_str(frame)
            else:
                await self._socket.send_bytes(frame)

    async def close(self) -> None:
        """Close, or answer the app's close; its own answer is waited for ``SOCKET_CLOSE_S`` at most."""
        await self._socket.close()


class SdkProxiedReply:
    """The app's answer as it streams. The headers are passed by ``from_app``: none names an address."""

    def __init__(self, response: aiohttp.ClientResponse, stopped: Callable[[], bool]) -> None:
        self._response = response
        self._stopped = stopped
        self.status_code = response.status
        raw = ((name.decode("latin-1"), value.decode("latin-1")) for name, value in response.raw_headers)
        self.headers = from_app(raw)

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._response.content.iter_any():
                yield chunk
        except (aiohttp.ClientError, OSError):
            if self._stopped():
                return  # the session ended under it: the body ends here
            # the app dropped the connection mid-answer: not the end of its body, and not where it is (P2)
            raise SessionAppUnavailable("the session's app broke off its answer") from None
        except RuntimeError:
            if not self._stopped():
                raise
            return  # aiohttp's word for a read after the stop closed the connection: the body ends here too
        finally:
            self._response.release()

    async def aclose(self) -> None:  # NOSONAR - async by protocol (ProxiedReply)
        self._response.close()


async def reserve(
    paid: PaidRequest,
    runner: Runner,
    events: PaymentEvents,
    timeout_s: float,
    trusted_suffixes: tuple[str, ...] = (),
) -> SdkReservation:
    """The paid reserve. A refusal is the paid call's own error (a 503 after signing fails over, D52). An
    answer without the three addresses, or with one on another origin, is a paid failure: what it
    reserved is stopped, when its stop address may be called."""
    keepalive = keepalive_path(runner.metadata)  # before the paid call: nothing after it may fail unstopped
    async with paid.client_session(aiohttp.ClientTimeout(total=timeout_s)) as session:
        with translated(events):
            response, funding = await paid.answer(session)
            try:
                body = await read_reply(response, RESERVE_LIMIT)
            except BaseException:
                await stop_funding(funding)
                events.ended()
                raise
            finally:
                response.release()
    try:
        session_id, app_url, control_url = _reserved(body, runner, trusted_suffixes)
    except _Unusable as unusable:
        await stop_funding(funding)
        events.ended()
        if unusable.control_url:
            await post_stop(unusable.control_url)
        raise events.error("http", str(unusable), status_code=response.status) from None
    return SdkReservation(session_id, app_url, control_url, events, funding, keepalive)


class _Unusable(Exception):
    def __init__(self, message: str, control_url: str) -> None:
        super().__init__(message)
        self.control_url = control_url  # one the engine may call, to stop what it reserved, or ""


def _reserved(
    body: ReplyBody,
    runner: Runner,
    trusted_suffixes: tuple[str, ...] = (),
) -> tuple[str, str, str]:
    """The three addresses, read as ``reserve_session`` reads them, each on an origin the engine calls.

    ``trusted_suffixes`` (ISS #366) widens the allowed origins for a runner whose own origin is already
    under one of them: its ``app_url``/``control_url`` may then name any host under the same DNS zone.
    A suffix is matched at a label boundary, so ``a.b.livepeer.vip`` is under ``livepeer.vip`` while
    ``evilivepeer.vip`` and ``livepeer.vip.evil.example`` are not."""
    if body.size_bytes is not None and body.size_bytes > RESERVE_LIMIT:  # read_reply kept none of it
        raise _Unusable(f"runner session response is larger than {RESERVE_LIMIT} bytes", "")
    try:
        data = json.loads(body.content) if body.content else None
    except (ValueError, RecursionError):
        data = None
    found = {name: _text(data.get(name)) if isinstance(data, dict) else "" for name in _FIELDS}
    runner_origins = (
        origin(runner.url),
        origin(runner.orchestrator_url) if runner.orchestrator_url else None,
    )
    allowed: set[str] = {o for o in runner_origins if o is not None}
    # The exception applies only when the runner's own origin is already under a trusted zone (#366).
    zones = tuple(suffix for suffix in trusted_suffixes if _under_any(allowed, suffix))
    control = found["control_url"] if _callable_origin(found["control_url"], allowed, zones) else ""
    for name in _FIELDS:
        if not found[name]:
            raise _Unusable(f"runner session response missing {name}", control)
    for name in ("app_url", "control_url"):
        if not _callable_origin(found[name], allowed, zones):
            raise _Unusable(f"runner session response names {name} on another origin", control)
    return found["session_id"], found["app_url"], found["control_url"]


def _callable_origin(address: str, allowed: set[str], zones: tuple[str, ...]) -> bool:
    """Whether the engine may call ``address``: on an allowed origin, or under a trusted zone when its
    own runner is one too (#366)."""
    own = origin(address)
    if own is None:
        return False
    if own in allowed:
        return True
    return any(under_zone(own, zone) for zone in zones)


def _under_any(origins: set[str], suffix: str) -> bool:
    return any(under_zone(own, suffix) for own in origins)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def stop_address(control_url: str) -> str:
    """``{control_url}/stop`` as the SDK's ``_join_endpoint`` builds it: ``/stop`` ends the path, a query
    stays and a fragment goes. Built by ``runner_address`` (#113, C3), so it is sent as written, never
    decoded or resolved, and stays under the control URL's path; a ``RunnerCallError`` when it cannot."""
    parts = urlsplit(control_url)
    query = f"?{parts.query}" if parts.query else ""
    return runner_address(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")), "/stop" + query)


async def post_stop(control_url: str) -> None:
    """``POST {control_url}/stop``, as ``stop_runner_session`` sends it: no body, no credential (the node
    checks none), no redirect followed. Logged, never raised."""
    try:
        url = as_built(stop_address(control_url))
        timeout = aiohttp.ClientTimeout(total=STOP_TIMEOUT_S)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(url, allow_redirects=False) as answer,
        ):
            if answer.status == 404:  # the orchestrator released it already: stopped all the same
                _LOG.info("a session was already released", extra={"event": "sessions.stop_released"})
            elif answer.status >= 300:
                _LOG.warning(
                    "a session stop was refused",
                    extra={"event": "sessions.stop_refused", "status": answer.status},
                )
    except (aiohttp.ClientError, OSError, RunnerCallError) as error:  # TimeoutError is an OSError
        _LOG.warning(
            "a session stop could not be sent",
            extra={"event": "sessions.stop_failed", "error_type": type(error).__name__},
        )
