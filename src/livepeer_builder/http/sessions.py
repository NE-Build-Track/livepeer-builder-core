"""Persistent sessions over REST (ISS-27, D70): open, read, list and close one, and use it through its
proxy. Work routes, typed against ``WorkApi``, mounted with the job routes by ``mount_work_routes``.

**The answers.** An open is 201 with the session, ``Location`` and ``Livepeer-Job-Id``, or 200 with
``Idempotent-Replayed: true`` when its ``operation_ref`` already named one (D70 point 5). A list pages as
the jobs list does (ISS-29). A close is 200 with the session as it ended.

**The proxy.** ``{proxy_path}/{path}`` takes GET, POST, PUT, PATCH and DELETE, and sends the request to
the session's app: the path after ``/app`` (the app's root is ``{proxy_path}/``), the query as the caller
wrote it, the caller's headers but its credentials, those an authenticator reads from headers of its own
too (``credential_headers``), cookies, framing and ``Livepeer-*`` (``to_app``), and the body, bounded as
every ``/v1/`` body is. The app's answer streams back as it arrives, an event stream
included, with its own status and its headers but framing, cookies and any that may name the runner's
address (``from_app``, P2), and with ``X-Content-Type-Options: nosniff``. The app's own error statuses
are its answer; the engine answers with a problem only before the app does: 404 for a session that is
not the caller's or not open, 502 ``session_app_unavailable`` for an app it cannot reach. The query is
the app's, so this route reads no query name of its own and refuses none (``passes_its_query``).

The app's content is served on the engine's origin, with the content type the app gave it, so that a
browser can use the app. An embedder whose authenticator takes cookies serves the proxy from an origin
of its own (docs/contracts/engine.md#persistent-sessions).
"""

import asyncio
import contextlib
from typing import Annotated
from urllib.parse import quote, unquote
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.requests import HTTPConnection
from starlette.types import Send

from livepeer_builder.api import SessionSocket, WorkApi
from livepeer_builder.contracts import ActorContext, ProxiedRequest, Session, SessionRequest
from livepeer_builder.contracts.paging import MOST_JOBS, SESSIONS, job_cursor
from livepeer_builder.contracts.sessions import PROXY_PATH, credential_headers, to_app
from livepeer_builder.errors import EngineError, InvalidRequest, SessionAppUnavailable
from livepeer_builder.http.auth import actor_dependency, socket_actor
from livepeer_builder.http.paging import PATH_SAFE, QueryCursor, link_next, public_path
from livepeer_builder.http.query_names import engine_routes, passes_its_query
from livepeer_builder.http.replies import JOB_ID_HEADER, replayed
from livepeer_builder.http.session_relay import RelayPlan
from livepeer_builder.problems import PROBLEM_CONTENT_TYPE, Problem, describe

PROXIED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_APP_PATH = {
    "name": "path",
    "in": "path",
    "required": True,
    "schema": {"type": "string"},
    "description": "The path on the session's app, after `/app/` (empty: its root); the query is the app's",
}


class _ProxiedResponse(StreamingResponse):
    """The app's answer. One the app broke off ends without its closing message, so the caller sees a cut
    transfer and not a short complete body, as a job stream does (``http/streaming.py``)."""

    async def stream_response(self, send: Send) -> None:
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        try:
            async for chunk in self.body_iterator:
                body = chunk if isinstance(chunk, bytes | memoryview) else chunk.encode(self.charset)
                await send({"type": "http.response.body", "body": body, "more_body": True})
        except SessionAppUnavailable:
            return  # the server closes the connection without the last chunk
        await send({"type": "http.response.body", "body": b"", "more_body": False})


