"""The session proxy never sends a credential to a session's app (P2), in a header of an authenticator's own
too (review of #106).

An authenticator that reads its credential from headers of its own names them (``credential_headers``,
``HeaderCredentialAuthenticator``); the chain gathers its authenticators' names, and the proxy leaves each
out of what it sends the app, over HTTP and over a WebSocket. The example's signed SSO headers have no
expiry, so a runner that received them could sign in as the user.
"""

from dataclasses import dataclass

import aiohttp
import httpx
import pytest
from embedded_example import SECRET, SignedSsoHeaderAuthenticator, sign

from livepeer_builder import ActorContext, AuthRequest, EngineSupply
from livepeer_builder.adapters.auth import AuthenticatorChain
from livepeer_builder.contracts.sessions import credential_headers, to_app
from livepeer_builder.http import create_app
from livepeer_builder.protocols import HeaderCredentialAuthenticator
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.testing import MemorySecretStore, ScriptedReservation, ScriptedReservations
from tests.conftest import EngineFactory, allot
from tests.unit.test_session_socket import serving
from tests.unit.test_sessions import ALICE, APP, persistent

SSO = {"x-sso-user", "x-sso-tenant", "x-sso-team", "x-sso-signature"}


@dataclass
class Served:
    engine: BuilderEngine
    held: list[ScriptedReservation]
    signed: dict[str, str]  # alice's SSO headers


@pytest.fixture
async def served(make_engine: EngineFactory) -> Served:
    held = [ScriptedReservation(session_id=f"s-{n}") for n in range(2)]
    supply = EngineSupply(
        transport=ScriptedReservations(reservations=list(held)),
        secret_store=MemorySecretStore(),
        authenticators=(SignedSsoHeaderAuthenticator(SECRET),),
    )
    engine = await make_engine((persistent(),), supply=supply)
    await allot(engine, ALICE)
    signed = {
        "X-SSO-User": "alice",
        "X-SSO-Tenant": ALICE.tenant_id,
        "X-SSO-Team": "red",
        "X-SSO-Signature": sign(SECRET, "alice", ALICE.tenant_id, "red"),
    }
    return Served(engine, held, signed)


class Named:
    """An authenticator that names its headers, in any case."""

    credential_headers = frozenset({"X-Corp-Token"})

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:  # NOSONAR - async by protocol
        return None

    def challenge(self) -> str | None:
        return None


def test_the_chain_gathers_the_names_its_authenticators_give() -> None:
    assert isinstance(Named(), HeaderCredentialAuthenticator)
    assert isinstance(SignedSsoHeaderAuthenticator(SECRET), HeaderCredentialAuthenticator)
    chain = AuthenticatorChain([SignedSsoHeaderAuthenticator(SECRET), Named()])
    assert credential_headers(chain) == SSO | {"x-corp-token"}  # lowercase, as to_app compares them
    assert credential_headers(AuthenticatorChain([])) == frozenset()
    assert credential_headers(object()) == frozenset()  # one that names none
    assert credential_headers(Spelled("X-Corp-Token")) == {"x-corp-token"}  # one name, not its letters
    assert credential_headers(Spelled(None)) == frozenset()


class Spelled:
    def __init__(self, names: object) -> None:
        self.credential_headers = names


def test_to_app_leaves_out_the_named_headers_in_any_case() -> None:
    sent = [("X-Corp-Token", "t"), ("x-corp-token", "t"), ("X-Custom", "yes")]
    assert to_app(sent, frozenset({"x-corp-token"})) == (("x-custom", "yes"),)
    assert to_app(sent) == (("x-corp-token", "t"), ("x-corp-token", "t"), ("x-custom", "yes"))


async def test_the_engine_s_authenticator_names_the_sso_headers(served: Served) -> None:
    assert credential_headers(served.engine.authenticator) == SSO  # through the sightings recorder too


async def test_the_proxy_never_sends_the_sso_headers_to_the_app(served: Served) -> None:
    app = create_app(served.engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        opened = await client.post("/v1/sessions", json={"app": APP}, headers=served.signed)
        assert opened.status_code == 201, opened.text
        sent = await client.post(
            f"{opened.json()['proxy_path']}/run", content=b"{}", headers={**served.signed, "X-Custom": "yes"}
        )
    assert sent.status_code == 200
    (received,) = served.held[0].forwarded
    names = dict(received.headers)
    assert names["x-custom"] == "yes" and not SSO & names.keys()


async def test_the_websocket_relay_never_sends_the_sso_headers_to_the_app(served: Served) -> None:
    async with (
        serving(create_app(served.engine, manage_lifecycle=False)) as base,
        aiohttp.ClientSession() as client,
    ):
        answer = await client.post(f"http://{base}/v1/sessions", json={"app": APP}, headers=served.signed)
        assert answer.status == 201, await answer.text()
        url = f"ws://{base}{(await answer.json())['proxy_path']}/stream"
        async with client.ws_connect(url, headers={**served.signed, "X-Custom": "yes"}) as socket:
            await socket.send_str("hello")
            assert await socket.receive_str() == "hello"
    (app_side,) = served.held[0].connected
    assert app_side.request is not None
    names = dict(app_side.request.headers)
    assert names["x-custom"] == "yes" and not SSO & names.keys()
