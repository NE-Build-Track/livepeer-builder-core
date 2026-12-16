"""JWT bearer (#49, D45): OAuth access tokens from an enterprise identity provider become an ActorContext.

Tokens are signed here with locally generated keys; the provider's discovery document and JWKS are served
by an httpx mock transport, so nothing touches the network.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from livepeer_builder.adapters.jwt import JwksCache, JwtBearerAuthenticator, JwtSettings
from livepeer_builder.contracts import AuthProvenance, AuthRequest
from livepeer_builder.errors import NotAuthenticated, ProviderUnavailable

ISSUER = "https://idp.example.com/"
AUDIENCE = "https://engine.example.com"
TENANT = "default"  # every token's tenant when no claim names one
DISCOVERY = "https://idp.example.com/.well-known/openid-configuration"
JWKS_URL = "https://idp.example.com/keys"
JWKS_URL_2 = "https://idp.example.com/keys-v2"


class Provider:
    """A stand-in identity provider: signing keys, its discovery document and JWKS, and a request count."""

    def __init__(self) -> None:
        self.keys: dict[str, rsa.RSAPrivateKey] = {
            "k1": rsa.generate_private_key(public_exponent=65537, key_size=2048)
        }
        self.published = ["k1"]
        self.issuer = ISSUER
        self.requests: list[str] = []
        self.down = False
        self.jwks_down = False  # only the key set fails, not discovery
        self.jwks_uri = JWKS_URL
        self.extra: dict[str, dict[str, Any]] = {}  # per-kid JWK fields: use, key_ops, alg
        self.raw_keys: list[dict[str, Any]] = []  # published as they are, beside the RSA keys
        self.padding = 0  # bytes of filler in the key set, to test the size cap

    def add_key(self, kid: str, *, publish: bool = True) -> None:
        self.keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        if publish:
            self.published.append(kid)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if self.down:
            return httpx.Response(503)
        if str(request.url) == DISCOVERY:
            return httpx.Response(200, json={"issuer": self.issuer, "jwks_uri": self.jwks_uri})
        if str(request.url) in (JWKS_URL, JWKS_URL_2, self.jwks_uri):
            if self.jwks_down or str(request.url) != self.jwks_uri:  # keys only where discovery says
                return httpx.Response(500)
            keys = []
            for kid in self.published:
                public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.keys[kid].public_key()))
                keys.append(public | {"kid": kid, "use": "sig", "alg": "RS256"} | self.extra.get(kid, {}))
            published = [{k: v for k, v in key.items() if v is not None} for key in keys] + self.raw_keys
            body: dict[str, Any] = {"keys": published} | (
                {"filler": "x" * self.padding} if self.padding else {}
            )
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    def token(
        self,
        kid: str | None = "k1",
        *,
        alg: str = "RS256",
        typ: str = "at+jwt",
        drop: tuple[str, ...] = (),
        **claims: Any,
    ) -> str:
        now = int(time.time())
        body: dict[str, Any] = {
            "iss": ISSUER, "aud": AUDIENCE, "sub": "alice", "iat": now, "exp": now + 300, "jti": "t-1",
            "client_id": "console", "scope": "jobs.run jobs.read",
        } | claims  # fmt: skip
        for name in drop:
            body.pop(name, None)
        headers = {"typ": typ} | ({} if kid is None else {"kid": kid})  # an RFC 9068 access token by default
        return jwt.encode(body, self.keys[kid or "k1"], algorithm=alg, headers=headers)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def provider() -> Provider:
    return Provider()


@pytest.fixture
def clock() -> Clock:
    return Clock()


Make = Callable[..., JwtBearerAuthenticator]


@pytest.fixture
def make(provider: Provider, clock: Clock) -> Make:
    def build(**overrides: Any) -> JwtBearerAuthenticator:
        jwks_url = overrides.pop("jwks_url", None)
        tenant = {} if "tenant_claim" in overrides else {"tenant_id": TENANT}  # exactly one (#163 review)
        settings = JwtSettings(issuer=ISSUER, audience=AUDIENCE, **tenant, **overrides)
        client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
        return JwtBearerAuthenticator(settings, JwksCache(client, ISSUER, jwks_url, monotonic=clock))

    return build


FIXED = "the identity provider's signing keys cannot be read"  # the 503 body: never a URL or a client error


def unavailable_reason(caplog: pytest.LogCaptureFixture) -> str:
    """What the server logged about the provider: the detail the 503 body leaves out."""
    found = [r for r in caplog.records if getattr(r, "event", None) == "auth.jwks_unavailable"]
    assert found, "the reason must be logged"
    return f"{found[-1].reason} {getattr(found[-1], 'error', '')}"


def bearer(token: str) -> AuthRequest:
    return AuthRequest(method="GET", path="/v1/jobs", headers={"authorization": f"Bearer {token}"})


# -- a valid token -------------------------------------------------------------------------------------


async def test_a_valid_token_becomes_an_actor(make: Make, provider: Provider) -> None:
    actor = await make().authenticate(bearer(provider.token()))
    assert actor is not None
    assert (actor.actor_id, actor.tenant_id, actor.credential_kind) == ("alice", "default", "actor")
    assert actor.permissions == frozenset({"jobs.run", "jobs.read"})
    assert actor.auth == AuthProvenance(method="jwt", issuer=ISSUER, credential_id="t-1")
    assert provider.requests == [DISCOVERY, JWKS_URL]  # found through the issuer's discovery document


async def test_claims_are_mapped_as_configured(make: Make, provider: Provider) -> None:
    authenticator = make(
        actor_claim="email", tenant_claim="tenant", scope_claim="scp", scope_prefix="api://engine/"
    )
    token = provider.token(
        email="alice@example.com",
        tenant="acme",
        scp=["api://engine/costs.read", "openid", "api://engine/discover"],
    )
    actor = await authenticator.authenticate(bearer(token))
    assert actor is not None
    assert (actor.actor_id, actor.tenant_id) == ("alice@example.com", "acme")
    assert actor.permissions == frozenset({"costs.read", "discover"})


# -- the role claim (ISS-33, D77 point 4) ----------------------------------------------------------------

ROLE = "https://engine.example.com/role"
ADMIN_ROLES = ["clearinghouse_admin", "tenant_admin", "auditor"]


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_the_role_claim_names_the_kind_of_credential(make: Make, provider: Provider, role: str) -> None:
    authenticator = make(role_claim=ROLE, tenant_claim="org")
    token = provider.token(org="acme", **{ROLE: role})
    actor = await authenticator.authenticate(bearer(token))
    assert actor is not None
    assert (actor.credential_kind, actor.actor_id, actor.tenant_id) == (role, "alice", "acme")
    assert actor.permissions == frozenset({"jobs.run", "jobs.read"})  # from the scopes, as for anyone


async def test_a_token_without_the_role_claim_is_an_ordinary_actors(make: Make, provider: Provider) -> None:
    actor = await make(role_claim=ROLE).authenticate(bearer(provider.token()))
    assert actor is not None and actor.credential_kind == "actor"


@pytest.mark.parametrize("role", [*ADMIN_ROLES, "unknown"])
async def test_with_no_role_claim_configured_no_token_is_an_admin(
    make: Make, provider: Provider, role: str
) -> None:
    """The engine reads no claim it was not told to: one named ``role`` may be the provider's own."""
    token = provider.token(role=role, **{ROLE: role}, scope="jobs.run")
    actor = await make().authenticate(bearer(token))
    assert actor is not None and actor.credential_kind == "actor"