@engine_routes
def add_session_routes(app: FastAPI, engine: WorkApi) -> None:
    """Add the session routes and the session proxy to ``app``."""
    Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]
    credentials = credential_headers(engine.authenticator)  # the engine's authenticators' own headers

    @app.post(
        "/v1/sessions",
        response_model=Session,
        status_code=201,
        responses={200: {"model": Session, "description": "The session the `operation_ref` already named"}},
    )
    async def open_session(actor: Actor, body: SessionRequest, request: Request) -> Response:
        session = await engine.sessions.open(actor, body)
        replay = replayed()
        # Below the path the open was sent to, so a mount or a proxy's prefix is kept, as an async submit's
        # ``Location`` keeps it (``http/job_handles.py``, review of #106).
        location = f"{public_path(request).rstrip('/')}/{session.id}"
        headers = {"Location": location, JOB_ID_HEADER: str(session.job_id), **replay}
        status = 200 if replay else 201
        return JSONResponse(session.model_dump(mode="json"), status_code=status, headers=headers)

    @app.get("/v1/sessions")
    async def list_sessions(
        actor: Actor,
        request: Request,
        response: Response,
        limit: Annotated[int, Query(ge=1, le=MOST_JOBS)] = 50,
        cursor: QueryCursor = None,
    ) -> list[Session]:
        """Newest first. A full page has a `Link: rel="next"` header whose `cursor` continues after its
        last session (ISS-29)."""
        sessions = list(await engine.sessions.list_sessions(actor, limit=limit, cursor=cursor))
        following = job_cursor(sessions[-1].id, SESSIONS) if sessions else None
        link_next(request, response, count=len(sessions), limit=limit, cursor=following)
        return sessions

    @app.get("/v1/sessions/{session_id}")
    async def get_session(actor: Actor, session_id: UUID) -> Session:
        return await engine.sessions.get(actor, session_id)

    @app.post("/v1/sessions/{session_id}/close")
    async def close_session(actor: Actor, session_id: UUID) -> Session:
        return await engine.sessions.close(actor, session_id)

    @passes_its_query
    async def proxy(actor: Actor, session_id: UUID, request: Request) -> StreamingResponse:
        proxied = to_the_app(request, request.method, await request.body(), credentials)
        reply = await engine.sessions.forward(actor, session_id, proxied)
        answer = _ProxiedResponse(
            reply.chunks(), status_code=reply.status_code, background=BackgroundTask(reply.aclose)
        )
        # Each of the app's fields, in the app's order: a dict kept the last of two with one name, so one of
        # two ``Vary`` or ``Content-Security-Policy`` fields was lost (review of #106). The app's content type
        # is kept, for a browser that uses the app, and is never sniffed: the app is served on the engine's
        # origin (review of #106, as the job result route).
        answer.raw_headers = [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in reply.headers
            if name.lower() != "x-content-type-options"
        ]
        answer.raw_headers.append((b"x-content-type-options", b"nosniff"))
        return answer

    @app.websocket(PROXY_PATH + "/{path:path}")
    async def relay(websocket: WebSocket, session_id: UUID) -> None:
        """A WebSocket to the session's app (D70 point 2 as amended). A refusal answers the upgrade with
        its problem. An accepted socket carries its start and end by the session's ``relay``
        (``http/session_relay.py``); every other frame is the app's or the caller's, as it was sent."""
        try:
            actor = await socket_actor(engine, websocket)  # jobs.run alone, as the HTTP proxy asks (no get)
            socket = await engine.sessions.connect(
                actor, session_id, to_the_app(websocket, "GET", b"", credentials)
            )
        except EngineError as refused:
            await refuse(websocket, describe(refused))
            return
        plan = RelayPlan(socket.relay, session_id)
        try:
            await websocket.accept(subprotocol=socket.protocol, headers=plan.upgrade_headers())
            if (start := plan.start_frame()) is not None:
                await websocket.send_text(start)
            if await relayed(websocket, socket):  # the app's side closed: by the app, or as the session ended
                ended = socket.ending or "app_closed"
                code, reason = plan.close(ended, socket.close_code)
                with contextlib.suppress(WebSocketDisconnect, RuntimeError):  # the caller may have left too
                    if (end := plan.end_frame(ended)) is not None:
                        await websocket.send_text(end)
                    await websocket.close(code=code, reason=reason)
        finally:
            await socket.close()

    for method in PROXIED_METHODS:
        app.add_api_route(
            PROXY_PATH + "/{path:path}",
            proxy,
            methods=[method],
            name=f"proxy_session_{method.lower()}",
            response_class=StreamingResponse,
            responses={
                200: {"description": "The app's own answer: its status, headers and body, streamed"},
                502: {"description": "`session_app_unavailable`: the app could not be reached"},
            },
            openapi_extra={"parameters": [_APP_PATH]},  # read from the request itself, as written
        )


