"""What every tool is made of: its context, the arguments it checks itself, and one call as the signed-in
actor. ``tools.py`` and ``session_tools.py`` declare the tools."""

import asyncio
import base64
from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID

from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, BeforeValidator, Field, TypeAdapter, ValidationError, WithJsonSchema

from livepeer_builder.contracts import ActorContext
from livepeer_builder.contracts.common import CursorText, StoredText
from livepeer_builder.errors import EngineError, InvalidRequest
from livepeer_builder.mcp_server.auth import actor_of
from livepeer_builder.mcp_server.results import answer, invalid_arguments, tool_error

Ctx = Context[Any, Any]
Detached = set[asyncio.Future[Any]]
"""What ended tool calls left running: the jobs of ``run_job``, a cancelled session call until it has let go
of its session, and the closing of a session nobody was told of. Whoever runs the server ends them before
the engine stops (``mcp_server/app.py``)."""
PROGRESS_INTERVAL_S = 5.0  # how often a tool that waits says it is still running, to a client that asked
READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)

# Plain text in the tools' schema, so the SDK refuses none of them first: its refusal quotes the value back
# to the model (SDK 2.3). The tool checks them by the contract's rules (Arguments), naming the field only.
AppName = Annotated[
    str, Field(description="A runner app as the catalog names it, such as livepeer-example/hello")
]
SessionId = Annotated[str, Field(description="A session id from open_session or list_sessions")]
JobId = Annotated[str, Field(description="A job id from run_job or list_jobs")]
PageLimit = Annotated[int, Field(ge=1, le=500)]


def _uuid(value: object) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except ValueError:
        raise ValueError("is not an id") from None  # pydantic's own words quote a character of it


class Arguments(BaseModel):
    app: StoredText | None = None
    search: StoredText | None = None
    mode: StoredText | None = None
    job_id: Annotated[UUID, BeforeValidator(_uuid)] | None = None
    session_id: Annotated[UUID, BeforeValidator(_uuid)] | None = None
    cursor: CursorText | None = None
    limit: PageLimit = 20


def checked[T](field: str, value: object, kind: type[T]) -> T | CallToolResult:
    """``value`` as ``Arguments`` reads its ``field`` (an app, an id, a cursor or a limit), of type ``kind``,
    or the tool's answer that the argument is invalid."""
    try:
        found = getattr(Arguments.model_validate({field: value}), field)
    except ValidationError as exc:
        return invalid_arguments(exc)
    assert isinstance(found, kind)
    return found


async def as_actor(ctx: Ctx, work: Callable[[ActorContext], Awaitable[CallToolResult]]) -> CallToolResult:
    try:
        actor = actor_of(ctx.request_context.request.scope)  # type: ignore[union-attr]
        return await work(actor)
    except EngineError as exc:
        return tool_error(exc)


def detach(work: asyncio.Future[Any], detached: Detached) -> None:
    """Keep ``work`` until it ends, so the loop does not drop it and the endpoint knows of it."""
    detached.add(work)
    work.add_done_callback(detached.discard)


async def with_liveness[T](ctx: Ctx, task: "asyncio.Future[T]") -> T:
    """Wait for ``task``, sending ``running, Ns`` progress every ``PROGRESS_INTERVAL_S`` (a no-op without a
    progress token). A cancelled wait does not touch the task: its caller says what becomes of it."""
    ticks = 0
    while True:
        done, _ = await asyncio.wait({task}, timeout=PROGRESS_INTERVAL_S)
        if done:
            return task.result()
        ticks += 1
        await ctx.report_progress(ticks, None, f"running, {ticks * PROGRESS_INTERVAL_S:g}s")


def shown(kind: Any, *, optional: bool = False) -> WithJsonSchema:
    """``kind`` in a tool's schema, for an argument taken as it comes (``Annotated[Any, shown(...)]``): the
    SDK would refuse a wrong value in words that quote it, so the tool checks it. ``optional`` allows null
    for a model, whose ``| None`` pydantic would write with a reference the tool's schema cannot hold.
    An argument that is text is ``SkipValidation[...]`` instead: the SDK reads any other as JSON first, so
    the text ``null`` would arrive as no value."""
    schema = TypeAdapter(kind).json_schema()
    return WithJsonSchema({"anyOf": [schema, {"type": "null"}]} if optional else schema)


async def answered(pending: Awaitable[BaseModel]) -> CallToolResult:
    return answer(await pending)


async def answered_now(model: BaseModel) -> CallToolResult:  # NOSONAR - async: as_actor awaits it
    return answer(model)


def decoded(text: str) -> bytes:
    """Standard or URL-safe base64, as the REST body accepts."""
    try:
        normal = text.strip().replace("-", "+").replace("_", "/")
        return base64.b64decode(normal + "=" * (-len(normal) % 4), validate=True)
    except ValueError as exc:  # binascii.Error is a ValueError
        raise InvalidRequest("raw_body_base64 is not base64") from exc
