"""Persistent session routes (ISS-27, D70): open, read, list, close, and the proxy.

``ANY /v1/sessions/{id}/app/{path}`` forwards an HTTP or SSE request to the session's runner, streaming
both ways, and the same path takes a WebSocket upgrade and relays frames. Each request authenticates, and
only the session's own actor may send traffic through it: an admin who may read the session may not use it.

The relay connects to the runner before it accepts the caller's socket, so the runner's subprotocol is the
one accepted. It then sends the engine's first frame, ``{"type": "start", "job_id", "session_id"}``, relays
every frame unchanged (text as text, binary as binary), and when the socket or the session ends sends a
last frame, ``{"type": "end", "job_id", "reason"}`` (D70 (2)). ``reason`` is the session's ending, or
``socket_closed`` when the runner closed the socket while the session stays open. ``LPB_SESSION_RELAY=
verbatim`` adds neither frame (pending Mike): the start is in the upgrade's headers and the end in the
close code and reason. ``http/session_relay.py`` decides both.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response, WebSocket
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse
from starlette.websockets import WebSocketDisconnect

from livepeer_builder.api import ProxiedSocketApi, SessionTrafficApi, WorkApi
from livepeer_builder.contracts import ActorContext, AuthRequest, Session, SessionRequest
from livepeer_builder.errors import EngineError, NotAuthenticated
from livepeer_builder.http.auth import actor_dependency
from livepeer_builder.http.params import QueryInstant
from livepeer_builder.http.query_names import forwarded_route_class
from livepeer_builder.http.replies import replay
from livepeer_builder.http.session_relay import RelayEnd, SessionRelayPlan

_PROXIED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
_POLICY_VIOLATION = 1008  # RFC 6455: the socket is refused for what the caller is or asked


def add_session_routes(app: FastAPI, engine: WorkApi) -> None:
    """Add the session routes to ``app``; the proxy only when the engine runs its own sessions."""
    Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]

    @app.post("/v1/sessions")
    async def open_session(actor: Actor, body: SessionRequest, response: Response) -> Session:
        return replay(response, await engine.sessions.open(actor, body))

    @app.get("/v1/sessions")
    async def list_sessions(
        actor: Actor, limit: Annotated[int, Query(ge=1, le=500)] = 50, before: QueryInstant = None
    ) -> list[Session]:
        return list(await engine.sessions.list_sessions(actor, limit=limit, before=before))

    @app.get("/v1/sessions/{session_id}")
    async def get_session(actor: Actor, session_id: UUID) -> Session:
        return await engine.sessions.get(actor, session_id)

    @app.post("/v1/sessions/{session_id}/close")
    async def close_session(actor: Actor, session_id: UUID) -> Session:
        return await engine.sessions.close(actor, session_id)

    traffic = engine.session_traffic
    if traffic is None:  # supplied sessions: the proxy is theirs to serve
        return

    async def proxy(actor: Actor, session_id: UUID, request: Request) -> Response:
        path = _proxied_path(request)
        headers = tuple(
            (name.decode("latin-1"), value.decode("latin-1")) for name, value in request.headers.raw
        )
        framed = any(name.lower() in ("content-length", "transfer-encoding") for name, _ in headers)
        body: AsyncIterator[bytes] | bytes = request.stream() if framed else b""
        reply = await traffic.request(
            actor, session_id, request.method, path, request.url.query, headers, body
        )

        async def chunks() -> AsyncGenerator[bytes, None]:
            try:
                async for chunk in reply:
                    yield chunk
            finally:
                await reply.aclose()

        return StreamingResponse(
            chunks(),
            status_code=reply.status_code,
            headers=_multi(reply.headers),
            background=BackgroundTask(reply.aclose),
        )

    for route in ("/v1/sessions/{session_id}/app", "/v1/sessions/{session_id}/app/{path:path}"):
        app.router.add_api_route(
            route,
            proxy,
            methods=_PROXIED_METHODS,
            include_in_schema=False,
            route_class_override=forwarded_route_class(
                app.router.route_class
            ),  # the query is the runner's (http/query_names.py)
        )

    async def relay(socket: WebSocket, session_id: UUID) -> None:
        await _relay(engine, traffic, socket, session_id, _proxied_path(socket))

    for route in ("/v1/sessions/{session_id}/app", "/v1/sessions/{session_id}/app/{path:path}"):
        app.add_api_websocket_route(route, relay)


def _proxied_path(connection: Request | WebSocket) -> str:
    """The path after ``/app``, from the route itself. Never a parameter: on ``/app`` alone a ``path``
    parameter would be read from the query, so a caller's ``?path=`` would choose the runner's path."""
    return str(connection.path_params.get("path", ""))


def _multi(headers: tuple[tuple[str, str], ...]) -> dict[str, str]:
    """Starlette takes a mapping; repeated names are joined, as RFC 9110 allows for all but Set-Cookie,
    which the proxy never returns."""
    joined: dict[str, str] = {}
    for name, value in headers:
        joined[name] = f"{joined[name]}, {value}" if name in joined else value
    return joined


async def _relay(
    engine: WorkApi, traffic: SessionTrafficApi, socket: WebSocket, session_id: UUID, path: str
) -> None:
    try:
        actor = await _socket_actor(engine, socket)
        headers = tuple(
            (name.decode("latin-1"), value.decode("latin-1")) for name, value in socket.headers.raw
        )
        subprotocols = tuple(socket.scope.get("subprotocols") or ())
        upstream = await traffic.websocket(actor, session_id, path, socket.url.query, headers, subprotocols)
    except EngineError:  # before the upgrade is accepted: the caller gets the handshake refused
        await socket.close(code=_POLICY_VIOLATION)
        return
    plan = SessionRelayPlan(traffic.relay, upstream.job_id, upstream.session_id)
    await socket.accept(subprotocol=upstream.subprotocol, headers=plan.upgrade_headers())
    try:
        if (start := plan.start_frame()) is not None:
            await socket.send_text(start)
        await _pump(socket, upstream, plan)
    finally:
        await upstream.close()


async def _pump(socket: WebSocket, upstream: ProxiedSocketApi, plan: SessionRelayPlan) -> None:
    to_runner = asyncio.ensure_future(_caller_to_runner(socket, upstream))
    to_caller = asyncio.ensure_future(_runner_to_caller(socket, upstream))
    ended = asyncio.ensure_future(upstream.session_ended())
    try:
        done, _ = await asyncio.wait({to_runner, to_caller, ended}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (to_runner, to_caller, ended):
            task.cancel()
        await asyncio.wait([to_runner, to_caller, ended])
    if to_runner in done:  # the caller left: nothing more to send it
        return
    # A session that ends stops its runner, which may close the socket before ``ended`` is set: the
    # ending is known from the moment it starts, so the caller is told it and not ``socket_closed``.
    how: RelayEnd = upstream.ending or "socket_closed"
    code, reason = plan.close(how, upstream.close_code, upstream.close_reason)
    with contextlib.suppress(Exception):
        if (end := plan.end_frame(how)) is not None:
            await socket.send_text(end)
        await socket.close(code=code, reason=reason)


async def _caller_to_runner(socket: WebSocket, upstream: ProxiedSocketApi) -> None:
    with contextlib.suppress(WebSocketDisconnect):
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("text") is not None:
                await upstream.send(message["text"])
            elif message.get("bytes") is not None:
                await upstream.send(message["bytes"])


async def _runner_to_caller(socket: WebSocket, upstream: ProxiedSocketApi) -> None:
    while (data := await upstream.receive()) is not None:
        if isinstance(data, str):
            await socket.send_text(data)
        else:
            await socket.send_bytes(data)


async def _socket_actor(engine: WorkApi, socket: WebSocket) -> ActorContext:
    """A WebSocket authenticates as an HTTP request does (``http/auth.py``), with the upgrade's headers."""
    auth = AuthRequest(
        method="GET",
        path=socket.url.path,
        headers={key.lower(): value for key, value in socket.headers.items()},
        client_address=socket.client.host if socket.client else None,
    )
    actor = await engine.authenticator.authenticate(auth)
    if actor is None:
        raise NotAuthenticated("a credential is required")
    listener = getattr(socket.app.state, "listener", None)
    if listener is not None:
        listener.check(actor)
    return actor
