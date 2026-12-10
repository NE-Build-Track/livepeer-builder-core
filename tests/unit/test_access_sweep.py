"""ISS-29: the access rules hold on every operation, read from the route table (it extends ISS-23's sweep).

For each operation the engine serves in its ``both`` role, every route of both halves: no credential is
401 with the chain's challenge, and a credential that holds no permission is 403, before any lookup,
provider call or write. The public routes (health and the catalog, D51) answer anybody. Every route that
names a job answers 404 to an actor whose job it is not (D44). The routes come from ``app.routes``, so an
operation added later is swept without editing this test; one whose body has no sample fails here and
says so.

``test_admin_route_sweep.py`` holds the admin rules: an actor key on an admin route, an auditor's write,
another tenant's admin.
"""

import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.contracts.access import AuthRequest
from livepeer_builder.http import create_app
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.testing import ScriptedTransport
from tests.conftest import EngineFactory, allot
from tests.unit.test_admin_route_sweep import SAMPLE_BODIES

PUBLIC = {("GET", "/readyz"), ("GET", "/v1/offerings")}
# Any authenticated caller, whatever it may do (ISS-29): it says who is asking.
ANY_CALLER = {("GET", "/v1/me")}
CHALLENGE = 'Sweep realm="livepeer-builder"'
QUERY = {
    "app": "example/echo",
    "tenant_id": "default",
}  # a sample of each query parameter a route requires, by name
NOBODY, ALICE, BOB = "nobody", "alice", "bob"
JOBS = frozenset({"discover", "jobs.run", "jobs.read", "costs.read", "events.read"})
BODIES: dict[str, dict[str, Any]] = SAMPLE_BODIES | {
    "JobRequest": {"app": "example/echo"},
    "UsageBody": {"quantities": {"seconds": 1}},
    "SessionRequest": {"app": "example/live", "operation_ref": "sweep"},
}


class SweepAuthenticator:
    """``Sweep <actor>`` names the actor: ``nobody`` holds no permission, ``alice`` and ``bob`` run jobs."""

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        scheme, _, actor = (request.headers.get("authorization") or "").partition(" ")
        if scheme != "Sweep":
            return None
        permissions = frozenset() if actor == NOBODY else JOBS
        return ActorContext(actor_id=actor, permissions=permissions)

    def challenge(self) -> str:
        return CHALLENGE


def operations(app: FastAPI) -> list[tuple[str, APIRoute]]:
    return [
        (method, route)
        for route in app.routes
        if isinstance(route, APIRoute) and route.include_in_schema
        for method in sorted(route.methods)
    ]


def body_for(route: APIRoute) -> dict[str, Any] | None:
    params = route.dependant.body_params
    if not params:
        return None
    name = params[0].field_info.annotation.__name__  # type: ignore[union-attr]
    assert name in BODIES, f"add a sample {name} to BODIES for {route.path}"
    return BODIES[name]


def query_for(route: APIRoute) -> dict[str, str]:
    required = [param.alias for param in route.dependant.query_params if param.field_info.is_required()]
    missing = [name for name in required if name not in QUERY]
    assert not missing, f"add a sample of {missing} to QUERY for {route.path}"
    return {name: QUERY[name] for name in required}


def path_of(route: APIRoute, job_id: str) -> str:
    """The route's path with an id that parses: the job's for ``{job_id}``, a name for any other."""
    ids = ("job_id", "session_id")  # a session's id is its job's (ISS-27)
    return re.sub(r"\{(\w+)(?::path)?\}", lambda name: job_id if name[1] in ids else "sweep", route.path)


@pytest.fixture
async def swept(
    make_engine: EngineFactory, transport: ScriptedTransport
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient, str, str | None]]:
    """The engine's app over the sweep's authenticator, and a job of alice's."""
    engine: BuilderEngine = await make_engine(supply=EngineSupply(authenticators=(SweepAuthenticator(),)))
    alice = ActorContext(actor_id=ALICE, permissions=JOBS)
    await allot(engine, alice)
    transport.steps = [ScriptedTransport.ok()]
    job = (await engine.jobs.run(alice, JobRequest(app="example/echo"))).job
    app = create_app(engine, manage_lifecycle=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
        yield app, client, str(job.id), engine.authenticator.challenge()


async def test_no_credential_is_401_with_the_challenge_on_every_operation_but_the_public_ones(
    swept: tuple[FastAPI, httpx.AsyncClient, str, str | None],
) -> None:
    app, client, job_id, challenge = swept
    assert challenge is not None and CHALLENGE in challenge  # the chain announces each of its schemes
    wrong: list[str] = []
    for method, route in operations(app):
        answer = await client.request(
            method, path_of(route, job_id), json=body_for(route), params=query_for(route)
        )
        if (method, route.path) in PUBLIC:
            if answer.status_code >= 400:
                wrong.append(f"{method} {route.path}: {answer.status_code}, a public route")
        elif (answer.status_code, answer.headers.get("www-authenticate")) != (401, challenge):
            wrong.append(f"{method} {route.path}: {answer.status_code}")
    assert not wrong


async def test_a_credential_with_no_permission_is_403_on_every_operation_but_the_open_ones(
    swept: tuple[FastAPI, httpx.AsyncClient, str, str | None],
) -> None:
    app, client, job_id, _ = swept
    headers = {"Authorization": f"Sweep {NOBODY}"}
    wrong = []
    for method, route in operations(app):
        if (method, route.path) in PUBLIC:
            continue
        answer = await client.request(
            method, path_of(route, job_id), json=body_for(route), params=query_for(route), headers=headers
        )
        if (method, route.path) in ANY_CALLER:
            if answer.status_code != 200:
                wrong.append(f"{method} {route.path}: {answer.status_code}, any caller's")
        elif (answer.status_code, answer.json().get("code")) != (403, "access_denied"):
            wrong.append(f"{method} {route.path}: {answer.status_code} {answer.json().get('code')}")
    assert not wrong


async def test_every_route_that_names_a_job_is_404_to_an_actor_whose_job_it_is_not(
    swept: tuple[FastAPI, httpx.AsyncClient, str, str | None],
) -> None:
    app, client, job_id, _ = swept
    headers = {"Authorization": f"Sweep {BOB}"}
    named = [(method, route) for method, route in operations(app) if "{job_id}" in route.path]
    assert named
    wrong = []
    for method, route in named:
        answer = await client.request(
            method, path_of(route, job_id), json=body_for(route), params=query_for(route), headers=headers
        )
        if (answer.status_code, answer.json().get("code")) != (404, "not_found"):
            wrong.append(f"{method} {route.path}: {answer.status_code} {answer.json().get('code')}")
    assert not wrong
    ours = await client.get(f"/v1/jobs/{job_id}", headers={"Authorization": f"Sweep {ALICE}"})
    assert ours.status_code == 200  # the job is there, and alice's
