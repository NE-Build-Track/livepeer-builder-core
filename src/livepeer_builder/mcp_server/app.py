"""The MCP server and its Streamable HTTP endpoint (stateless: no ``Mcp-Session-Id``, one POST per message).

Responses are SSE, so ``run_job`` progress reaches the client while the job runs. ``GET`` on the endpoint
is 405 (no server-initiated stream). The SDK's own DNS-rebinding check is off: ``McpGate`` checks
``Origin`` against ``LPB_MCP_ALLOWED_ORIGINS`` and leaves ``Host`` alone, since the engine sits behind
proxies and container names.
"""

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, InputRequiredResult
from pydantic import ValidationError

from livepeer_builder.api import WorkApi
from livepeer_builder.config import EngineSettings
from livepeer_builder.mcp_server.auth import Accepts, ASGIApp, McpGate
from livepeer_builder.mcp_server.calls import Detached
from livepeer_builder.mcp_server.metadata import metadata_url
from livepeer_builder.mcp_server.results import invalid_arguments
from livepeer_builder.mcp_server.session_tools import register_session_tools
from livepeer_builder.mcp_server.tools import register_tools

McpTools = Callable[[MCPServer[Any]], None]
"""Adds an embedder's tools to the server after the engine's own. A tool reads the signed-in actor with
``actor_of`` on the request scope, the same actor the gate authenticated for the engine's tools."""


class _Server(MCPServer[Any]):
    """The SDK's server, but for two of its answers.

    It refuses a tool under a name the server already has. The SDK keeps the first and only logs, so a
    host tool named like an engine tool would never run, and its callers would reach the engine's.

    It answers a call whose arguments do not fit the tool's schema as the tools answer one the contracts
    refuse: by field, never by value. The SDK's words quote the value, or every argument when one is
    missing (SDK 2.3)."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self._names: set[str] = set()

    def add_tool(self, fn: Callable[..., Any], name: str | None = None, *args: Any, **options: Any) -> None:
        taken = name or fn.__name__  # the name the SDK gives the tool
        if taken in self._names:
            raise ValueError(f"the MCP server already has a tool named {taken!r}")
        super().add_tool(fn, name, *args, **options)
        self._names.add(taken)

    def remove_tool(self, name: str) -> None:
        super().remove_tool(name)
        self._names.discard(name)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError:  # the tool itself broke, whatever broke it
            raise
        except ToolError as refused:
            if isinstance(refused.__cause__, ValidationError):
                return invalid_arguments(refused.__cause__)
            raise


INSTRUCTIONS = """\
Livepeer Builder engine: run AI jobs on the Livepeer network, paid from your allocation (no wallet).

A typical journey: list_offerings to see what the network runs, get_rates for one app's prices,
get_allowance for what you can spend, run_job to run it, then get_job and get_job_cost (cost is
pending until the payment provider reports it).

An app whose modes list only persistent is used through a session: open_session reserves a runner and pays
for it, call_session sends requests to the app, close_session ends it. A session is paid for while it is
open, so close it as soon as you have what you need. Send its first request with open_session (first_call):
a session not used within 10 seconds of its open ends. The network drops one about 30 seconds after its
last request unless it has a keepalive_path. If you lose a session's id, list_sessions finds it; its cost
is get_job_cost with the same id.

Errors carry the same status and code as the REST API.
"""


@dataclass(frozen=True, slots=True)
class McpEndpoint:
    """The authenticated ASGI endpoint, and the context manager that must run inside the host app's
    lifespan (the SDK's session manager; a mounted sub-app's lifespan never runs on its own). Leaving
    ``run()`` ends the tool calls still running and what cancelled ones left (``calls.Detached``), so leave
    it before the engine stops."""

    asgi: ASGIApp
    run: Callable[[], AbstractAsyncContextManager[None]]
    server: MCPServer[Any]


def create_mcp_server(
    engine: WorkApi,
    settings: EngineSettings | None = None,
    detached: Detached | None = None,
    tools: McpTools | None = None,
) -> MCPServer[Any]:
    """The tools over ``engine``, without a transport (for an in-memory client in tests, or stdio).
    ``detached`` is where a cancelled tool call keeps what it left running (``run_job``'s job, or the close
    of a session nobody was told of); whoever runs the server ends that before the engine stops, as
    ``create_mcp_endpoint`` does. ``tools`` adds an embedder's own tools on the same server, after the
    engine's; a name already taken is refused. This server has no gate: its tools have a signed-in actor
    only behind ``create_mcp_endpoint``."""
    if inspect.iscoroutinefunction(tools):  # its coroutine would never run, and no tool would be added
        raise TypeError("tools= is called once and returns nothing: it cannot be async")
    server: MCPServer[Any] = _Server(
        name="livepeer-builder",
        title="Livepeer Builder engine",
        version=engine.health().version,
        instructions=INSTRUCTIONS,
        subscriptions=False,
    )
    settings = settings or EngineSettings()
    detached = set() if detached is None else detached
    register_tools(server, engine, settings, detached)
    register_session_tools(server, engine, settings, detached)
    if tools is not None:
        tools(server)
    return server


def create_mcp_endpoint(
    engine: WorkApi,
    settings: EngineSettings | None = None,
    *,
    accepts: Accepts | None = None,
    tools: McpTools | None = None,
) -> McpEndpoint:
    """The endpoint over ``engine``, typed against the work half of the facade: MCP is the work half's
    (D73 as amended on 18 November 2026). ``accepts`` is the rule of the listener that serves it about
    the credentials it takes (``Listener.check``); without one every credential the chain takes passes."""
    settings = settings or EngineSettings()
    detached: Detached = set()
    server = create_mcp_server(engine, settings, detached, tools)
    server.streamable_http_app(  # builds the session manager; the Starlette app it returns is not used
        streamable_http_path=settings.mcp_path,
        stateless_http=True,
        json_response=False,
        max_request_body_size=settings.http_max_request_bytes,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    manager = server.session_manager
    metadata = metadata_url(settings)
    gate = McpGate(StreamableHTTPASGIApp(manager), engine, settings.mcp_allowed_origins, accepts, metadata)
    return McpEndpoint(asgi=gate, run=lambda: _running(manager, detached), server=server)


@asynccontextmanager
async def _running(manager: StreamableHTTPSessionManager, detached: Detached) -> AsyncIterator[None]:
    """The session manager, and on the way out what its tool calls left running: jobs, and the close of a
    session nobody was told of (cut short here, the engine's own stop closes it).

    The SDK runs each tool call in the manager's own task group, not in the request's task: ending a
    request does not end its tool call, and leaving ``manager.run()`` cancels them all. A cancelled
    ``run_job`` leaves its job running (``tools._with_liveness``), so those jobs are cancelled here and
    waited for: each writes its end as a cancelled job does (``uncertain`` when it was paid), before
    the engine closes its store. A REST request still running at a forced exit ends the same way
    (``http/server.py``)."""
    try:
        async with manager.run():
            yield
    finally:
        while left := [work for work in detached if not work.done()]:  # one's end may start a close
            for work in left:
                work.cancel()
            await asyncio.wait(left)