@pytest.mark.parametrize("configured", [{}, {"role_claim": ROLE}], ids=["no role claim", "a role claim"])
async def test_no_scope_makes_an_admin(make: Make, provider: Provider, configured: dict[str, str]) -> None:
    scope = " ".join(["livepeer:admin", "admin.keys", "admin.allocations", "admin.read", *ADMIN_ROLES])
    actor = await make(**configured).authenticate(bearer(provider.token(scope=scope)))
    assert actor is not None
    assert (actor.credential_kind, actor.permissions) == ("actor", frozenset())


@pytest.mark.parametrize(
    "role",
    [
        "operator", "admin", "actor", "service", "", "Auditor", " auditor", "auditor tenant_admin",
        None, True, 1, [], ["auditor"], ["tenant_admin", "auditor"], {"auditor": True},
    ],
    ids=repr,
)  # fmt: skip
async def test_a_role_the_engine_does_not_know_refuses_the_token(
    make: Make, provider: Provider, role: object
) -> None:
    """Never an ordinary actor instead: the provider said something about this token that the engine cannot
    read, and only a token with no such claim is an actor's."""
    with pytest.raises(NotAuthenticated, match="role") as refused:
        await make(role_claim=ROLE).authenticate(bearer(provider.token(**{ROLE: role})))
    assert "clearinghouse_admin, tenant_admin or auditor" in str(refused.value)
    assert "operator" not in str(refused.value)  # the value is not repeated


async def test_a_role_does_not_spare_a_token_any_other_check(make: Make, provider: Provider) -> None:
    authenticator = make(role_claim=ROLE, tenant_claim="org")
    admin = {ROLE: "clearinghouse_admin"}
    with pytest.raises(NotAuthenticated, match="audience"):
        await authenticator.authenticate(bearer(provider.token(aud="https://other/", org="acme", **admin)))
    with pytest.raises(NotAuthenticated, match="org"):  # a tenant admin of no tenant is nobody
        await authenticator.authenticate(bearer(provider.token(**{ROLE: "tenant_admin"})))


async def test_actors_assert_and_unknown_scopes_are_never_granted(make: Make, provider: Provider) -> None:
    actor = await make().authenticate(bearer(provider.token(scope="actors.assert jobs.run openid email")))
    assert actor is not None and actor.permissions == frozenset({"jobs.run"})


async def test_a_token_without_kid_uses_the_only_key(make: Make, provider: Provider) -> None:
    assert await make().authenticate(bearer(provider.token(kid=None))) is not None


async def test_clock_skew_within_the_leeway_is_accepted(make: Make, provider: Provider) -> None:
    late = provider.token(exp=int(time.time()) - 10)
    assert await make(leeway_s=30).authenticate(bearer(late)) is not None
    with pytest.raises(NotAuthenticated, match="expired"):
        await make(leeway_s=0).authenticate(bearer(late))


async def test_the_configured_jwks_url_skips_discovery(make: Make, provider: Provider) -> None:
    assert await make(jwks_url=JWKS_URL).authenticate(bearer(provider.token())) is not None
    assert provider.requests == [JWKS_URL]


# -- not ours: the next authenticator gets a turn ----------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": "Bearer lpk_engine_key"},
        {"authorization": "Basic YWxpY2U6cHc="},
        {"authorization": "Bearer not.a-jwt"},
        {"authorization": "Bearer three.dotted.parts"},
    ],
    ids=["no header", "engine key", "basic", "garbage", "three parts, not a jwt"],
)
async def test_a_credential_that_is_not_a_jwt_is_not_ours(make: Make, headers: dict[str, str]) -> None:
    assert await make().authenticate(AuthRequest(method="GET", path="/", headers=headers)) is None


