"""JWT bearer chosen by configuration (#49, D45): LPB_AUTH and LPB_JWT_* build the authenticator, and the
REST service accepts the provider's tokens. The identity provider is a local aiohttp server publishing a
discovery document and a JWKS, so the real wiring (settings, default_parts, an httpx client) runs."""

import base64
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import jwt
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from livepeer_builder import EngineSettings, EngineSupply
from livepeer_builder.adapters.jwt import JwtSettings
from livepeer_builder.contracts import ActorContext, AuthRequest
from livepeer_builder.http import create_app
from livepeer_builder.testing import make_engine

AUDIENCE = "https://engine.example.com"


class IdentityProvider:
    def __init__(self, server: TestServer, key: rsa.RSAPrivateKey) -> None:
        self.issuer = str(server.make_url("/"))
        self._key = key

    def token(self, **claims: Any) -> str:
        now = int(time.time())
        body = {
            "iss": self.issuer,
            "aud": AUDIENCE,
            "sub": "alice",
            "iat": now,
            "exp": now + 300,
            "jti": "t-1",
            "client_id": "console",
            "scope": "discover jobs.read",
        }
        return jwt.encode(body | claims, self._key, algorithm="RS256", headers={"kid": "k1", "typ": "at+jwt"})


@pytest.fixture
async def idp() -> AsyncIterator[IdentityProvider]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    holder: dict[str, str] = {}

    async def discovery(_: web.Request) -> web.Response:
        return web.json_response({"issuer": holder["issuer"], "jwks_uri": holder["issuer"] + "keys"})

    async def keys(_: web.Request) -> web.Response:
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        return web.json_response({"keys": [public | {"kid": "k1", "use": "sig"}]})

    app = web.Application()
    app.router.add_get("/.well-known/openid-configuration", discovery)
    app.router.add_get("/keys", keys)
    async with TestServer(app) as server:
        provider = IdentityProvider(server, key)
        holder["issuer"] = provider.issuer
        yield provider


def jwt_settings(idp: IdentityProvider, auth: str = "jwt", **extra: str) -> dict[str, Any]:
    # the local identity provider is plain http, which needs the dev override (D47); and every token is in
    # one tenant unless a claim names it (exactly one, #163 review)
    tenant = {} if "jwt_tenant_claim" in extra else {"jwt_tenant_id": "default"}
    return {
        "auth": auth,
        "jwt_issuer": idp.issuer,
        "jwt_audience": AUDIENCE,
        "jwt_allow_http": True,
        **tenant,
        **extra,
    }


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# -- settings ----------------------------------------------------------------------------------------


def test_api_keys_stay_the_default() -> None:
    assert EngineSettings().auth == ("api_keys",)


def test_jwt_settings_come_from_the_environment() -> None:
    settings = EngineSettings.from_env(
        {
            "LPB_AUTH": "jwt, api_keys",
            "LPB_JWT_ISSUER": "https://idp.example.com/",
            "LPB_JWT_AUDIENCE": AUDIENCE,
            "LPB_JWT_TENANT_CLAIM": "org",
            "LPB_JWT_ALGORITHMS": "RS256,PS256",
            "LPB_JWT_ROLE_CLAIM": "lpb_role",
        }
    )
    assert settings.jwt_role_claim == "lpb_role"
    assert settings.auth == ("jwt", "api_keys")
    assert settings.jwt_algorithms == ("RS256", "PS256")
    assert (settings.jwt_actor_claim, settings.jwt_scope_claim, settings.jwt_leeway_s) == (
        "sub",
        "scope",
        30.0,
    )


@pytest.mark.parametrize(
    ("values", "complaint"),
    [
        ({"auth": "jwt"}, "LPB_JWT_ISSUER"),
        ({"auth": "jwt", "jwt_issuer": "https://idp/"}, "LPB_JWT_AUDIENCE"),
        ({"auth": "passwords"}, "auth"),
        ({"auth": "jwt,jwt", "jwt_issuer": "https://idp/", "jwt_audience": "a"}, "twice"),
        ({"auth": ""}, "auth"),
        (
            {"auth": "jwt", "jwt_issuer": "https://idp/", "jwt_audience": "a", "jwt_algorithms": "HS256"},
            "asymmetric",
        ),
        (
            {"auth": "jwt", "jwt_issuer": "https://idp/", "jwt_audience": "a", "jwt_algorithms": "none"},
            "asymmetric",
        ),
        (
            {
                "auth": "jwt",
                "jwt_issuer": "https://idp/",
                "jwt_audience": "a",
                "jwt_tenant_id": "a" * 201,
            },
            "jwt_tenant_id",
        ),
    ],
    ids=["no issuer", "no audience", "unknown mode", "repeated mode", "empty", "hmac", "none", "long app id"],
)
def test_bad_auth_settings_fail_at_startup(values: dict[str, Any], complaint: str) -> None:
    with pytest.raises(ValidationError, match=complaint):
        EngineSettings.model_validate(values)


