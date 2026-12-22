"""MCP adapter (the ``[mcp]`` extra, ISS-30): the actor journey as MCP tools over Streamable HTTP.

A second transport beside ``http/``, over the work half of the facade (``WorkApi``) and the same
authenticator chain: MCP belongs to the work half of the engine (D73 as amended on 18 November 2026).
Each tool makes one facade call with the ``ActorContext`` the chain produced (``open_session`` makes a second
when it is given the app's first request), so authorization and semantics are REST's by construction, and
errors take their status and code from ``problems.describe`` as REST's do.

``lpb serve`` mounts it at ``LPB_MCP_PATH`` when ``LPB_MCP=true``, on each listener that serves the work
routes, and never on an engine in its ``clearinghouse`` role (``livepeer_builder.http.mcp``). On FastAPI,
an embedder calls ``mount_mcp`` there, which also serves the RFC 9728 metadata a 401 names. On another ASGI
host it mounts ``create_mcp_endpoint(engine, settings)``, runs its ``run()`` inside that app's lifespan,
leaving it before the engine stops, and serves ``metadata.protected_resource(settings)``, when it is not
``None``, at ``metadata.metadata_path(settings)`` on the resource's origin: the endpoint cannot, as the
document sits at the origin's root (docs/contracts/mcp.md, "Authentication"). There is no ``lpb mcp``
command: a second process would be a second engine on the same database (engine.md, one engine process
per database).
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