async def test_another_issuers_token_is_not_ours(make: Make, provider: Provider) -> None:
    assert await make().authenticate(bearer(provider.token(iss="https://other.example.com/"))) is None
    assert provider.requests == []  # recognized without fetching any key


# -- ours, but invalid: the chain stops with 401 ---------------------------------------------------------


@pytest.mark.parametrize(
    ("claims", "drop", "reason"),
    [
        ({"aud": "https://someone-else.example.com"}, (), "audience"),
        ({"exp": int(time.time()) - 3600}, (), "expired"),
        ({"nbf": int(time.time()) + 3600}, (), "not yet valid"),
        ({}, ("exp",), "exp"),
        ({}, ("aud",), "aud"),
        ({}, ("sub",), "sub"),
    ],
    ids=["wrong audience", "expired", "not yet valid", "no exp", "no aud", "no actor claim"],
)
async def test_an_invalid_token_from_our_issuer_is_refused(
    make: Make, provider: Provider, claims: dict[str, Any], drop: tuple[str, ...], reason: str
) -> None:
    with pytest.raises(NotAuthenticated, match=reason):
        await make().authenticate(bearer(provider.token(drop=drop, **claims)))


async def test_a_forged_signature_is_refused(make: Make, provider: Provider) -> None:
    provider.add_key("forger", publish=False)
    forged = jwt.encode(
        {"iss": ISSUER, "aud": AUDIENCE, "sub": "alice", "exp": int(time.time()) + 300},
        provider.keys["forger"],
        algorithm="RS256",
        headers={"kid": "k1", "typ": "at+jwt"},  # claims the provider's key id, signed with another key
    )
    with pytest.raises(NotAuthenticated, match="signature"):
        await make().authenticate(bearer(forged))


async def test_alg_none_is_refused(make: Make) -> None:
    unsigned = jwt.encode(
        {"iss": ISSUER, "aud": AUDIENCE, "sub": "alice", "exp": int(time.time()) + 300},
        None,
        algorithm="none",
    )
    with pytest.raises(NotAuthenticated, match="algorithm"):
        await make().authenticate(bearer(unsigned))


async def test_an_hmac_token_keyed_with_the_public_key_is_refused(make: Make, provider: Provider) -> None:
    """The classic confusion attack: HS256 with the RSA public key as the shared secret."""
    public_pem = (
        provider.keys["k1"]
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    header = jwt.utils.base64url_encode(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "k1"}).encode())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": "alice", "exp": int(time.time()) + 300}
    payload = jwt.utils.base64url_encode(json.dumps(claims).encode())
    import hashlib
    import hmac

    signature = hmac.new(public_pem, header + b"." + payload, hashlib.sha256).digest()
    token = b".".join([header, payload, jwt.utils.base64url_encode(signature)]).decode()
    with pytest.raises(NotAuthenticated, match="algorithm"):
        await make().authenticate(bearer(token))


async def test_an_algorithm_outside_the_allow_list_is_refused(make: Make, provider: Provider) -> None:
    with pytest.raises(NotAuthenticated, match="algorithm"):
        await make(algorithms=("ES256",)).authenticate(bearer(provider.token(alg="RS384")))


async def test_a_token_without_kid_is_refused_when_the_provider_has_several_keys(
    make: Make, provider: Provider
) -> None:
    provider.add_key("k2")
    with pytest.raises(NotAuthenticated, match="kid"):
        await make().authenticate(bearer(provider.token(kid=None)))


# -- signing keys change -------------------------------------------------------------------------------


async def test_a_new_signing_key_is_fetched_once_and_then_rate_limited(
    make: Make, provider: Provider, clock: Clock
) -> None:
    authenticator = make()
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    provider.add_key("k2")  # the provider rotates its signing key
    assert await authenticator.authenticate(bearer(provider.token(kid="k2"))) is not None
    assert provider.requests.count(JWKS_URL) == 2
    provider.add_key("k3", publish=False)
    with pytest.raises(NotAuthenticated, match="unknown signing key"):
        await authenticator.authenticate(bearer(provider.token(kid="k3")))
    with pytest.raises(NotAuthenticated, match="unknown signing key"):
        await authenticator.authenticate(bearer(provider.token(kid="k3")))
    assert provider.requests.count(JWKS_URL) == 2  # a stream of unknown kids cannot hammer the provider
    clock.now += 61
    provider.published.append("k3")
    assert await authenticator.authenticate(bearer(provider.token(kid="k3"))) is not None


async def test_keys_are_fetched_again_after_an_hour(make: Make, provider: Provider, clock: Clock) -> None:
    authenticator = make()
    await authenticator.authenticate(bearer(provider.token()))
    clock.now += 3601
    await authenticator.authenticate(bearer(provider.token()))
    assert provider.requests.count(JWKS_URL) == 2


# -- the provider ----------------------------------------------------------------------------------------


async def test_an_unreachable_provider_is_unavailable_not_unauthenticated(
    make: Make, provider: Provider
) -> None:
    provider.down = True
    with pytest.raises(ProviderUnavailable):
        await make().authenticate(bearer(provider.token()))