JWT = {
    "auth": "jwt",
    "jwt_issuer": "https://idp.example/",
    "jwt_audience": AUDIENCE,
}
ONE_TENANT_SOURCE = "exactly one of LPB_JWT_TENANT_CLAIM"


@pytest.mark.parametrize(
    ("tenant", "said"),
    [({}, "neither is set"), ({"jwt_tenant_claim": "org", "jwt_tenant_id": "acme"}, "both are set")],
    ids=["neither", "both"],
)
def test_jwt_needs_exactly_one_source_of_a_tokens_tenant(tenant: dict[str, str], said: str) -> None:
    """#163 review: neither setting has a default, so an engine that names no tenant source refuses to
    start rather than put every token in one tenant; and one that names both is ambiguous."""
    with pytest.raises(ValidationError) as refused:
        EngineSettings.model_validate(JWT | tenant)
    message = str(refused.value)
    assert ONE_TENANT_SOURCE in message and "LPB_JWT_TENANT_ID" in message and said in message


@pytest.mark.parametrize(
    "tenant", [{"jwt_tenant_claim": "org"}, {"jwt_tenant_id": "acme"}], ids=["claim", "id"]
)
def test_either_source_alone_starts(tenant: dict[str, str]) -> None:
    settings = EngineSettings.model_validate(JWT | tenant)
    assert (settings.jwt_tenant_claim, settings.jwt_tenant_id) == (
        tenant.get("jwt_tenant_claim"),
        tenant.get("jwt_tenant_id"),
    )


def test_without_jwt_neither_tenant_source_is_needed_and_neither_has_a_default() -> None:
    settings = EngineSettings()
    assert (settings.jwt_tenant_claim, settings.jwt_tenant_id) == (None, None)


@pytest.mark.parametrize(
    "tenant", [{}, {"tenant_claim": "org", "tenant_id": "acme"}], ids=["neither", "both"]
)
def test_the_authenticator_needs_exactly_one_source_of_a_tokens_tenant(tenant: dict[str, str]) -> None:
    """An embedder that builds the authenticator itself gets no implicit tenant either."""
    with pytest.raises(ValueError, match="exactly one of tenant_claim and tenant_id"):
        JwtSettings(issuer="https://idp/", audience="a", **tenant)


def test_an_embedder_s_tenant_id_longer_than_the_store_keeps_is_refused() -> None:
    """Every token takes this id when no claim names one, and every record stores it in 200 characters."""
    assert JwtSettings(issuer="https://idp/", audience="a", tenant_id="a" * 200)
    with pytest.raises(ValueError, match="200 characters"):
        JwtSettings(issuer="https://idp/", audience="a", tenant_id="a" * 201)


# -- admin by token: a role claim, and the scope settings it replaced (ISS-33, D77 point 4) ------------------

JWT_ENVIRONMENT = {
    "LPB_AUTH": "jwt",
    "LPB_JWT_ISSUER": "https://idp.example/",
    "LPB_JWT_AUDIENCE": AUDIENCE,
    "LPB_JWT_TENANT_CLAIM": "org",
}
REMOVED = ["LPB_JWT_ADMIN_SCOPE", "LPB_JWT_ADMIN_READ_SCOPE"]


@pytest.mark.parametrize("given", [{}, {"LPB_JWT_ROLE_CLAIM": ""}], ids=["unset", "empty"])
def test_the_role_claim_has_no_default(given: dict[str, str]) -> None:
    assert EngineSettings.from_env(JWT_ENVIRONMENT | given).jwt_role_claim is None


