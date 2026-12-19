"""ISS-33: an admin by token is confined as an admin by key is, read from the route table.

A token's role claim (``LPB_JWT_ROLE_CLAIM``) names the kind of its credential, and the built-in policy and
the routes ask the kind, never where the credential came from. ``test_admin_route_sweep.py`` sweeps the
admin routes with engine keys; here the same routes meet an identity provider's tokens, on an engine whose
tokens name their tenant in a claim. Two tenants, ``default`` and ``other``, each with an actor ``alice`` of
its own who has run one job, so an answer that mixed them would show.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest
from fastapi import FastAPI

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.adapters.jwt import JwksCache, JwtBearerAuthenticator, JwtSettings
from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.http import create_app
from livepeer_builder.testing import FakeAllocationManager, ScriptedTransport
from tests.conftest import EngineFactory, allot
from tests.unit.test_access_sweep import ANY_CALLER, JOBS, PUBLIC, body_for, operations, path_of, query_for
from tests.unit.test_admin_route_sweep import ADMIN_PATHS, WRITES, admin_routes, everything_stored
from tests.unit.test_jwt import AUDIENCE, ISSUER, Clock, Provider

ROLE, TENANT = "lpb_role", "org"
TENANTS = ("default", "other")


@dataclass
class Service:
    app: FastAPI
    client: httpx.AsyncClient
    engine: BuilderEngine
    provider: Provider
    jobs: dict[str, str]  # each tenant's one job, alice's

    def token(
        self, tenant: str, role: object = None, sub: str = "someone", scope: str = "openid"
    ) -> dict[str, str]:
        """A bearer the provider signed. ``None`` sends no role claim: an ordinary actor's token."""
        claims = {TENANT: tenant} | ({} if role is None else {ROLE: role})
        return {"Authorization": f"Bearer {self.provider.token(sub=sub, scope=scope, **claims)}"}


@pytest.fixture
async def service(
    make_engine: EngineFactory, transport: ScriptedTransport, manager: FakeAllocationManager
) -> AsyncIterator[Service]:
    provider = Provider()
    settings = JwtSettings(issuer=ISSUER, audience=(AUDIENCE,), tenant_claim=TENANT, role_claim=ROLE)
    keys = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
    jwt = JwtBearerAuthenticator(settings, JwksCache(keys, ISSUER, monotonic=Clock()))
    engine = await make_engine(supply=EngineSupply(authenticators=(jwt,)))
    jobs: dict[str, str] = {}
    for tenant in TENANTS:
        alice = ActorContext(actor_id="alice", tenant_id=tenant, permissions=JOBS)
        await allot(engine, alice)
        transport.steps = [ScriptedTransport.ok()]
        jobs[tenant] = str((await engine.jobs.run(alice, JobRequest(app="example/echo"))).job.id)
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        yield Service(app, client, engine, provider, jobs)
    await jwt.aclose()


async def test_an_unrecognised_role_is_401_on_every_operation_but_the_public_ones(service: Service) -> None:
    """The scopes of a builder do not help it: the token is refused, never read as an actor's."""
    headers = service.token("default", "operator", sub="alice", scope=" ".join(JOBS))
    wrong: list[str] = []
    swept = [
        (method, route) for method, route in operations(service.app) if (method, route.path) not in PUBLIC
    ]
    assert len(swept) > len(ANY_CALLER)
    for method, route in swept:
        answer = await service.client.request(
            method,
            path_of(route, service.jobs["default"]),
            json=body_for(route),
            params=query_for(route),
            headers=headers,
        )
        if (answer.status_code, answer.json().get("code")) != (401, "not_authenticated"):
            wrong.append(f"{method} {route.path}: {answer.status_code} {answer.json().get('code')}")
    assert not wrong, "\n".join(wrong)


async def test_every_admin_route_refuses_a_token_with_no_role_and_every_admin_write_an_auditors(
    service: Service, manager: FakeAllocationManager
) -> None:
    """The actor's scopes name every admin operation, and grant none."""
    scopes = "admin.keys admin.allocations admin.costs admin.read admin.tenants clearinghouse_admin"
    stored, calls = await everything_stored(service.engine), list(manager.calls)
    routes = admin_routes(service.app)
    assert all(any(path.startswith(prefix) for _, path, _ in routes) for prefix in ADMIN_PATHS)
    wrong: list[str] = []
    for method, path, route in routes:
        callers = {"an actor": service.token("default", sub="alice", scope=scopes)}
        if method in WRITES:
            callers["an auditor"] = service.token("default", "auditor")
        for who, headers in callers.items():
            answer = await service.client.request(
                method, path_of(route, "x"), json=body_for(route), params=query_for(route), headers=headers
            )
            if answer.status_code != 403:
                wrong.append(f"{method} {path} as {who}: {answer.status_code}, expected 403")
    assert not wrong, "\n".join(wrong)
    assert await everything_stored(service.engine) == stored and manager.calls == calls


