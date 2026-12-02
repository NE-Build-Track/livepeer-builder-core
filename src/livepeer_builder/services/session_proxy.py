"""Traffic through an open session (ISS-27, D70 (1)): ``ANY /v1/sessions/{id}/app/{path}``.

The HTTP layer hands each request or WebSocket here; this module checks the caller owns the open
session, filters headers (``contracts/http.py``), and asks the reservation, which alone knows the runner's
address. What comes back holds the session's caller activity for as long as it is open, so a session with
a request or socket under way is never idle.

Every request counts as the caller's activity, whatever the runner answers. An answer that is
livepeer/node's own ``404 {"error":"session not found"}`` means the orchestrator released the session: it
is still the caller's answer, and the session ends ``released``.
"""

import contextlib
from collections.abc import AsyncIterator

from livepeer_builder.contracts import SessionEnding
from livepeer_builder.contracts.http import proxied_request_headers, proxied_response_headers, request_path
from livepeer_builder.errors import InvalidRequest
from livepeer_builder.protocols import SessionReply, SessionSocket
from livepeer_builder.services.session_live import LiveSession


def checked_path(path: str) -> str:
    """The path under ``app_url``, normal as a job's is (#113, C3), always with a leading ``/``."""
    path = path if path.startswith("/") else f"/{path}"
    try:
        return request_path(path)
    except ValueError as error:
        raise InvalidRequest(str(error)) from None


class ProxiedReply:
    """A runner's answer through the proxy. The session counts it open until ``aclose``."""

    def __init__(self, live: LiveSession, reply: SessionReply, held: contextlib.ExitStack) -> None:
        self._live = live
        self._reply = reply
        self._held = held
        if reply.session_gone:
            live.end("released")

    @property
    def status_code(self) -> int:
        return self._reply.status_code

    @property
    def headers(self) -> tuple[tuple[str, str], ...]:
        return proxied_response_headers(self._reply.headers)

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._reply.__aiter__()

    async def aclose(self) -> None:
        try:
            await self._reply.aclose()
        finally:
            self._held.close()


class ProxiedSocket:
    """A runner WebSocket through the proxy. The session counts it open until ``close``.

    ``session_ended`` is set when the session ends while the socket is open; ``ending`` then says how.
    The HTTP layer closes the caller's socket with it."""

    def __init__(self, live: LiveSession, socket: SessionSocket, held: contextlib.ExitStack) -> None:
        self._live = live
        self._socket = socket
        self._held = held
        self.job_id = live.job.id
        self.session_id = live.session.id

    @property
    def subprotocol(self) -> str | None:
        return self._socket.subprotocol

    @property
    def close_code(self) -> int | None:
        return self._socket.close_code

    @property
    def close_reason(self) -> str:
        return self._socket.close_reason

    @property
    def ending(self) -> SessionEnding | None:
        return self._live.ending

    async def session_ended(self) -> None:
        await self._live.ended.wait()

    async def receive(self) -> str | bytes | None:
        data = await self._socket.receive()
        self._live.touch()
        return data

    async def send(self, data: str | bytes) -> None:
        self._live.touch()
        await self._socket.send(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self._socket.close(code, reason)
        finally:
            self._held.close()


async def request(
    live: LiveSession,
    method: str,
    path: str,
    query: str,
    headers: tuple[tuple[str, str], ...],
    body: AsyncIterator[bytes] | bytes,
) -> ProxiedReply:
    held = contextlib.ExitStack()
    held.enter_context(live.connection())
    try:
        reply = await live.reservation.request(
            method.upper(), checked_path(path), query, proxied_request_headers(headers), body
        )
    except BaseException:
        held.close()
        raise
    return ProxiedReply(live, reply, held)


async def websocket(
    live: LiveSession,
    path: str,
    query: str,
    headers: tuple[tuple[str, str], ...],
    subprotocols: tuple[str, ...],
) -> ProxiedSocket:
    held = contextlib.ExitStack()
    held.enter_context(live.connection())
    try:
        socket = await live.reservation.websocket(
            checked_path(path), query, proxied_request_headers(headers), subprotocols
        )
    except BaseException:
        held.close()
        raise
    return ProxiedSocket(live, socket, held)
