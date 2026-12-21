"""ISS-30, D73 point 2 and Q2: the MCP endpoint as an OAuth protected resource.

``LPB_JWT_AUDIENCE`` is a list: one engine takes tokens for each of its REST identifiers. With
``LPB_MCP_RESOURCE`` set, the MCP endpoint takes only tokens whose audience is that URL, and REST only the
others, so a token issued for one cannot be replayed at the other. With JWT on, the engine serves RFC 9728
metadata for the endpoint, and a 401 from it names the document (``resource_metadata``).
"""

import dataclasses
import time
from typing import Any, Literal

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount

from livepeer_builder import EngineSettings, EngineSupply
from livepeer_builder.adapters.jwt import JwksCache, JwtBearerAuthenticator, JwtSettings
from livepeer_builder.contracts import ActorContext, AuthRequest
from livepeer_builder.errors import NotAuthenticated
from livepeer_builder.http.server import _app
from livepeer_builder.mcp_server.metadata import metadata_path, metadata_url, protected_resource
from livepeer_builder.protocols import Authenticator
from livepeer_builder.runtime.assembly import EngineParts
from livepeer_builder.testing import make_engine as make_test_engine
from tests.conftest import EngineFactory
from tests.unit.test_jwt import AUDIENCE, ISSUER, TENANT, Provider
from tests.unit.test_mcp import lifespan

MCP = "https://engine.example.com/mcp"


@pytest.fixture
def idp() -> Provider:
    return Provider()


def authenticator(idp: Provider, **given: Any) -> JwtBearerAuthenticator:
    client = httpx.AsyncClient(transport=httpx.MockTransport(idp.handler))
    return JwtBearerAuthenticator(
        JwtSettings(issuer=ISSUER, tenant_id=TENANT, **given), JwksCache(client, ISSUER)
    )


def request(token: str, endpoint: Literal["rest", "mcp"] = "rest") -> AuthRequest:
    path = "/mcp" if endpoint == "mcp" else "/v1/jobs"
    return AuthRequest(
        method="POST", path=path, headers={"authorization": f"Bearer {token}"}, endpoint=endpoint
    )


def settings(**given: object) -> EngineSettings:
    base: dict[str, object] = {
        "auth": ("jwt",), "jwt_issuer": ISSUER, "jwt_audience": (AUDIENCE,), "jwt_tenant_id": TENANT,
    }  # fmt: skip
    return EngineSettings.model_validate(base | given)


async def test_each_audience_of_the_list_is_this_engines(idp: Provider) -> None:
    other = "https://api.example.com"
    engine = authenticator(idp, audience=(AUDIENCE, other))
    for audience in (AUDIENCE, other):
        assert await engine.authenticate(request(idp.token(aud=audience))) is not None
    with pytest.raises(NotAuthenticated, match="audience"):
        await engine.authenticate(request(idp.token(aud="https://elsewhere.example")))
    assert settings(jwt_audience=f"{AUDIENCE},{other}").jwt_audience == (AUDIENCE, other)  # comma-separated


async def test_the_mcp_endpoint_takes_only_its_own_audience_and_rest_the_others(idp: Provider) -> None:
    engine = authenticator(idp, audience=(AUDIENCE,), mcp_resource=MCP)
    for_mcp, for_rest = idp.token(aud=MCP), idp.token(aud=AUDIENCE)
    assert await engine.authenticate(request(for_mcp, "mcp")) is not None
    assert await engine.authenticate(request(for_rest, "rest")) is not None
    for token, endpoint in ((for_rest, "mcp"), (for_mcp, "rest")):  # neither is replayed at the other
        with pytest.raises(NotAuthenticated, match="audience"):
            await engine.authenticate(request(token, endpoint))  # type: ignore[arg-type]


