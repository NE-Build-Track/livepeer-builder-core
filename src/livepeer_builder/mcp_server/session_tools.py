"""The session tools: a persistent app, used from MCP (D73 as amended on 22 December 2026; ISS-27, D70).

Each tool is a call on ``engine.sessions``, the service REST's session routes call, so permissions,
ownership, limits, the repeat of an ``operation_ref`` and every ending are that service's. Nothing here
keeps a session alive or ends one by a clock of its own: the engine's keepalive (``keepalive_path``), its
idle limit and ``max_duration_s`` do. ``max_duration_s`` has a lower default and a lower ceiling than
REST's, since a model that stops half way closes nothing, and with a keepalive it is the only limit left.

``open_session`` can send the app's first request itself (``first_call``), the one tool with two facade
calls: the engine ends a session not used within 10 s of its open, and a model may take longer than that
to make its next call. Once a session is open the tool always answers with it, also when that first request
failed, and as it ended when it ended meanwhile. A session whose id was told to nobody is closed: the call
was cancelled or broke, or its client had gone before the answer was sent, and no other call told the id
either (``mcp_server/delivery.py``).

``call_session`` reads the app's whole answer, up to ``LPB_MCP_MAX_RESULT_BYTES`` and within ``timeout_s``:
the proxy has no limit of its own on either, and an answer left open would hold the session.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, ContentBlock, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from livepeer_builder.api import WorkApi
from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import (
    OPERATION_REPLAYED,
    ActorContext,
    ProxiedRequest,
    Session,
    SessionRequest,
)
from livepeer_builder.contracts.jobs import HttpMethod
from livepeer_builder.contracts.paging import SESSIONS, job_cursor
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.errors import EngineError, NotFound, SessionAppUnavailable
from livepeer_builder.mcp_server.auth import delivery_of
from livepeer_builder.mcp_server.calls import (
    READ,
    AppName,
    Ctx,
    Detached,
    OptionalText,
    SessionId,
    answered,
    as_actor,
    checked,
    decoded,
    detach,
    shown,
    with_liveness,
)
from livepeer_builder.mcp_server.delivery import Opened, Opening, Openings
from livepeer_builder.mcp_server.results import (
    DEFAULT_CONTENT_TYPE,
    AppAnswer,
    answer,
    app_answer,
    invalid_arguments,
    problem_of,
    tool_error,
    with_content,
)

DEFAULT_MAX_DURATION_S = 600  # REST's is an hour
LONGEST_MAX_DURATION_S = 3600  # or LPB_SESSION_MAX_DURATION_S, REST's only ceiling, when that is lower
DEFAULT_IDLE_TIMEOUT_S = 30  # REST's too, and about when livepeer/node drops a quiet session
Method = Annotated[HttpMethod, Field(description="The HTTP method the app's route takes")]
AppPath = Annotated[str, Field(description="The app's route, such as /status, without its query")]
AppQuery = Annotated[str, Field(description="The query string, already encoded, without the '?'")]
Payload = Annotated[dict[str, Any] | None, Field(description="The JSON body the app receives")]
RawBody = Annotated[
    OptionalText, Field(description="A non-JSON body, base64; needs content_type. Not with payload")
]
Timeout = Annotated[float, Field(gt=0, le=3600, description="The app's whole answer, in seconds")]


class AppCall(BaseModel):
    """One request to a session's app."""  # models read this: it is in open_session's schema

    model_config = ConfigDict(extra="forbid")  # a misnamed body would be a paid request without one

    method: Method
    path: AppPath
    query: AppQuery = ""
    payload: Payload = None
    raw_body_base64: RawBody = None
    content_type: str | None = None
    timeout_s: Timeout = 60.0

    @field_validator("content_type")
    @classmethod
    def _header(cls, value: str | None) -> str | None:
        if value is not None and any(ord(c) < 32 or ord(c) > 126 for c in value):
            raise ValueError("Invalid content type")
        return value if value and value.strip() else None  # a blank one is none

    @model_validator(mode="after")
    def _one_body(self) -> "AppCall":
        if self.payload is not None and self.raw_body_base64 is not None:
            raise ValueError("Use either payload or raw_body_base64")
        if self.raw_body_base64 is not None and self.content_type is None:
            raise ValueError("raw_body_base64 requires an explicit content_type")
        return self

    def proxied(self) -> ProxiedRequest:
        """The request as the engine sends it. A path the contract refuses is a ``ValidationError``. The
        proxy does not decompress, and a model reads no gzip, so the app is asked for plain bytes."""
        body = b""
        content_type = self.content_type
        if self.raw_body_base64 is not None:
            body = decoded(self.raw_body_base64)
        elif self.payload is not None:
            body = json.dumps(self.payload).encode()
            content_type = content_type or "application/json"
        headers: tuple[tuple[str, str], ...] = (("accept-encoding", "identity"),)
        if content_type:
            headers += (("content-type", content_type),)
        return ProxiedRequest(
            method=self.method, path=self.path, query=self.query, headers=headers, body=body
        )


