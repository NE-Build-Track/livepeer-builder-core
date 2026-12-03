"""ISS-30, D73 point 2 and Q2: the MCP endpoint as an OAuth protected resource.

``LPB_JWT_AUDIENCE`` is a list: one engine takes tokens for each of its REST identifiers. With
``LPB_MCP_RESOURCE`` set, the MCP endpoint takes only tokens whose audience is that URL, and REST only the
others, so a token issued for one cannot be replayed at the other. With JWT on, the engine serves RFC 9728
metadata for the endpoint, and a 401 from it names the document (``resource_metadata``).
"""

from typing import Any

import httpx
import pytest

from livepeer_builder import EngineSettings
from livepeer_builder.adapters.jwt import JwksCache, JwtBearerAuthenticator, JwtSettings
from livepeer_builder.contracts import AuthRequest
from livepeer_builder.errors import NotAuthenticated
from livepeer_builder.http.server import _app
from livepeer_builder.mcp_server.metadata import metadata_path, metadata_url, protected_resource
from tests.conftest import EngineFactory
from tests.unit.test_jwt import AUDIENCE, ISSUER, TENANT, Provider

MCP = "https://engine.example.com/mcp"


@pytest.fixture
def idp() -> Provider:
    return Provider()


def authenticator(idp: Provider, **given: Any) -> JwtBearerAuthenticator:
    client = httpx.AsyncClient(transport=httpx.MockTransport(idp.handler))
    return JwtBearerAuthenticator(
        JwtSettings(issuer=ISSUER, tenant_id=TENANT, **given), JwksCache(client, ISSUER)
    )


def request(token: str, path: str) -> AuthRequest:
    return AuthRequest(method="POST", path=path, headers={"authorization": f"Bearer {token}"})


def settings(**given: object) -> EngineSettings:
    base: dict[str, object] = {
        "auth": ("jwt",), "jwt_issuer": ISSUER, "jwt_audience": (AUDIENCE,), "jwt_tenant_id": TENANT,
    }  # fmt: skip
    return EngineSettings.model_validate(base | given)


async def test_each_audience_of_the_list_is_this_engines(idp: Provider) -> None:
    other = "https://api.example.com"
    engine = authenticator(idp, audience=(AUDIENCE, other))
    for audience in (AUDIENCE, other):
        assert await engine.authenticate(request(idp.token(aud=audience), "/v1/jobs")) is not None
    with pytest.raises(NotAuthenticated, match="audience"):
        await engine.authenticate(request(idp.token(aud="https://elsewhere.example"), "/v1/jobs"))
    assert settings(jwt_audience=f"{AUDIENCE},{other}").jwt_audience == (AUDIENCE, other)  # comma-separated


async def test_the_mcp_endpoint_takes_only_its_own_audience_and_rest_the_others(idp: Provider) -> None:
    engine = authenticator(idp, audience=(AUDIENCE,), mcp=("/mcp", MCP))
    for_mcp, for_rest = idp.token(aud=MCP), idp.token(aud=AUDIENCE)
    assert await engine.authenticate(request(for_mcp, "/mcp")) is not None
    assert await engine.authenticate(request(for_rest, "/v1/jobs")) is not None
    for token, path in ((for_rest, "/mcp"), (for_mcp, "/v1/jobs")):  # neither is replayed at the other
        with pytest.raises(NotAuthenticated, match="audience"):
            await engine.authenticate(request(token, path))


async def test_the_resource_is_no_rest_audience_too(idp: Provider) -> None:
    """Listed in ``LPB_JWT_AUDIENCE`` as well, the resource would let REST take a token issued for the MCP
    endpoint alone: refused at start. A token whose ``aud`` names both is the issuer's grant of both, and is
    taken on both."""
    with pytest.raises(ValueError, match="LPB_MCP_RESOURCE is in LPB_JWT_AUDIENCE"):
        settings(mcp=True, mcp_resource=MCP, jwt_audience=(AUDIENCE, MCP))
    engine = authenticator(idp, audience=(AUDIENCE,), mcp=("/mcp", MCP))
    both = idp.token(aud=[AUDIENCE, MCP])
    for path in ("/mcp", "/v1/jobs"):
        assert await engine.authenticate(request(both, path)) is not None


def test_the_metadata_document_is_served_with_jwt_and_the_resource_alone() -> None:
    served = settings(mcp=True, mcp_resource=MCP, jwt_scope_prefix="lpb:")
    assert protected_resource(served) == {
        "resource": MCP,
        "authorization_servers": [ISSUER],
        "scopes_supported": ["lpb:discover", "lpb:jobs.run", "lpb:jobs.read", "lpb:costs.read"],
        "bearer_methods_supported": ["header"],
    }
    assert metadata_path(served) == "/.well-known/oauth-protected-resource/mcp"
    assert metadata_url(served) == "https://engine.example.com/.well-known/oauth-protected-resource/mcp"
    assert protected_resource(settings(mcp=True)) is None  # no resource named
    assert protected_resource(EngineSettings(mcp=True, mcp_resource=MCP)) is None  # no JWT: no issuer to name
    assert metadata_url(EngineSettings(mcp=True, mcp_resource=MCP)) is None


def test_the_resource_must_be_the_endpoints_own_address() -> None:
    with pytest.raises(ValueError, match="LPB_MCP_RESOURCE"):
        settings(mcp=True, mcp_resource="https://engine.example.com/elsewhere")


async def test_the_engine_serves_the_document_and_a_401_from_the_endpoint_names_it(
    make_engine: EngineFactory,
) -> None:
    given: dict[str, Any] = {
        "auth": ("jwt",), "jwt_issuer": ISSUER, "jwt_audience": (AUDIENCE,), "jwt_tenant_id": TENANT,
        "mcp": True, "mcp_resource": MCP,
    }  # fmt: skip
    engine = await make_engine(**given)
    app = _app(engine, EngineSettings.model_validate(given), None, "only", manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        document = await client.get("/.well-known/oauth-protected-resource/mcp")  # no credential asked
        assert (document.status_code, document.json()["resource"]) == (200, MCP)
        refused = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert refused.status_code == 401
    challenge = refused.headers["www-authenticate"]
    assert (
        challenge.startswith("Bearer realm=")
        and 'resource_metadata="https://engine.example.com/.well-known/oauth-protected-resource/mcp"'
        in challenge
    )