async def test_a_discovery_document_for_another_issuer_is_refused(
    make: Make, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    provider.issuer = "https://impostor.example.com/"
    with pytest.raises(ProviderUnavailable, match=FIXED):
        await make().authenticate(bearer(provider.token()))
    assert "issuer" in unavailable_reason(caplog)


@pytest.mark.parametrize(
    ("discovery", "jwks", "complaint"),
    [
        ({"issuer": ISSUER}, None, "jwks_uri"),
        ({"issuer": ISSUER, "jwks_uri": JWKS_URL}, {"keys": []}, "no usable signing keys"),
        ({"issuer": ISSUER, "jwks_uri": JWKS_URL}, ["not", "an", "object"], "JSON object"),
        ({"issuer": ISSUER, "jwks_uri": "ftp://idp.example.com/keys"}, None, "scheme"),
    ],
    ids=["no jwks_uri", "no keys", "not an object", "not http(s)"],
)
async def test_a_provider_that_publishes_nothing_usable_is_unavailable(
    provider: Provider, discovery: dict[str, Any], jwks: Any, complaint: str, caplog: pytest.LogCaptureFixture
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=discovery if str(request.url) == DISCOVERY else jwks)

    keys = JwksCache(httpx.AsyncClient(transport=httpx.MockTransport(handler)), ISSUER)
    authenticator = JwtBearerAuthenticator(
        JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys
    )
    with pytest.raises(ProviderUnavailable, match=FIXED):
        await authenticator.authenticate(bearer(provider.token()))
    assert complaint in unavailable_reason(caplog)
    await authenticator.aclose()


async def test_a_malformed_scope_claim_grants_nothing(make: Make, provider: Provider) -> None:
    actor = await make().authenticate(bearer(provider.token(scope=42)))
    assert actor is not None and actor.permissions == frozenset()


def test_the_challenge_is_a_bearer_realm(make: Make) -> None:
    assert make().challenge() == 'Bearer realm="livepeer-builder"'


# -- PR #50 review ---------------------------------------------------------------------------------------


async def test_a_sender_constrained_token_is_refused(make: Make, provider: Provider) -> None:
    """cnf binds the token to a certificate (RFC 8705) or a DPoP key (RFC 9449); this engine verifies
    neither, so accepting it as a bearer token would be the downgrade a stolen token needs."""
    for cnf in (
        {"jkt": "0ZcOCORZNYy-DWpqq30jZyJGHTN0d2HglBV3uiguA4I"},
        {"x5t#S256": "bwcK0esc3ACC3DB2Y5_lESsXE8o9ltc05O89jdN-dg2"},
    ):
        with pytest.raises(NotAuthenticated, match="sender-constrained"):
            await make().authenticate(bearer(provider.token(cnf=cnf)))


async def test_the_503_never_carries_the_key_url_or_the_client_error(
    make: Make, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    provider.down = True
    with pytest.raises(ProviderUnavailable) as raised:
        await make().authenticate(bearer(provider.token()))
    assert str(raised.value) == FIXED
    assert DISCOVERY in unavailable_reason(caplog) or "openid-configuration" in unavailable_reason(caplog)


async def test_a_discovered_key_url_that_fails_is_discovered_again(
    make: Make, provider: Provider, clock: Clock
) -> None:
    """A first jwks_uri that fails must not stick until restart: the issuer may fix or move it."""
    authenticator = make()
    provider.jwks_down = True
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token()))
    provider.jwks_down, provider.jwks_uri = False, JWKS_URL_2  # the issuer moves its keys
    clock.now += 6  # past the short pause after a failed fetch
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    assert provider.requests.count(DISCOVERY) == 2 and provider.requests[-1] == JWKS_URL_2


async def test_a_configured_key_url_is_never_replaced_by_discovery(
    make: Make, provider: Provider, clock: Clock
) -> None:
    authenticator = make(jwks_url=JWKS_URL)
    provider.jwks_down = True
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token()))
    provider.jwks_down = False
    clock.now += 6
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    assert DISCOVERY not in provider.requests


async def test_a_failed_refetch_does_not_use_up_the_minute(
    make: Make, provider: Provider, clock: Clock
) -> None:
    """While the provider is failing, an unknown kid is 503 (the keys could not be read), not 401, and the
    next minute is not lost: once a pause has passed, the refetch is tried again."""
    authenticator = make()
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    provider.add_key("k2")
    provider.jwks_down = True
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token(kid="k2")))
    fetches = provider.requests.count(JWKS_URL)
    with pytest.raises(ProviderUnavailable):  # within the pause: 503 again, and the provider is left alone
        await authenticator.authenticate(bearer(provider.token(kid="k2")))
    assert provider.requests.count(JWKS_URL) == fetches
    provider.jwks_down = False
    clock.now += 6
    assert await authenticator.authenticate(bearer(provider.token(kid="k2"))) is not None


@pytest.mark.parametrize(
    "fields", [{"use": "enc"}, {"key_ops": ["encrypt", "wrapKey"]}], ids=["use enc", "key_ops without verify"]
)
async def test_a_key_not_for_signatures_never_verifies_one(
    make: Make, provider: Provider, fields: dict[str, Any]
) -> None:
    provider.extra["k1"] = fields
    with pytest.raises((NotAuthenticated, ProviderUnavailable)):  # no signing key left at all
        await make().authenticate(bearer(provider.token()))
    provider.add_key("k2")  # with a real signing key published beside it
    authenticator = make()
    with pytest.raises(NotAuthenticated, match="unknown signing key"):
        await authenticator.authenticate(bearer(provider.token(kid="k1")))
    # no kid: the only *signing* key is k2, so a token signed with the encryption key k1 does not verify
    with pytest.raises(NotAuthenticated, match="signature"):
        await authenticator.authenticate(bearer(provider.token(kid=None)))
    assert await authenticator.authenticate(bearer(provider.token(kid="k2"))) is not None


async def test_a_key_without_use_still_signs(make: Make, provider: Provider) -> None:
    provider.extra["k1"] = {"use": None}  # several issuers omit it
    assert await make().authenticate(bearer(provider.token())) is not None


