"""The issuer an engine names to MCP clients is one it verifies (review of #106).

With ``LPB_AUTH=jwt`` and ``LPB_MCP_RESOURCE`` the engine names ``LPB_JWT_ISSUER`` as the issuer of its
tokens, in the RFC 9728 document and in every 401 of the MCP endpoint (``mcp_server/metadata.py``). Its own
token check verifies that issuer. Supplied authenticators replace that check (``assembly`` builds none of
its own then), and the engine cannot tell what a supplied one verifies: a client would sign in at the issuer
and be refused. So such an engine does not start. A wrapper added through ``decorate`` has the engine's
check inside it and is not refused.
"""

from livepeer_builder.config import EngineSettings


def refuse_an_unverified_issuer(settings: EngineSettings, *, supplied: bool) -> None:
    """``ValueError`` when authenticators are ``supplied`` where the engine names an issuer. Asked before
    anything is opened, so a refused engine leaves nothing half-open."""
    if not supplied or "jwt" not in settings.auth or settings.mcp_resource is None:
        return
    raise ValueError(
        "LPB_MCP_RESOURCE is set with LPB_AUTH=jwt, so the engine names LPB_JWT_ISSUER to MCP clients as the "
        "issuer of its tokens, and supplied authenticators replace the engine's own check of those tokens. "
        "Wrap the engine's check through decorate instead of supplying authenticators, or unset "
        "LPB_MCP_RESOURCE"
    )