class OpenedSession(BaseModel):
    session: Session
    replayed: bool = Field(description="The operation_ref already named this session: nothing was opened")
    first_answer: AppAnswer | None = Field(default=None, description="The app's answer to first_call")
    first_error: dict[str, Any] | None = Field(
        default=None, description="Why first_call has no answer, as an error of call_session"
    )
    note: str | None = None


class Sessions(BaseModel):
    sessions: list[Session]
    next_cursor: str | None = None  # pass as ``cursor`` for the next page; None on the last one


def register_session_tools(
    server: MCPServer[Any], engine: WorkApi, settings: EngineSettings, detached: Detached
) -> None:
    max_bytes = settings.mcp_max_result_bytes
    longest = min(LONGEST_MAX_DURATION_S, settings.session_max_duration_s)
    max_duration = min(DEFAULT_MAX_DURATION_S, longest)
    idle_timeout = min(DEFAULT_IDLE_TIMEOUT_S, settings.session_max_idle_s)

    def abandon(actor: ActorContext, session_id: UUID) -> None:
        detach(asyncio.ensure_future(engine.sessions.close(actor, session_id)), detached)

    openings = Openings(abandon)

    async def ask(
        actor: ActorContext, session_id: UUID, request: ProxiedRequest, timeout_s: float
    ) -> tuple[AppAnswer, list[ContentBlock], bool]:
        """One request to the app and its answer, read to the end, the cap or the timeout, and whether the
        session ended under it. A request that was sent and got no whole answer may have done its work: only
        a ``GET`` is safe to send again."""
        acts = request.method != "GET"
        try:
            async with asyncio.timeout(timeout_s):
                reply = await engine.sessions.forward(actor, session_id, request)
                try:
                    content = await _read(reply.chunks(), max_bytes)
                except SessionAppUnavailable as broken:
                    raise SessionAppUnavailable(str(broken), may_have_acted=acts) from None
                finally:
                    await reply.aclose()  # an answer left open would hold the session
        except TimeoutError:
            raise SessionAppUnavailable(
                f"the session's app did not finish its answer within {timeout_s:g} s; it may have acted on "
                "the request, and the session is still open",
                may_have_acted=acts,
            ) from None
        headers = dict(reply.headers)
        if content is not None:
            cut_off = reply.cut_off
            shown_as = app_answer(session_id, reply.status_code, headers, content, cut_off=cut_off)
            return *shown_as, cut_off
        return (
            AppAnswer(
                session_id=session_id,
                status_code=reply.status_code,
                content_type=headers.get("content-type", DEFAULT_CONTENT_TYPE),
                size_bytes=None,
                note=_over_the_cap(session_id, request, max_bytes),
            ),
            [],
            False,
        )

    @server.tool(
        title="Open a session",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
        ),
    )
    async def open_session(
        ctx: Ctx,
        app: AppName,
        first_call: Annotated[
            Any,
            shown(AppCall),
            Field(description="The app's first request, sent as soon as the session opens"),
        ] = None,
        keepalive_path: Annotated[
            OptionalText,
            Field(
                description="A GET route of the app with no side effect, such as /status: the engine asks it "
                "every 10 s, so the session stays open between your calls"
            ),
        ] = None,
        max_duration_s: Annotated[
            int,
            Field(
                gt=0,
                le=longest,
                description="When the engine ends the session whatever happens, in seconds: at most "
                f"{longest}",
            ),
        ] = max_duration,
        operation_ref: Annotated[
            OptionalText, Field(description="Your retry key: a repeat answers the session it opened")
        ] = None,
    ) -> Annotated[CallToolResult, OpenedSession]:
        """Reserve and pay for a persistent runner of one app (its modes list persistent), from your
        allocation, then use it with call_session. It is paid for while it is open: close it with
        close_session when you are done. Pass first_call: a session not used within 10 s of its open ends.
        Without a keepalive_path (yours or the runner's) it ends about 30 s after your last call; with one,
        only close_session, the network or max_duration_s (an hour at most) ends it. WebRTC media
        goes straight to the runner and keeps nothing open: for a stream, pass a keepalive_path, and a
        max_duration_s as long as the stream may last, since it is cut off then. An app may also have a
        lease of its own to renew with call_session, which the keepalive may not do. When first_call fails,
        first_error says why, and the session is still open unless its state says that it ended. A repeated
        operation_ref does not send first_call again."""
        try:
            request = SessionRequest(
                app=app,
                operation_ref=operation_ref,
                max_duration_s=max_duration_s,
                idle_timeout_s=idle_timeout,
                keepalive_path=keepalive_path,
            )
            call = None if first_call is None else AppCall.model_validate(first_call)
            first = None if call is None else (call.proxied(), call.timeout_s)
        except ValidationError as exc:
            return invalid_arguments(exc)
        except EngineError as exc:
            return tool_error(exc)

        async def reserved(actor: ActorContext, opening: Opening) -> OpenedSession:
            session = await engine.sessions.open(actor, request)
            output = OpenedSession(session=session, replayed=OPERATION_REPLAYED.get())
            if not output.replayed:
                opening.opened = Opened(actor, session.id)
            return output

        async def opened(
            actor: ActorContext, reserving: asyncio.Future[OpenedSession]
        ) -> tuple[UUID, CallToolResult]:
            output = await asyncio.shield(reserving)
            session = output.session
            if output.replayed:
                output.note = _of_a_repeat(session, first is not None)
                return session.id, with_content(output, [])
            blocks: list[ContentBlock] = []
            if first is not None:
                try:
                    output.first_answer, blocks, ended = await ask(actor, session.id, *first)
                except EngineError as exc:
                    output.first_error = problem_of(exc)
                    ended = isinstance(exc, NotFound)
                if ended:  # closing it again answers it as it ended, once that is written
                    output.session = await engine.sessions.close(actor, session.id)
            return session.id, with_content(output, blocks)

        async def told(actor: ActorContext) -> CallToolResult:
            # read before anything is paid: a host that did not mount the gate has none
            delivery = delivery_of(ctx.request_context.request.scope)  # type: ignore[union-attr]
            opening = openings.join(actor, request.operation_ref)
            reserving = asyncio.ensure_future(reserved(actor, opening))
            work = asyncio.ensure_future(opened(actor, reserving))
            try:
                session_id, result = await with_liveness(ctx, work)
            except BaseException:  # refused, cancelled or broken: no answer names a session
                # A reserve under way is not cut short: it may be paid, and only its answer says where to
                # stop the runner. It is ended with the endpoint, as whatever is in ``detached`` is.
                work.cancel()
                both = asyncio.gather(reserving, work, return_exceptions=True)
                both.add_done_callback(lambda _: openings.leave(opening, None))
                detach(both, detached)
                raise
            delivery.when_sent(
                str(session_id), lambda sent: openings.leave(opening, session_id if sent else None)
            )
            return result

        return await as_actor(ctx, told)

    @server.tool(
        title="Call a session's app",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
        ),
    )
    async def call_session(
        ctx: Ctx,
        session_id: SessionId,
        method: Method,
        path: AppPath,
        query: AppQuery = "",
        payload: Payload = None,
        raw_body_base64: RawBody = None,
        content_type: OptionalText = None,
        timeout_s: Timeout = 60.0,
    ) -> Annotated[CallToolResult, AppAnswer]:
        """Send one request to your open session's app and return its answer (JSON, text, image, audio or a
        blob). status_code is the app's own: check it, since an app's error is an answer here and not a tool
        error. The app's routes are its own; many start work with a POST and are then polled. An endless
        event stream is not for this tool: it ends at timeout_s with no answer. 404 not_found when the
        session has ended: get_session says how."""
        session = checked("session_id", session_id, UUID)
        if isinstance(session, CallToolResult):
            return session
        try:
            call = AppCall(
                method=method, path=path, query=query, payload=payload, raw_body_base64=raw_body_base64,
                content_type=content_type, timeout_s=timeout_s,
            )  # fmt: skip
            request = call.proxied()
        except ValidationError as exc:
            return invalid_arguments(exc)
        except EngineError as exc:
            return tool_error(exc)

        async def asked(actor: ActorContext) -> CallToolResult:
            async def use() -> tuple[AppAnswer, list[ContentBlock], bool]:
                with openings.used(actor, session):  # in the task, which sees a refusal its caller may not
                    return await ask(actor, session, request, call.timeout_s)

            work = asyncio.ensure_future(use())
            try:
                output, blocks, _ = await with_liveness(ctx, work)
                return with_content(output, blocks)
            except BaseException:
                _give_up(work, detached)
                raise

        return await as_actor(ctx, asked)

    @server.tool(title="Get a session", annotations=READ)
    async def get_session(session_id: SessionId, ctx: Ctx) -> Annotated[CallToolResult, Session]:
        """One of your sessions: its state (opening, open, closed or failed), its limits and, once it ended,
        why (ending). Its id is also its job's: get_job and get_job_cost take it."""
        session = checked("session_id", session_id, UUID)
        if isinstance(session, CallToolResult):
            return session
        return await as_actor(ctx, lambda actor: answered(engine.sessions.get(actor, session)))

    @server.tool(title="List sessions", annotations=READ)
    async def list_sessions(
        ctx: Ctx,
        limit: Annotated[int, Field(ge=1, le=500)] = 20,
        cursor: Annotated[OptionalText, Field(description="next_cursor from the page before; opaque")] = None,
    ) -> Annotated[CallToolResult, Sessions]:
        """Your sessions, newest first, ended ones too. One whose state is open is still paid for: close it
        if you no longer use it."""
        after = None if cursor is None else checked("cursor", cursor, str)
        if isinstance(after, CallToolResult):
            return after

        async def page(actor: ActorContext) -> CallToolResult:
            found = list(await engine.sessions.list_sessions(actor, limit=limit, cursor=after))
            following = job_cursor(found[-1].id, SESSIONS) if len(found) == limit else None
            return answer(Sessions(sessions=found, next_cursor=following))

        return await as_actor(ctx, page)

    @server.tool(
        title="Close a session",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    async def close_session(session_id: SessionId, ctx: Ctx) -> Annotated[CallToolResult, Session]:
        """End your session: its payments stop and its runner is released. Collect what you need from the
        app first. Closing one that already ended answers it as it ended."""
        session = checked("session_id", session_id, UUID)
        if isinstance(session, CallToolResult):
            return session
        return await as_actor(ctx, lambda actor: answered(engine.sessions.close(actor, session)))


def _give_up(work: asyncio.Future[Any], detached: Detached) -> None:
    """End what a tool call waited for. It is not awaited here, where a cancelled call is cancelled again
    at each wait: ``detached`` keeps it until it has let go of its session."""
    if not work.done():
        work.cancel()
        detach(work, detached)


def _of_a_repeat(session: Session, first_call: bool) -> str:
    """What a repeated ``operation_ref`` can do with the session it named, by the session's state. The call
    that opened it may have sent the same ``first_call``, which must not be done twice."""
    unsent = ""
    if first_call and session.state == "failed":  # it reached no app
        unsent = "first_call was not sent. "
    elif first_call:
        unsent = (
            "This repeat did not send first_call, but the call that opened the session may have sent its "
            "own: find out whether the app has it before you send it again. "
        )
    if session.state == "open":
        return f"{unsent}This session was opened before. Use call_session"
    if session.state == "opening":
        return f"{unsent}Another call is still opening this session. Use get_session until it is open"
    return (
        f"{unsent}This session has ended ({session.ending}), and this operation_ref only ever answers it. "
        "A new operation_ref opens another session, which is paid for"
    )


async def _read(chunks: AsyncIterator[bytes], max_bytes: int) -> bytes | None:
    """The whole answer, or ``None`` once it is over ``max_bytes``: the rest is not read."""
    content = bytearray()
    async for chunk in chunks:
        content += chunk
        if len(content) > max_bytes:
            return None
    return bytes(content)


def _over_the_cap(session_id: UUID, request: ProxiedRequest, max_bytes: int) -> str:
    target = proxy_path(session_id) + request.path + (f"?{request.query}" if request.query else "")
    again = "" if request.method == "GET" else ". That sends the request to the app a second time"
    return (
        f"the app's answer is over LPB_MCP_MAX_RESULT_BYTES ({max_bytes}): its bytes are not returned over "
        f"MCP, and the engine does not keep them. Before you close the session, read it over REST, with a "
        f"credential the REST API accepts (an MCP sign-in may not be one): {request.method} {target}{again}"
    )
