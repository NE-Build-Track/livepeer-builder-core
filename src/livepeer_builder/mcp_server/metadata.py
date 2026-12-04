"""RFC 9728 protected-resource metadata for the MCP endpoint (ISS-30, D73; access.md phase 2).

Served when the engine verifies JWTs (``LPB_AUTH`` includes ``jwt``) and names its MCP endpoint's URL
(``LPB_MCP_RESOURCE``): an MCP client that only speaks OAuth learns from it which identity provider issues
tokens for the endpoint, and asks it for one whose audience is that URL (RFC 8707). The engine is no
authorization server (D13): the issuer publishes its own metadata. A 401 from the endpoint names the
document in its challenge (``resource_metadata``).
"""

from typing import Any
from urllib.parse import urlsplit

from livepeer_builder.config import EngineSettings

WELL_KNOWN = "/.well-known/oauth-protected-resource"
SCOPES = ("discover", "jobs.run", "jobs.read", "costs.read")  # what the tools need (the actor journey)


def protected_resource(settings: EngineSettings) -> dict[str, Any] | None:
    """The metadata document, or ``None`` when the engine serves none."""
    if settings.mcp_resource is None or "jwt" not in settings.auth or settings.jwt_issuer is None:
        return None
    return {
        "resource": settings.mcp_resource,
        "authorization_servers": [settings.jwt_issuer],
        "scopes_supported": [settings.jwt_scope_prefix + scope for scope in SCOPES],
        "bearer_methods_supported": ["header"],
    }


def metadata_path(settings: EngineSettings) -> str:
    """Where the engine serves the document: the well-known prefix, then the endpoint's path (RFC 9728 3)."""
    return WELL_KNOWN + settings.mcp_path


def metadata_url(settings: EngineSettings) -> str | None:
    """The document's URL, as a 401 names it: on the resource's own origin."""
    if protected_resource(settings) is None or settings.mcp_resource is None:
        return None
    resource = urlsplit(settings.mcp_resource)
    return f"{resource.scheme}://{resource.netloc}{metadata_path(settings)}"