@pytest.mark.parametrize(
    "given",
    [
        {"role_claim": "scope"},
        {"role_claim": "scp"},
        {"role_claim": "permissions", "scope_claim": "permissions"},
        {"role_claim": "scope", "scope_claim": "scp"},  # still the provider's scopes, whichever is read
        {"role_claim": "sub"},
        {"role_claim": "email", "actor_claim": "email"},
        {"role_claim": "org"},
        {"role_claim": "preferred_username"},  # a person can often choose it
        {"role_claim": "nickname", "name_claim": "nickname"},
    ],
    ids=lambda given: ",".join(f"{name}={value}" for name, value in given.items()),
)
def test_the_role_claim_is_a_claim_of_its_own(given: dict[str, str]) -> None:
    """Read from the scopes, a token with the one scope clearinghouse_admin would be an admin's (#296 review)."""
    environment = {f"LPB_JWT_{name.upper()}": value for name, value in given.items()}
    with pytest.raises(ValidationError, match="LPB_JWT_ROLE_CLAIM must name a claim of its own"):
        EngineSettings.from_env(JWT_ENVIRONMENT | environment)
    with pytest.raises(ValueError, match="LPB_JWT_ROLE_CLAIM must name a claim of its own"):  # an embedder's
        JwtSettings(issuer="https://idp/", audience=("a",), tenant_claim="org", **given)


def test_settings_given_by_position_stop_before_the_role_claim() -> None:
    """The role claim stands where the admin scope stood. Taken by position, an embedder's old call would name
    a claim no token has, and every operator would be an ordinary actor without a word (#296 review)."""
    through_scope_prefix = ("https://idp/", ("a",), None, ("RS256",), "sub", None, "acme", "scope", "")
    assert JwtSettings(*through_scope_prefix).role_claim is None
    with pytest.raises(TypeError, match="positional"):
        JwtSettings(*through_scope_prefix, "livepeer:admin")  # type: ignore[misc]


@pytest.mark.parametrize("scope_claim", ["scope", "scp", "permissions"])
def test_a_role_claim_of_its_own_is_taken_beside_any_scope_claim(scope_claim: str) -> None:
    given = {"LPB_JWT_ROLE_CLAIM": "lpb_role", "LPB_JWT_SCOPE_CLAIM": scope_claim}
    assert EngineSettings.from_env(JWT_ENVIRONMENT | given).jwt_role_claim == "lpb_role"
    named = JwtSettings(
        issuer="https://idp/",
        audience=("a",),
        tenant_claim="org",
        role_claim="lpb_role",
        scope_claim=scope_claim,
    )
    assert named.role_claim == "lpb_role"


def test_an_empty_role_claim_given_in_code_is_refused() -> None:
    with pytest.raises(ValidationError, match="jwt_role_claim"):
        EngineSettings.model_validate(JWT | {"jwt_tenant_id": "acme", "jwt_role_claim": ""})


@pytest.mark.parametrize("auth", ["jwt", "jwt,api_keys"])
@pytest.mark.parametrize(
    "role", [{}, {"LPB_JWT_ROLE_CLAIM": "lpb_role"}], ids=["no role claim", "role claim"]
)
@pytest.mark.parametrize("removed", [REMOVED[:1], REMOVED[1:], REMOVED], ids=["admin", "read", "both"])
def test_an_engine_with_jwt_still_set_with_a_removed_admin_scope_refuses_to_start(
    removed: list[str], role: dict[str, str], auth: str
) -> None:
    """Ignored, the variable would turn every operator the deployment has into an ordinary actor, and
    nothing would say so. The refusal names what is set and what replaced it, and repeats no value."""
    old = dict.fromkeys(removed, "scope-of-this-deployment")
    with pytest.raises(ValueError, match="LPB_JWT_ROLE_CLAIM") as refused:
        EngineSettings.from_env(JWT_ENVIRONMENT | {"LPB_AUTH": auth} | role | old)
    said = str(refused.value)
    assert [name for name in REMOVED if name in said.replace(",", " ").split()] == removed
    assert "scope-of-this-deployment" not in said
    assert refused.value.__cause__ is None and refused.value.__context__ is None


def test_a_removed_admin_scope_is_ignored_where_it_never_had_a_meaning() -> None:
    """Without ``jwt`` no token was read, so nothing is lost; and an empty variable is unset."""
    old = dict.fromkeys(REMOVED, "livepeer:admin")
    assert EngineSettings.from_env(old) == EngineSettings.from_env({})
    empty = EngineSettings.from_env(JWT_ENVIRONMENT | dict.fromkeys(REMOVED, ""))
    assert empty == EngineSettings.from_env(JWT_ENVIRONMENT)