async def test_a_tenant_admin_by_token_reaches_nothing_of_another_tenant(
    service: Service, manager: FakeAllocationManager
) -> None:
    """Every route that names a tenant or a job, and each work route that takes a tenant in its query or
    its body, asked by the admin of ``other`` about ``default``: refused or missing, and nothing is
    written or asked of the payment provider."""
    admin = service.token("other", "tenant_admin")
    stored, calls = await everything_stored(service.engine), list(manager.calls)
    named = [(method, route) for method, route in operations(service.app) if "{tenant_id}" in route.path]
    of_a_job = [(method, route) for method, route in operations(service.app) if "{job_id}" in route.path]
    assert len(named) >= 15 and len(of_a_job) >= 3
    wrong: list[str] = []
    for routes, expected in ((named, 403), (of_a_job, 404)):
        for method, route in routes:
            path = path_of(route, service.jobs["default"])
            answer = await service.client.request(
                method, path, json=body_for(route), params=query_for(route), headers=admin
            )
            if answer.status_code != expected:
                wrong.append(f"{method} {route.path}: {answer.status_code}, expected {expected}")
    issue = {"kind": "actor", "actor_id": "mallory", "tenant_id": "default", "operation_ref": "m"}
    for method, path, body in (
        ("GET", "/v1/costs/reconciliation?tenant_id=default", None),
        ("POST", "/v1/keys", issue),
        ("POST", "/v1/keys", issue | {"tenant_id": "other", "kind": "tenant_admin"}),
        ("POST", "/v1/keys", issue | {"tenant_id": "other", "kind": "clearinghouse_admin"}),
        ("POST", "/v1/costs/sync", None),  # it reads every tenant's usage
        ("GET", "/v1/clearinghouse/tenants", None),  # every tenant's grant
    ):
        answer = await service.client.request(method, path, json=body, headers=admin)
        if answer.status_code != 403:
            wrong.append(f"{method} {path} {body}: {answer.status_code}, expected 403")
    assert not wrong, "\n".join(wrong)
    assert await everything_stored(service.engine) == stored and manager.calls == calls


@pytest.mark.parametrize("role", ["tenant_admin", "auditor"])
async def test_a_tenant_kind_by_token_reads_its_own_tenant(service: Service, role: str) -> None:
    for tenant in TENANTS:
        headers = service.token(tenant, role)
        me = (await service.client.get("/v1/me", headers=headers)).json()
        assert (me["kind"], me["tenant_id"], me["permissions"]) == (role, tenant, [])
        listed = (await service.client.get("/v1/jobs", headers=headers)).json()
        assert service.jobs[tenant] in str(listed)
        assert not [job for other, job in service.jobs.items() if other != tenant and job in str(listed)]
        job = await service.client.get(f"/v1/jobs/{service.jobs[tenant]}", headers=headers)
        assert job.status_code == 200  # alice's, whom it is not
        actors = (await service.client.get("/v1/clearinghouse/actors", headers=headers)).json()
        assert [(actor["tenant_id"], actor["actor_id"]) for actor in actors] == [(tenant, "alice")]
        grant = await service.client.get("/v1/clearinghouse/grant", headers=headers)
        assert (grant.status_code, grant.json()["tenant_id"]) == (200, tenant)


async def test_a_tenant_admin_by_token_allots_in_its_own_tenant(
    service: Service, manager: FakeAllocationManager
) -> None:
    body = {"amount": {"amount": "1", "currency": "USD"}, "operation_ref": "carol"}
    path = "/v1/clearinghouse/actors/carol/allocation"
    allotted = await service.client.post(path, json=body, headers=service.token("other", "tenant_admin"))
    assert (allotted.status_code, allotted.json()["tenant_id"]) == (201, "other")
    assert manager.allocations[allotted.json()["allocation_id"]].grant_id == "other"
    assert await service.engine.store.get_actor("default", "carol") is None


async def test_a_clearinghouse_admin_by_token_reads_every_tenant(service: Service) -> None:
    admin = service.token("default", "clearinghouse_admin")
    for tenant in TENANTS:
        answer = await service.client.get(f"/v1/clearinghouse/tenants/{tenant}/actors", headers=admin)
        assert [actor["tenant_id"] for actor in answer.json()] == [tenant]
        assert (
            await service.client.get(f"/v1/jobs/{service.jobs[tenant]}", headers=admin)
        ).status_code == 200
