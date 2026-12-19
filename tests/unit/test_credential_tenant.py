"""#195: a tenant's own routes take the tenant from the credential (#165, #185), and the tenant id is
held to the stored-text rule before any route uses it.

Issuing a key on these routes now refuses such an id before the key is stored. A key already stored
with one (SQLite accepted the row before this check) is copied into the credential unchanged and refused
here too. A JWT's tenant claim is refused past 200 characters but may hold a NUL (traced in
``adapters/jwt_claims.py``, not exercised here). A supplied ``Authenticator`` (or an importing app's
``ActorContext``) can carry either, and the allotment handler then built an ``AllotRequest`` whose
``tenant_id`` refused it: a ``ValidationError`` inside the handler, so HTTP 500. The credential is now
refused (403) where the tenant is resolved, before any handler builds a request from it.
"""

from decimal import Decimal

import httpx
import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext, AuthRequest
from livepeer_builder.http import create_app
from livepeer_builder.testing import FakeAllocationManager
from tests.conftest import EngineFactory

AMOUNT = {"amount": str(Decimal(5)), "currency": "USD"}


class TenantHeaderAuthenticator:
    """An enterprise authenticator that trusts ``x-tenant`` as a tenant admin's tenant, as a proxy in
    front of the engine might, without the engine's own limits on the value."""

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        tenant = request.header("x-tenant")
        if tenant is None:
            return None
        return ActorContext(actor_id="desk", tenant_id=tenant, credential_kind="tenant_admin")

    def challenge(self) -> str | None:
        return None


@pytest.fixture
async def client(make_engine: EngineFactory) -> httpx.AsyncClient:
    engine = await make_engine(supply=EngineSupply(authenticators=(TenantHeaderAuthenticator(),)))
    app = create_app(engine, manage_lifecycle=False)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")


@pytest.mark.parametrize("tenant_id", ["g" * 201, "grant\x00one"], ids=["201 characters", "a NUL"])
@pytest.mark.parametrize(
    ("method", "route", "body"),
    [
        ("POST", "/actors/user_1/allocation", {"operation_ref": "allot-1", "amount": AMOUNT}),
        ("GET", "/actors", None),
        ("POST", "/keys", {"operation_ref": "key-1", "actor_id": "reader"}),
    ],
    ids=["allot", "list actors", "issue key"],
)
async def test_a_credential_tenant_id_a_record_cannot_keep_is_refused_before_the_handler(
    client: httpx.AsyncClient,
    manager: FakeAllocationManager,
    tenant_id: str,
    method: str,
    route: str,
    body: dict[str, object] | None,
) -> None:
    calls = list(manager.calls)
    async with client:
        refused = await client.request(
            method, "/v1/clearinghouse" + route, json=body, headers={"x-tenant": tenant_id}
        )
    assert refused.status_code == 403, refused.text
    assert "tenant id" in refused.json()["detail"]
    assert manager.calls == calls  # nothing was asked of the provider


async def test_a_credential_tenant_id_of_200_characters_is_taken(
    client: httpx.AsyncClient, manager: FakeAllocationManager
) -> None:
    tenant_id = "g" * 200
    manager.add_grant(tenant_id)
    async with client:
        allotted = await client.post(
            "/v1/clearinghouse/actors/user_1/allocation",
            json={"operation_ref": "allot-1", "amount": AMOUNT},
            headers={"x-tenant": tenant_id},
        )
    assert allotted.status_code == 201, allotted.text
    assert allotted.json()["tenant_id"] == tenant_id