async def test_the_endpoint_is_the_one_the_engine_routed_to_never_read_from_the_path(
    make_engine: EngineFactory, idp: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate says the request is the MCP endpoint's: a path that only looks like ``LPB_MCP_PATH`` cannot
    choose REST's audiences there. ``/mcp%0A`` is routed to the endpoint (a route pattern's ``$`` matches
    before a final newline), and a mount under a prefix gives the whole path (#237 review)."""
    jwt = authenticator(idp, audience=(AUDIENCE,), mcp_resource=MCP)
    seen: list[AuthRequest] = []
    chain = jwt.authenticate

    async def records(auth: AuthRequest) -> Any:
        seen.append(auth)
        return await chain(auth)

    monkeypatch.setattr(jwt, "authenticate", records)
    engine = await make_engine(supply=EngineSupply(api_keys=None, authenticators=(jwt,)))
    app = _app(engine, EngineSettings(mcp=True), None, "only", manage_lifecycle=False)
    for_rest = {"Authorization": f"Bearer {idp.token(aud=AUDIENCE)}"}
    tools = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    served = [
        (app, ("/mcp", "/mcp%0A", "/mcp%0a")),
        (Starlette(routes=[Mount("/engine", app=app)]), ("/engine/mcp",)),
    ]
    for asgi, paths in served:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi), base_url="http://engine"
        ) as client:
            for path in paths:
                refused = await client.post(path, json=tools, headers=for_rest)
                assert (refused.status_code, refused.json()["code"]) == (401, "not_authenticated"), path
    assert [auth.path for auth in seen] == ["/mcp", "/mcp\n", "/mcp\n", "/engine/mcp"]  # each given whole
    assert {auth.endpoint for auth in seen} == {"mcp"}


