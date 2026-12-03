"""Persistent sessions over REST (ISS-27, D70): open, read, list and close one, and use it through its
proxy. Work routes, typed against ``WorkApi``, mounted with the job routes by ``mount_work_routes``.

**The answers.** An open is 201 with the session, ``Location`` and ``Livepeer-Job-Id``, or 200 with
``Idempotent-Replayed: true`` when its ``operation_ref`` already named one (D70 point 5). A list pages as
the jobs list does (ISS-29). A close is 200 with the session as it ended.

**The proxy.** ``{proxy_path}/{path}`` takes GET, POST, PUT, PATCH and DELETE, and sends the request to
the session's app: the path after ``/app`` (the app's root is ``{proxy_path}/``), the query as the caller
wrote it, the caller's headers but its credentials, cookies, framing and ``Livepeer-*`` (``to_app``), and
the body, bounded as every ``/v1/`` body is. The app's answer streams back as it arrives, an event stream
included, with its own status and its headers but framing, cookies and any that may name the runner's
address (``from_app``, P2). The app's own error statuses are its answer; the engine answers with a problem
only before the app does: 404 for a session that is not the caller's or not open, 502
``session_app_unavailable`` for an app it cannot reach. The query is the app's, so this route reads no
query name of its own and refuses none (``passes_its_query``).
"""

import re
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.types import Send

from livepeer_builder.api import WorkApi
from livepeer_builder.contracts import ActorContext, ProxiedRequest, Session, SessionRequest
from livepeer_builder.contracts.paging import SESSIONS, job_cursor
from livepeer_builder.contracts.sessions import PROXY_PATH, to_app
from livepeer_builder.errors import InvalidRequest, SessionAppUnavailable
from livepeer_builder.http.auth import actor_dependency
from livepeer_builder.http.paging import QueryCursor, link_next
from livepeer_builder.http.query_names import engine_routes, passes_its_query
from livepeer_builder.http.replies import JOB_ID_HEADER, replayed

SESSION_LOCATION = "/v1/sessions/{session_id}"
PROXIED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_APP_PATH = {
    "name": "path",
    "in": "path",
    "required": True,
    "schema": {"type": "string"},
    "description": "The path on the session's app, after `/app/` (empty: its root); the query is the app's",
}
_AFTER_APP = re.compile(r"/v1/sessions/[^/]+/app(/.*)?$")  # what follows /app, as the caller wrote it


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

    @app.post(
        "/v1/sessions",
        response_model=Session,
        status_code=201,
        responses={200: {"model": Session, "description": "The session the `operation_ref` already named"}},
    )
    async def open_session(actor: Actor, body: SessionRequest) -> Response:
        session = await engine.sessions.open(actor, body)
        replay = replayed()
        location = SESSION_LOCATION.format(session_id=session.id)
        headers = {"Location": location, JOB_ID_HEADER: str(session.job_id), **replay}
        status = 200 if replay else 201
        return JSONResponse(session.model_dump(mode="json"), status_code=status, headers=headers)

    @app.get("/v1/sessions")
    async def list_sessions(
        actor: Actor,
        request: Request,
        response: Response,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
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
        # the path after /app is read as the caller wrote it: the route's own copy of it is decoded
        raw = request.scope.get("raw_path") or request.url.path.encode()
        after = _AFTER_APP.search(raw.decode("latin-1"))
        try:
            proxied = ProxiedRequest(
                method=request.method,  # one of PROXIED_METHODS: the route takes no other
                path=(after.group(1) if after else None) or "/",
                query=request.scope["query_string"].decode("latin-1"),
                headers=to_app(
                    (name.decode("latin-1"), value.decode("latin-1")) for name, value in request.headers.raw
                ),
                body=await request.body(),
            )
        except ValidationError as invalid:
            raise InvalidRequest(invalid.errors()[0]["msg"]) from None
        reply = await engine.sessions.forward(actor, session_id, proxied)
        return _ProxiedResponse(
            reply.chunks(),
            status_code=reply.status_code,
            headers=dict(reply.headers),
            background=BackgroundTask(reply.aclose),
        )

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