async def test_a_token_must_use_the_algorithm_its_key_declares(make: Make, provider: Provider) -> None:
    """The key is published for RS256; the same RSA key must not verify an RS384 token (RFC 8725)."""
    with pytest.raises(NotAuthenticated, match="algorithm"):
        await make(algorithms=("RS256", "RS384")).authenticate(bearer(provider.token(alg="RS384")))


async def test_a_key_url_that_worked_and_then_fails_is_discovered_again(
    make: Make, provider: Provider, clock: Clock
) -> None:
    """The issuer moves its keys: the URL that served them yesterday must not be kept once it fails."""
    authenticator = make()
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    provider.jwks_uri = JWKS_URL_2  # the old URL now fails; discovery names the new one
    clock.now += 3601  # the cached keys are due for a refresh
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token()))
    clock.now += 6
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    assert provider.requests[-2:] == [DISCOVERY, JWKS_URL_2]


# -- PR #50, John's review (D47) ---------------------------------------------------------------------------


def hand_signed(provider: Provider, header: dict[str, Any]) -> str:
    """A valid token signed with k1 under a header PyJWT's encoder would not write."""
    claims = jwt.decode(provider.token(), options={"verify_signature": False})
    signing_input = b".".join(
        jwt.utils.base64url_encode(json.dumps(part).encode()) for part in (header, claims)
    )
    rsa_sha256 = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    signature = rsa_sha256.sign(signing_input, provider.keys["k1"])
    return b".".join([signing_input, jwt.utils.base64url_encode(signature)]).decode()


@pytest.mark.parametrize("typ", ["at+jwt", "application/at+jwt", "AT+JWT"])
async def test_an_rfc_9068_access_token_type_is_accepted(make: Make, provider: Provider, typ: str) -> None:
    assert await make().authenticate(bearer(provider.token(typ=typ))) is not None


@pytest.mark.parametrize(
    "typ", ["JWT", "logout+jwt", None], ids=["JWT (an ID token)", "logout token", "no typ"]
)
async def test_any_other_token_type_is_refused_by_default(
    make: Make, provider: Provider, typ: str | None
) -> None:
    """An ID token or a logout token with the right audience is not an API credential (RFC 9068 4)."""
    no_typ = {"alg": "RS256", "kid": "k1"}  # PyJWT always writes typ
    token = hand_signed(provider, no_typ) if typ is None else provider.token(typ=typ)
    with pytest.raises(NotAuthenticated, match="type"):
        await make().authenticate(bearer(token))


@pytest.mark.parametrize("claim", ["client_id", "jti", "iat"])
async def test_a_strict_access_token_needs_its_rfc_9068_claims(
    make: Make, provider: Provider, claim: str
) -> None:
    with pytest.raises(NotAuthenticated, match=claim):
        await make().authenticate(bearer(provider.token(drop=(claim,))))


async def test_the_opt_out_accepts_a_plain_jwt_and_still_needs_iat(make: Make, provider: Provider) -> None:
    """For a provider that cannot send at+jwt: weaker (only the audience tells it from an ID token)."""
    lenient = make(token_types=("at+jwt", "application/at+jwt", "jwt"))
    assert (
        await lenient.authenticate(bearer(provider.token(typ="JWT", drop=("client_id", "jti")))) is not None
    )
    with pytest.raises(NotAuthenticated, match="iat"):  # the lifetime cap needs it in every mode
        await lenient.authenticate(bearer(provider.token(typ="JWT", drop=("iat",))))


async def test_a_token_that_lives_too_long_is_refused(make: Make, provider: Provider) -> None:
    now = int(time.time())
    with pytest.raises(NotAuthenticated, match="lifetime"):
        await make().authenticate(bearer(provider.token(iat=now, exp=now + 86400)))  # a day
    assert await make(max_lifetime_s=86400).authenticate(bearer(provider.token(iat=now, exp=now + 86400)))


async def test_an_audience_list_that_contains_the_engine_is_accepted(make: Make, provider: Provider) -> None:
    assert (
        await make().authenticate(bearer(provider.token(aud=["https://other.example", AUDIENCE]))) is not None
    )


async def test_a_symmetric_key_is_never_a_signing_key(make: Make, provider: Provider) -> None:
    provider.raw_keys = [
        {"kty": "oct", "k": "c2VjcmV0", "kid": "shared"}
    ]  # with k1 the only real signing key
    assert await make().authenticate(bearer(provider.token(kid=None))) is not None


@pytest.mark.parametrize(
    "headers",
    [{"crit": ["urn:example:unknown"], "urn:example:unknown": True}, {"kid": 5}],
    ids=["unknown crit", "kid not a string"],
)
async def test_a_bad_header_on_our_issuers_token_is_401(
    make: Make, provider: Provider, headers: dict[str, Any]
) -> None:
    """Our issuer's token with a header PyJWT will not read is ours and invalid, not someone else's."""
    token = hand_signed(provider, {"alg": "RS256", "kid": "k1", "typ": "at+jwt"} | headers)
    with pytest.raises(NotAuthenticated):
        await make().authenticate(bearer(token))