@pytest.mark.parametrize("name", ["jwt_admin_scope", "jwt_admin_read_scope"])
def test_a_removed_admin_scope_given_in_code_is_refused(name: str) -> None:
    with pytest.raises(ValidationError) as refused:
        EngineSettings.model_validate(JWT | {"jwt_tenant_id": "acme", name: "livepeer:admin"})
    assert [(error["type"], error["loc"]) for error in refused.value.errors()] == [
        ("extra_forbidden", (name,))
    ]


# -- the engine -------------------------------------------------------------------------------------


async def test_jwt_alone_replaces_engine_keys(idp: IdentityProvider) -> None:
    async with make_engine(**jwt_settings(idp)) as engine:
        assert engine.keys is None  # no key routes, no bootstrap
        request = AuthRequest(
            method="GET", path="/v1/jobs", headers={"authorization": f"Bearer {idp.token()}"}
        )
        actor = await engine.authenticator.authenticate(request)
        assert actor is not None and actor.actor_id == "alice"
        assert actor.permissions == frozenset({"discover", "jobs.read"})


async def test_both_modes_accept_tokens_and_keys(idp: IdentityProvider) -> None:
    async with make_engine(**jwt_settings(idp, auth="jwt,api_keys")) as engine:
        assert engine.keys is not None
        issued = await engine.keys.issue(
            ActorContext(actor_id="op", credential_kind="clearinghouse_admin"),
            kind="actor",
            actor_id="bob",
            operation_ref="issue-jwt_service-145",
        )
        for token, who in ((idp.token(), "alice"), (issued.token, "bob")):
            request = AuthRequest(method="GET", path="/", headers={"authorization": f"Bearer {token}"})
            actor = await engine.authenticator.authenticate(request)
            assert actor is not None and actor.actor_id == who
        assert engine.authenticator.challenge() == 'Bearer realm="livepeer-builder"'  # announced once


async def test_supplied_authenticators_still_win(idp: IdentityProvider) -> None:
    class Nobody:
        async def authenticate(self, request: AuthRequest) -> ActorContext | None:
            return None

        def challenge(self) -> str | None:
            return None

    async with make_engine(supply=EngineSupply(authenticators=(Nobody(),)), **jwt_settings(idp)) as engine:
        request = AuthRequest(method="GET", path="/", headers={"authorization": f"Bearer {idp.token()}"})
        assert await engine.authenticator.authenticate(request) is None  # no JWT authenticator was built


# -- the REST service ----------------------------------------------------------------------------------


async def test_the_rest_service_accepts_the_providers_tokens(idp: IdentityProvider) -> None:
    async with make_engine(**jwt_settings(idp, jwt_role_claim="lpb_role")) as engine:
        app = create_app(engine, manage_lifecycle=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://engine"
        ) as client:
            # offerings is public (#5); runners still requires a token
            runners = "/v1/runners"
            params = {"app": "example/echo"}
            assert (await client.get(runners, params=params, headers=bearer(idp.token()))).status_code == 200
            missing = await client.get(runners, params=params)
            assert (
                missing.status_code == 401
                and missing.headers["www-authenticate"] == 'Bearer realm="livepeer-builder"'
            )
            expired = await client.get(
                runners, params=params, headers=bearer(idp.token(exp=int(time.time()) - 3600))
            )
            assert expired.status_code == 401 and "expired" in expired.json()["detail"]
            assert (
                await client.get("/v1/jobs", headers=bearer(idp.token(scope="discover")))
            ).status_code == 403
            unknown = await client.get("/v1/me", headers=bearer(idp.token(lpb_role="operator")))
            assert (unknown.status_code, unknown.json()["code"]) == (401, "not_authenticated")
            admin = bearer(idp.token(lpb_role="clearinghouse_admin"))
            assert (await client.get("/v1/me", headers=admin)).json()["kind"] == "clearinghouse_admin"
            assert (
                await client.get("/v1/costs/reconciliation?tenant_id=default&actor_id=alice", headers=admin)
            ).status_code in (200, 404)
            assert (
                await client.get("/v1/costs/reconciliation?tenant_id=default", headers=bearer(idp.token()))
            ).status_code == 403
            assert (await client.post("/v1/keys", json={}, headers=admin)).status_code in (
                404,
                405,
            )
            schemes = app.openapi()["components"]["securitySchemes"]
            assert [(s["scheme"], s.get("bearerFormat")) for s in schemes.values()] == [("bearer", "JWT")]