async def test_an_expired_token_for_the_endpoint_is_401_before_any_json_rpc(
    make_engine: EngineFactory, idp: Provider
) -> None:
    jwt = authenticator(idp, audience=(AUDIENCE,), mcp_resource=MCP)
    engine = await make_engine(supply=EngineSupply(api_keys=None, authenticators=(jwt,)))
    app = _app(engine, EngineSettings(mcp=True), None, "only", manage_lifecycle=False)
    now = int(time.time())
    live, expired = (
        idp.token(aud=MCP),
        idp.token(aud=MCP, iat=now - 600, exp=now - 60),
    )  # past the 30 s leeway
    tools = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    accept = {"Accept": "application/json, text/event-stream"}
    async with (
        lifespan(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client,
    ):
        taken = await client.post("/mcp", json=tools, headers={**accept, "Authorization": f"Bearer {live}"})
        refused = await client.post(
            "/mcp", json=tools, headers={**accept, "Authorization": f"Bearer {expired}"}
        )
    assert taken.status_code != 401
    assert (refused.status_code, refused.json()["code"]) == (401, "not_authenticated")
    assert "jsonrpc" not in refused.json()


def test_an_embedders_settings_refuse_the_resource_as_a_rest_audience_too() -> None:
    with pytest.raises(ValueError, match="mcp_resource is one of the REST audiences"):
        JwtSettings(issuer=ISSUER, tenant_id=TENANT, audience=(AUDIENCE, MCP), mcp_resource=MCP)


async def test_the_resource_is_no_rest_audience_too(idp: Provider) -> None:
    """Listed in ``LPB_JWT_AUDIENCE`` as well, the resource would let REST take a token issued for the MCP
    endpoint alone: refused at start. A token whose ``aud`` names both is the issuer's grant of both, and is
    taken on both."""
    with pytest.raises(ValueError, match="LPB_MCP_RESOURCE is in LPB_JWT_AUDIENCE"):
        settings(mcp=True, mcp_resource=MCP, jwt_audience=(AUDIENCE, MCP))
    engine = authenticator(idp, audience=(AUDIENCE,), mcp_resource=MCP)
    both = idp.token(aud=[AUDIENCE, MCP])
    for endpoint in ("mcp", "rest"):
        assert await engine.authenticate(request(both, endpoint)) is not None  # type: ignore[arg-type]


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


@pytest.mark.parametrize(
    "value",
    [
        "/mcp",  # no scheme or host: the metadata URL would be ":///.well-known/..."
        "https:///mcp",  # an empty host
        "http://engine.example.com/mcp",  # cleartext, while the issuer must be https
        "https://user:secret@engine.example.com/mcp",  # a credential in the public document and the 401
        "https://engine.example.com@evil.com/mcp",  # userinfo: the host is evil.com
        "https://engine.example.com\\@evil.com/mcp",
        "https://engine.example.com/mcp?x=1",  # an RFC 8707 client sends no query
        "https://engine.example.com/mcp#frag",
        'https://evil".example/mcp',  # ends the quoted resource_metadata parameter
        "https://exāmple.com/mcp",  # a 401 header is Latin-1: the challenge was never sent
        "https://engine.example.com:99999/mcp",
    ],
)
def test_a_resource_that_cannot_be_published_as_the_endpoints_is_refused_at_start(value: str) -> None:
    """The resource is published in the RFC 9728 document and copied into every 401's challenge, so only
    an absolute https URL of the endpoint, with no credential, query, fragment or character a header cannot
    carry, is one (Cursor, #237). The refusal names no value."""
    with pytest.raises(ValueError, match="LPB_MCP_RESOURCE") as refused:
        settings(mcp=True, mcp_resource=value)
    assert (
        value not in str(refused.value)
        and "evil" not in str(refused.value)
        and "secret" not in str(refused.value)
    )


def test_a_cleartext_resource_is_for_local_development_only() -> None:
    local = settings(mcp=True, mcp_resource="http://127.0.0.1:8080/mcp", jwt_allow_http=True,
                     jwt_issuer="http://127.0.0.1:9000")  # fmt: skip
    assert local.mcp_resource == "http://127.0.0.1:8080/mcp"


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


JWT_AND_RESOURCE: dict[str, Any] = {
    "auth": ("jwt",), "jwt_issuer": ISSUER, "jwt_audience": (AUDIENCE,), "jwt_tenant_id": TENANT,
    "mcp": True, "mcp_resource": MCP,
}  # fmt: skip


class OwnCheck:
    """An authenticator of the deployment's own: it verifies no issuer's tokens."""

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        return None

    def challenge(self) -> str | None:
        return None


class Wrapped:
    """What a deployment puts around the engine's own token check through ``decorate``."""

    def __init__(self, inner: Authenticator) -> None:
        self._inner = inner

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        return await self._inner.authenticate(request)

    def challenge(self) -> str | None:
        return self._inner.challenge()


async def test_supplied_authenticators_do_not_start_where_the_engine_would_name_an_issuer(
    make_engine: EngineFactory,
) -> None:
    """Review of #106: supplied authenticators replace the engine's own token check, and the engine went
    on telling MCP clients that ``LPB_JWT_ISSUER`` issues its tokens, in the RFC 9728 document and in
    every 401. A client signed in there and was refused. The engine cannot tell what a supplied
    authenticator verifies, so it does not start, and says the two ways out."""
    own = EngineSupply(authenticators=(OwnCheck(),))
    with pytest.raises(ValueError, match="LPB_MCP_RESOURCE") as refused:
        await make_engine(supply=own, **JWT_AND_RESOURCE)
    assert "decorate" in str(refused.value) and ISSUER not in str(refused.value)
    unnamed = {name: value for name, value in JWT_AND_RESOURCE.items() if name != "mcp_resource"}
    assert await make_engine(supply=own, **unnamed)  # no resource named: no document, and no issuer in a 401
    assert await make_engine(supply=own, mcp=True)  # API keys alone: nothing names an issuer


async def test_the_engine_s_own_token_check_wrapped_by_a_decorator_still_serves_the_document() -> None:
    """A wrapper has the engine's check inside it, verifying ``LPB_JWT_ISSUER``'s tokens: the document is
    true. It is how a deployment adds to the check where the engine names the issuer."""

    def wrap(parts: EngineParts) -> EngineParts:
        return dataclasses.replace(parts, authenticators=tuple(Wrapped(own) for own in parts.authenticators))

    async with make_test_engine(decorate=wrap, **JWT_AND_RESOURCE) as engine:
        app = _app(
            engine, EngineSettings.model_validate(JWT_AND_RESOURCE), None, "only", manage_lifecycle=False
        )
        served = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")
        async with served as client:
            document = await client.get("/.well-known/oauth-protected-resource/mcp")
            refused = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert (document.status_code, document.json()["authorization_servers"]) == (200, [ISSUER])
    assert refused.status_code == 401 and "resource_metadata=" in refused.headers["www-authenticate"]