async def test_an_http_key_url_needs_the_dev_override(
    provider: Provider, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    provider.jwks_uri = "http://idp.example.com/keys"  # served, so only the scheme decides

    def build(**options: Any) -> JwtBearerAuthenticator:
        client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
        keys = JwksCache(client, ISSUER, monotonic=clock, **options)
        return JwtBearerAuthenticator(JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys)

    with pytest.raises(ProviderUnavailable):
        await build().authenticate(bearer(provider.token()))
    assert "scheme" in unavailable_reason(caplog)
    assert await build(allow_http=True).authenticate(bearer(provider.token())) is not None


async def test_an_rfc_8414_issuer_with_a_path_is_discovered(clock: Clock) -> None:
    """An issuer that publishes only RFC 8414 metadata, which inserts the well-known segment before the path."""
    issuer = "https://idp.example.com/realms/app"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://idp.example.com/.well-known/oauth-authorization-server/realms/app":
            return httpx.Response(
                200, json={"issuer": issuer, "jwks_uri": "https://idp.example.com/realms/app/keys"}
            )
        if str(request.url) == "https://idp.example.com/realms/app/keys":
            public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
            return httpx.Response(200, json={"keys": [public | {"kid": "k1"}]})
        return httpx.Response(404)  # no OpenID configuration

    keys = JwksCache(httpx.AsyncClient(transport=httpx.MockTransport(handler)), issuer, monotonic=clock)
    authenticator = JwtBearerAuthenticator(
        JwtSettings(issuer=issuer, audience=AUDIENCE, tenant_id=TENANT), keys
    )
    now = int(time.time())
    claims = {
        "iss": issuer,
        "aud": AUDIENCE,
        "sub": "alice",
        "iat": now,
        "exp": now + 300,
        "jti": "j",
        "client_id": "c",
    }
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1", "typ": "at+jwt"})
    assert await authenticator.authenticate(bearer(token)) is not None


async def test_a_key_set_larger_than_the_cap_is_unavailable(make: Make, provider: Provider) -> None:
    provider.padding = 2 * 1024 * 1024
    with pytest.raises(ProviderUnavailable):
        await make().authenticate(bearer(provider.token()))


async def test_a_due_refresh_runs_beside_requests_and_a_removed_key_stops_within_minutes(
    make: Make, provider: Provider, clock: Clock
) -> None:
    """Keys are refreshed after 10 minutes in the background: requests keep using the cached keys, so a
    slow provider never stalls them, and a key the provider removed stops verifying once that refresh
    lands. Past an hour, the cache is too old to serve and requests wait for a fetch (#50 review)."""
    authenticator = make()
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    provider.add_key("k2")
    provider.published = ["k2"]  # k1 is withdrawn
    clock.now += 601
    assert await authenticator.authenticate(bearer(provider.token())) is not None  # served from the cache
    for _ in range(20):  # let the background refresh land
        await asyncio.sleep(0)
    with pytest.raises(NotAuthenticated, match="unknown signing key"):
        await authenticator.authenticate(bearer(provider.token()))
    provider.down = True
    clock.now += 3601
    with pytest.raises(ProviderUnavailable):  # too old to serve: the request waits for a fetch, which fails
        await authenticator.authenticate(bearer(provider.token(kid="k2")))


async def test_the_opt_out_accepts_a_token_with_no_type(make: Make, provider: Provider) -> None:
    lenient = make(token_types=("at+jwt", "jwt"))
    assert (
        await lenient.authenticate(bearer(hand_signed(provider, {"alg": "RS256", "kid": "k1"}))) is not None
    )


async def test_rfc_8414_is_tried_only_when_the_openid_document_cannot_be_fetched(
    provider: Provider, clock: Clock
) -> None:
    """A document that answers but is wrong is the provider's mistake, not a missing document."""

    def handler(request: httpx.Request) -> httpx.Response:
        provider.requests.append(str(request.url))
        return httpx.Response(200, json=["not", "an", "object"])

    keys = JwksCache(httpx.AsyncClient(transport=httpx.MockTransport(handler)), ISSUER, monotonic=clock)
    with pytest.raises(ProviderUnavailable):
        await JwtBearerAuthenticator(
            JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys
        ).authenticate(bearer(provider.token()))
    assert provider.requests == [DISCOVERY]


async def test_one_background_refresh_at_a_time(make: Make, provider: Provider, clock: Clock) -> None:
    authenticator = make()
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    clock.now += 601
    for _ in range(3):  # three requests while the refresh is still running
        assert await authenticator.authenticate(bearer(provider.token())) is not None
    for _ in range(20):
        await asyncio.sleep(0)
    assert provider.requests == [DISCOVERY, JWKS_URL, JWKS_URL]
    await authenticator.aclose()


async def test_a_failed_background_refresh_keeps_the_cached_keys_and_pauses(
    make: Make, provider: Provider, clock: Clock
) -> None:
    authenticator = make()
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    provider.jwks_down = True
    clock.now += 601
    assert await authenticator.authenticate(bearer(provider.token())) is not None  # starts the refresh
    for _ in range(20):
        await asyncio.sleep(0)
    clock.now += 1  # within the pause: no new refresh
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    for _ in range(20):
        await asyncio.sleep(0)
    assert provider.requests == [DISCOVERY, JWKS_URL, JWKS_URL]


async def test_closing_cancels_a_refresh_the_provider_never_answers(provider: Provider, clock: Clock) -> None:
    hang = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if hang.is_set():
            await asyncio.Event().wait()  # never answers
        return provider.handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    keys = JwksCache(client, ISSUER, monotonic=clock)
    authenticator = JwtBearerAuthenticator(
        JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys
    )
    assert await authenticator.authenticate(bearer(provider.token())) is not None
    hang.set()
    clock.now += 601
    assert await authenticator.authenticate(bearer(provider.token())) is not None  # the refresh hangs
    await asyncio.wait_for(authenticator.aclose(), timeout=2)


async def test_a_key_that_cannot_be_loaded_is_skipped(make: Make, provider: Provider) -> None:
    provider.raw_keys = [{"kty": "RSA", "kid": "broken", "n": "!", "e": "AQAB"}]
    assert await make().authenticate(bearer(provider.token(kid=None))) is not None


# -- registration on first sign-in (#52, D48) ---------------------------------------------------------------


async def test_the_name_claim_becomes_the_display_name(make: Make, provider: Provider) -> None:
    """The name an operator recognises (preferred_username by default); the actor stays the immutable sub."""
    actor = await make().authenticate(bearer(provider.token(preferred_username="alice")))
    assert actor is not None and (actor.actor_id, actor.display_name) == ("alice", "alice")
    renamed = await make(name_claim="name").authenticate(bearer(provider.token(name="Alice Smith")))
    assert renamed is not None and renamed.display_name == "Alice Smith"
    off = await make(name_claim=None).authenticate(bearer(provider.token(preferred_username="alice")))
    assert off is not None and off.display_name is None
    missing = await make().authenticate(bearer(provider.token(preferred_username=42)))
    assert missing is not None and missing.display_name is None  # not text: no name, never a 401


@pytest.mark.parametrize("claim", ["sub", "tenant"])
async def test_an_identity_longer_than_the_engine_stores_is_a_401(
    make: Make, provider: Provider, claim: str
) -> None:
    """Actor and tenant ids are stored in 200 characters on every record. A longer subject or
    tenant claim is refused when the token is checked, not on each write: cutting it would merge
    two people (John, #53 review)."""
    authenticator = make(tenant_claim="tenant")
    with pytest.raises(NotAuthenticated, match=f"{claim} claim is no id a record can keep"):
        await authenticator.authenticate(bearer(provider.token(**{"tenant": "acme", claim: "x" * 201})))
    fits = await authenticator.authenticate(bearer(provider.token(**{"tenant": "acme", claim: "x" * 200})))
    assert fits is not None


@pytest.mark.parametrize("claim", ["sub", "tenant"])
async def test_an_identity_holding_a_nul_is_a_401(make: Make, provider: Provider, claim: str) -> None:
    """A NUL is text no record keeps (``StoredText``): PostgreSQL refuses it in any text column. It is
    refused when the token is checked, as a long id is, before anything is written (A14)."""
    authenticator = make(tenant_claim="tenant")
    with pytest.raises(NotAuthenticated, match=f"{claim} claim is no id a record can keep"):
        await authenticator.authenticate(bearer(provider.token(**{"tenant": "acme", claim: "a\x00b"})))


# -- PR #50 review, round 2 (D49) ----------------------------------------------------------------------------


@pytest.mark.parametrize("claim", ["exp", "iat"])
async def test_a_numeric_string_date_is_a_401_not_a_500(make: Make, provider: Provider, claim: str) -> None:
    """PyJWT accepts "1793052138" for exp/iat and leaves the string in the claims (#50 review)."""
    now = int(time.time())
    value = str(now + 300 if claim == "exp" else now)
    with pytest.raises(NotAuthenticated, match="NumericDate"):
        await make().authenticate(bearer(provider.token(**{claim: value})))


@pytest.mark.parametrize("field", ["kty", "alg"])
async def test_a_key_with_a_non_text_field_is_skipped_not_a_500(
    make: Make, provider: Provider, field: str, caplog: pytest.LogCaptureFixture
) -> None:
    provider.extra = {"k1": {field: ["RSA"] if field == "kty" else ["RS256"]}}  # the only published key
    with pytest.raises(ProviderUnavailable):
        await make().authenticate(bearer(provider.token()))
    assert "no usable signing keys" in unavailable_reason(caplog)


async def test_the_pause_starts_when_a_slow_fetch_fails_not_before_it(clock: Clock) -> None:
    """A provider that takes longer than the pause to fail must still be left alone afterwards."""
    requests: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        clock.now += 6  # each attempt takes 6 s, longer than the 5 s pause
        return httpx.Response(503)

    keys = JwksCache(httpx.AsyncClient(transport=httpx.MockTransport(handler)), ISSUER, monotonic=clock)
    authenticator = JwtBearerAuthenticator(
        JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys
    )
    provider = Provider()
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token()))
    tried = len(requests)
    for kid in ("random-1", "random-2"):
        provider.add_key(kid, publish=False)
    for kid in ("k1", "random-1", "random-2"):  # nothing is cached, so every kid is a cold start here
        with pytest.raises(ProviderUnavailable):
            await authenticator.authenticate(bearer(provider.token(kid=kid)))
    assert len(requests) == tried  # nothing new within the pause