async def test_without_a_bearer_challenge_no_scheme_is_declared(idp: IdentityProvider) -> None:
    class Header:
        async def authenticate(self, request: AuthRequest) -> ActorContext | None:
            return None

        def challenge(self) -> str | None:
            return None

    async with make_engine(supply=EngineSupply(authenticators=(Header(),), api_keys=None)) as engine:
        assert "securitySchemes" not in create_app(engine, manage_lifecycle=False).openapi().get(
            "components", {}
        )


def test_review_defaults_are_strict() -> None:
    settings = EngineSettings(
        auth=("jwt",),
        jwt_issuer="https://idp/",
        jwt_audience="a",
        jwt_tenant_id="default",
    )
    assert settings.jwt_token_types == ("at+jwt", "application/at+jwt")
    assert (settings.jwt_max_lifetime_s, settings.jwt_allow_http) == (3600, False)


@pytest.mark.parametrize(
    ("values", "complaint"),
    [
        ({"jwt_issuer": "http://idp/"}, "https"),
        ({"jwt_jwks_url": "http://idp/keys"}, "https"),
        ({"jwt_token_types": ""}, "token_types"),
    ],
    ids=["http issuer", "http key URL", "no token type"],
)
def test_risky_jwt_settings_fail_at_startup(values: dict[str, Any], complaint: str) -> None:
    base = {
        "auth": "jwt",
        "jwt_issuer": "https://idp/",
        "jwt_audience": "a",
        "jwt_tenant_id": "default",
    }
    with pytest.raises(ValidationError, match=complaint):
        EngineSettings.model_validate(base | values)


def test_token_types_are_read_as_a_lower_case_list() -> None:
    base = {
        "auth": "jwt",
        "jwt_issuer": "https://idp/",
        "jwt_audience": "a",
        "jwt_tenant_id": "default",
    }
    settings = EngineSettings.model_validate(base | {"jwt_token_types": "AT+JWT, jwt"})
    assert settings.jwt_token_types == ("at+jwt", "jwt")


def test_the_dev_override_allows_an_http_issuer() -> None:
    settings = EngineSettings(
        auth=("jwt",),
        jwt_issuer="http://keycloak:8080/",
        jwt_audience="a",
        jwt_tenant_id="default",
        jwt_allow_http=True,
    )
    assert settings.jwt_issuer == "http://keycloak:8080/"


async def test_a_builders_first_sign_in_puts_them_on_the_operators_list(idp: IdentityProvider) -> None:
    """Registration on first sign-in (#52, D48): the operator sees alice by name before allotment her."""
    async with make_engine(**jwt_settings(idp, jwt_role_claim="lpb_role")) as engine:
        app = create_app(engine, manage_lifecycle=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://engine"
        ) as client:
            alice = bearer(idp.token(sub="3c446b40-7123", preferred_username="alice"))
            assert (await client.get("/v1/jobs", headers=alice)).status_code == 200
            operator = bearer(
                idp.token(sub="b715dc36", lpb_role="clearinghouse_admin", preferred_username="operator")
            )
            for role in ("tenant_admin", "auditor"):  # signing in with a role registers no actor either
                reader = bearer(idp.token(sub=f"a-{role}", lpb_role=role))
                assert (await client.get("/v1/jobs", headers=reader)).status_code == 200
            listed = (await client.get("/v1/clearinghouse/tenants/default/actors", headers=operator)).json()
            assert [(a["actor_id"], a["label"], a["allotted"]) for a in listed] == [
                ("3c446b40-7123", "alice", False)
            ]  # nobody who signed in with a role is an actor, so none of them is listed


async def test_an_oversized_or_nested_bearer_is_a_401_not_a_500(idp: IdentityProvider) -> None:
    """#113 C22: json.loads raised RecursionError on a deeply nested segment, and no handler caught it."""

    def segment(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    nested, ours = segment(b"[" * 12000), segment(json.dumps({"iss": idp.issuer}).encode())
    tokens = {
        "40 kB, a nested payload": f"e30.{segment(b'[' * 30000)}.sig",
        "a nested payload": f"e30.{nested}.sig",
        "a nested header on our token": f"{nested}.{ours}.sig",
    }
    async with make_engine(**jwt_settings(idp)) as engine:
        app = create_app(engine, manage_lifecycle=False)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
            for name, token in tokens.items():
                answer = await client.get("/v1/jobs", headers=bearer(token))
                assert answer.status_code == 401, (name, answer.status_code, answer.text)