def to_the_app(
    connection: HTTPConnection,
    method: str,
    body: bytes,
    credentials: frozenset[str] = frozenset(),
) -> ProxiedRequest:
    """What the session's app receives: the path after ``/app`` as the caller wrote it (``app_path``), the
    query as written, the headers ``to_app`` passes, less ``credentials``, the headers the engine's
    authenticators read a credential from, and the body."""
    sent = connection.headers.raw
    try:
        return ProxiedRequest(
            method=method,  # one of PROXIED_METHODS: the routes take no other
            path=app_path(connection),
            query=connection.scope["query_string"].decode("latin-1"),
            headers=to_app(
                ((name.decode("latin-1"), value.decode("latin-1")) for name, value in sent), credentials
            ),
            body=body,
        )
    except ValidationError as invalid:
        raise InvalidRequest(invalid.errors()[0]["msg"]) from None


def app_path(connection: HTTPConnection) -> str:
    """The path the session's app receives: what the route matched after ``/app/``, as the caller wrote it.

    The route matches the decoded path, so its own copy (``path_params["path"]``) has every escape decoded,
    and the app must be the one to read a ``%2F`` or a ``%3F``. The written form is the end of ``raw_path``
    that decodes to that copy. It is found by where the route's match ends, not by looking for ``/app`` in
    the text: with an escape before it (``/%61pp/x``) that text is not there, and the app was sent ``/``
    (review of #106).

    Each end that begins after a ``/`` is decoded, from the longest. A shorter end decodes to a shorter text,
    so the first that is shorter than the route's copy ends the search: only the ends that begin in the
    route's own prefix are ever decoded, however long the path.

    When none decodes to the copy, the request is refused (``InvalidRequest``, 400). The ``/`` before the
    app's path was then itself written as an escape (``/app%2Fa%2Fb``, which the route still matches, as
    ``a/b``): an encoded separator, refused as one inside the app's path is (``request_path``). Sent on
    escaped again, both would have arrived as real ones (review of #347). A server that decoded the path
    by another rule than ``unquote`` is refused too, as what the caller wrote cannot be told. Only a server
    that gives no ``raw_path`` at all has the route's copy sent, escaped again: there is no escape to lose."""
    matched = str(connection.path_params.get("path", ""))
    raw = connection.scope.get("raw_path")
    if not isinstance(raw, bytes):
        return "/" + quote(matched, safe=PATH_SAFE)
    written = raw.decode("latin-1")
    begins = written.find("/") + 1
    while begins:
        end = written[begins:]
        decoded = unquote(end)
        if decoded == matched:
            return "/" + end
        if len(decoded) < len(matched):
            break
        begins = written.find("/", begins) + 1
    raise InvalidRequest(
        "the app's path cannot be read from the path as written: the slash before it must be a literal /, "
        "not %2F"
    )


async def relayed(websocket: WebSocket, socket: SessionSocket) -> bool:
    """Relay frames both ways until one side closes: ``True`` when the app's side did. Each side waits for
    its frame to be taken before it reads the next, so no frame queues up in the engine."""

    async def to_caller() -> None:
        while (frame := await socket.receive()) is not None:
            if isinstance(frame, str):
                await websocket.send_text(frame)
            else:
                await websocket.send_bytes(frame)

    async def to_app() -> None:
        while (message := await websocket.receive())["type"] != "websocket.disconnect":
            text, data = message.get("text"), message.get("bytes")
            await socket.send(text if text is not None else data or b"")

    app_side, caller_side = asyncio.ensure_future(to_caller()), asyncio.ensure_future(to_app())
    try:
        await asyncio.wait({app_side, caller_side}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for side in (app_side, caller_side):
            side.cancel()
        await asyncio.gather(app_side, caller_side, return_exceptions=True)
    return app_side.done() and not app_side.cancelled() and app_side.exception() is None


async def refuse(websocket: WebSocket, problem: Problem) -> None:
    """The upgrade answered with the problem, as HTTP would, where the server can send it; else closed
    with 1008 (the caller's to fix) or 1011, and the problem's code as the reason."""
    if "websocket.http.response" in websocket.scope.get("extensions", {}):
        answer = JSONResponse(problem.body, problem.status, problem.headers, media_type=PROBLEM_CONTENT_TYPE)
        await websocket.send_denial_response(answer)
        return
    await websocket.close(code=1008 if problem.status < 500 else 1011, reason=problem.code)