async def test_an_older_refresh_never_overwrites_a_newer_key_set(
    make: Make, provider: Provider, clock: Clock
) -> None:
    """A background refresh that started before a rotation must not put back the withdrawn key (#50 review)."""
    authenticator = make()
    assert await authenticator.authenticate(bearer(provider.token())) is not None  # k1 cached
    gate = asyncio.Event()
    plain = provider.handler

    async def slow_first_keys(request: httpx.Request) -> httpx.Response:
        if str(request.url) == JWKS_URL and not gate.is_set():
            answer = plain(request)  # the key set as it is now: k1
            await gate.wait()
            return answer
        return plain(request)

    authenticator._keys._client._transport = httpx.MockTransport(slow_first_keys)  # type: ignore[attr-defined]
    clock.now += 601
    assert await authenticator.authenticate(bearer(provider.token())) is not None  # starts the refresh, k1
    await asyncio.sleep(0)
    provider.add_key("k2")
    provider.published = ["k2"]  # rotated: k1 withdrawn while the refresh is still reading
    gate.set()
    assert await authenticator.authenticate(bearer(provider.token(kid="k2"))) is not None  # fresh, after it
    for _ in range(20):
        await asyncio.sleep(0)
    with pytest.raises(NotAuthenticated, match="unknown signing key"):
        await authenticator.authenticate(bearer(provider.token()))  # k1 stays withdrawn


