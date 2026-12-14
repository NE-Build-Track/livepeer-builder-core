"""MCP adapter (the ``[mcp]`` extra, ISS-30): the actor journey as MCP tools over Streamable HTTP.

A second transport beside ``http/``, over the work half of the facade (``WorkApi``) and the same
authenticator chain: MCP belongs to the work half of the engine (D73 as amended on 18 November 2026).
Each tool makes one facade call with the ``ActorContext`` the chain produced, so authorization and
semantics are REST's by construction, and errors take their status and code from ``problems.describe`` as
REST's do.

``lpb serve`` mounts it at ``LPB_MCP_PATH`` when ``LPB_MCP=true``, on each listener that serves the work
routes, and never on an engine in its ``clearinghouse`` role (``livepeer_builder.http.mcp``). An embedder
mounts ``create_mcp_endpoint(engine, settings)`` in its own ASGI app and runs its ``run()`` inside that
app's lifespan, leaving it before the engine stops. There is no ``lpb mcp`` command: a second process
would be a second engine on the same database (engine.md, one engine process per database).
"""

from livepeer_builder.mcp_server.app import McpEndpoint, McpTools, create_mcp_endpoint, create_mcp_server
from livepeer_builder.mcp_server.auth import ACTOR_SCOPE_KEY, McpGate, actor_of

__all__ = [
    "ACTOR_SCOPE_KEY",
    "McpEndpoint",
    "McpGate",
    "McpTools",
    "actor_of",
    "create_mcp_endpoint",
    "create_mcp_server",
]