async def test_a_document_that_trickles_is_cut_off_at_the_deadline(
    provider: Provider, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """The fetch timeout bounds the whole document, not each read (#50 review)."""

    async def trickle() -> AsyncIterator[bytes]:
        yield b'{"issuer": "'
        while True:
            await asyncio.sleep(0.05)
            yield b" "

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=trickle())

    keys = JwksCache(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ISSUER,
        monotonic=clock,
        fetch_timeout_s=0.3,
    )
    started = time.monotonic()
    with pytest.raises(ProviderUnavailable):
        await JwtBearerAuthenticator(
            JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys
        ).authenticate(bearer(provider.token()))
    assert time.monotonic() - started < 2  # two documents (OpenID, RFC 8414), 0.3 s each
    assert "TimeoutError" in unavailable_reason(caplog)


async def test_a_prefixed_operation_scope_is_a_permission_never_admin(make: Make, provider: Provider) -> None:
    """With LPB_JWT_SCOPE_PREFIX=api:, api:jobs.run is jobs.run; only the role claim makes an admin."""
    configured = make(scope_prefix="api:", role_claim=ROLE)
    actor = await configured.authenticate(bearer(provider.token(scope="api:jobs.run")))
    assert (
        actor is not None
        and actor.credential_kind == "actor"
        and actor.permissions == frozenset({"jobs.run"})
    )
    unconfigured = await make(scope_prefix="api:").authenticate(bearer(provider.token(scope="api:jobs.run")))
    assert unconfigured is not None and unconfigured.credential_kind == "actor"


async def test_any_unexpected_failure_reading_keys_is_a_503_and_a_pause(
    provider: Provider, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """Whatever goes wrong while reading keys answers 503 and pauses, never a 500 (#50 review)."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise RuntimeError("the transport broke")

    keys = JwksCache(httpx.AsyncClient(transport=httpx.MockTransport(handler)), ISSUER, monotonic=clock)
    authenticator = JwtBearerAuthenticator(
        JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys
    )
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token()))
    assert "RuntimeError" in unavailable_reason(caplog)
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token()))
    assert len(calls) == 1  # paused


# -- PR #50 review, follow-up (D50) -------------------------------------------------------------------------


def reheaded(token: str, **header: Any) -> str:
    """The same claims and signature under another header: what a client choosing its own ``alg`` sends."""
    _, payload, signature = token.split(".")
    return ".".join([jwt.utils.base64url_encode(json.dumps(header).encode()).decode(), payload, signature])


async def test_a_key_without_alg_still_verifies_its_own_family(make: Make, provider: Provider) -> None:
    provider.extra = {"k1": {"alg": None}}  # RFC 7517 makes alg optional; the header then names it
    assert await make().authenticate(bearer(provider.token())) is not None


async def test_a_key_without_alg_refuses_another_familys_algorithm_with_a_401(
    make: Make, provider: Provider
) -> None:
    """An RSA key published without alg, and an ES256 header: PyJWT raised TypeError, a 500 (#50 review)."""
    provider.extra = {"k1": {"alg": None}}
    token = reheaded(provider.token(), alg="ES256", kid="k1", typ="at+jwt")
    with pytest.raises(NotAuthenticated, match="cannot use"):
        await make().authenticate(bearer(token))


async def test_an_rsa_algorithm_never_uses_an_ec_key(make: Make, provider: Provider) -> None:
    """The other direction: an EC key published without alg, and an RS256 header."""
    public = ec.generate_private_key(ec.SECP256R1()).public_key()
    provider.raw_keys = [json.loads(jwt.algorithms.ECAlgorithm.to_jwk(public)) | {"kid": "e1", "use": "sig"}]
    token = reheaded(provider.token(), alg="RS256", kid="e1", typ="at+jwt")
    with pytest.raises(NotAuthenticated, match="cannot use"):
        await make().authenticate(bearer(token))


@pytest.mark.filterwarnings("ignore::jwt.warnings.InsecureKeyLengthWarning")  # signing it, here
async def test_an_rsa_key_shorter_than_2048_bits_never_verifies(make: Make, provider: Provider) -> None:
    """PyJWT only warns about a short key unless asked to enforce the minimum (#50 review)."""
    provider.keys["k1"] = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505 - the point
    with pytest.raises(NotAuthenticated, match="1024 bits"):
        await make().authenticate(bearer(provider.token()))


async def test_unknown_kids_during_an_outage_leave_the_provider_alone(
    provider: Provider, clock: Clock
) -> None:
    """With keys cached, an unknown kid's refetch fails slowly; the next unknown kids wait out the pause."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if provider.down:
            clock.now += 6  # each failing attempt takes 6 s, longer than the 5 s pause
        return provider.handler(request)

    keys = JwksCache(httpx.AsyncClient(transport=httpx.MockTransport(handler)), ISSUER, monotonic=clock)
    authenticator = JwtBearerAuthenticator(
        JwtSettings(issuer=ISSUER, audience=AUDIENCE, tenant_id=TENANT), keys
    )
    assert await authenticator.authenticate(bearer(provider.token())) is not None  # k1 cached
    for kid in ("random-1", "random-2", "random-3"):
        provider.add_key(kid, publish=False)  # signed with a key the provider never publishes
    provider.down = True
    with pytest.raises(ProviderUnavailable):
        await authenticator.authenticate(bearer(provider.token(kid="random-1")))  # the refetch fails
    tried = len(provider.requests)
    for kid in ("random-2", "random-3"):
        with pytest.raises(ProviderUnavailable):
            await authenticator.authenticate(bearer(provider.token(kid=kid)))
    assert len(provider.requests) == tried  # nothing new within the pause
    assert await authenticator.authenticate(bearer(provider.token())) is not None  # k1 still verifies
