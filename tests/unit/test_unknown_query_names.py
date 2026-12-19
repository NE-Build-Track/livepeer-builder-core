"""A query name a route does not declare is a 422, before the route does anything (#158).

Until now a route ignored a query name it did not know. ``GET /v1/keys?application_id=acme`` answered a
clearinghouse admin every tenant's keys, and ``GET .../actors?provisioned=false`` the allotted actors
too: a client that still sent an old name, or misspelled one, was answered as if it had not sent it. A
request body already refused a field it did not know (#163 review); a query now does the same, on every
route the engine registers, with the same answer.

The refusal is FastAPI's own 422 for a name a query does not allow: one entry for each unknown name,
``extra_forbidden`` at ``["query", name]``, as an unknown body field is ``extra_forbidden`` at
``["body", name]``. It is reported with everything else the request got wrong, as a body's is. A request
with no credential is 401 and one a route's own rule refuses is 403, before its query is read, as before
its body is read.

``tests/unit/test_query_name_sweep.py`` asks every route of every role.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request

from livepeer_builder import BuilderEngine
from livepeer_builder.contracts import ActorContext
from livepeer_builder.http import create_app
from livepeer_builder.http.app import shared_app
from livepeer_builder.http.clearinghouse import mount_clearinghouse_routes
from livepeer_builder.http.work import mount_work_routes
from livepeer_builder.testing import ScriptedStreamTransport, ScriptedTransport, StreamScript
from tests.conftest import EngineFactory, allot

NAMED = "/v1/clearinghouse/tenants/default"  # the tenant a clearinghouse admin names
OWN = "/v1/clearinghouse"  # the tenant of the credential
JOB = {"app": "example/echo", "path": "/echo"}


def unknown(name: str, sent: object, where: str = "query") -> dict[str, Any]:
    """The entry of a 422 for a name the route does not know."""
    return {
        "type": "extra_forbidden",
        "loc": [where, name],
        "msg": "Extra inputs are not permitted",
        "input": sent,
    }


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")


@dataclass
class Desk:
    """An engine behind its REST app, with a key of each kind for the tenant ``default``. Alice has an
    allocation, so the actor list has a row to answer."""

    client: httpx.AsyncClient
    engine: BuilderEngine
    app: FastAPI
    admin: dict[str, str]  # a clearinghouse admin
    tenant_admin: dict[str, str]
    alice: dict[str, str]  # an actor


async def keys_for(engine: BuilderEngine) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """A clearinghouse admin's, a tenant admin's and an actor's Authorization header."""
    assert engine.keys is not None
    operator = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
    admin = await engine.keys.bootstrap_admin()
    desk = await engine.keys.issue(operator, kind="tenant_admin", actor_id="desk", operation_ref="q-desk")
    alice = await engine.keys.issue(operator, kind="actor", actor_id="alice", operation_ref="q-alice")
    return bearer(admin.token), bearer(desk.token), bearer(alice.token)


def bearer(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def desk(make_engine: EngineFactory) -> AsyncIterator[Desk]:
    engine = await make_engine()
    await allot(engine, ActorContext(actor_id="alice"))
    admin, tenant_admin, alice = await keys_for(engine)
    app = create_app(engine, manage_lifecycle=False)
    async with client_of(app) as client:
        yield Desk(client, engine, app, admin, tenant_admin, alice)


def recorded(monkeypatch: pytest.MonkeyPatch, asked: list[str], holder: object, name: str) -> None:
    """Record each call of ``holder.name`` in ``asked``, and make the call."""
    inner: Callable[..., Awaitable[Any]] = getattr(holder, name)

    async def recording(*args: Any, **kwargs: Any) -> Any:
        asked.append(name)
        return await inner(*args, **kwargs)

    monkeypatch.setattr(holder, name, recording)


# -- the two cases the review named ---------------------------------------------------------------------


async def test_the_key_list_refuses_application_id_and_reads_no_key(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It answered a clearinghouse admin every tenant's keys, 200, as if the name were not there."""
    asked: list[str] = []
    recorded(monkeypatch, asked, desk.engine.keys, "list_keys")
    recorded(monkeypatch, asked, desk.engine.store, "list_access_keys")
    refused = await desk.client.get("/v1/keys", params={"application_id": "acme"}, headers=desk.admin)
    assert refused.status_code == 422, refused.text
    assert refused.json()["errors"] == [unknown("application_id", "acme")]
    assert asked == []  # the list was never computed: neither the service nor the store was asked
    listed = await desk.client.get("/v1/keys", params={"tenant_id": "default"}, headers=desk.admin)
    assert listed.status_code == 200 and len(listed.json()) == 3
    assert asked == ["list_keys", "list_access_keys"]  # the name the route declares still narrows it


@pytest.mark.parametrize("form", ["the tenant a clearinghouse admin names", "a tenant's own"])
@pytest.mark.parametrize(("name", "sent"), [("provisioned", "false"), ("application_id", "acme")])
async def test_the_actor_list_refuses_an_old_name_and_lists_no_actor(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, form: str, name: str, sent: str
) -> None:
    """``?provisioned=false`` answered the allotted actors too, 200. Both forms of the route refuse it."""
    path, caller = (NAMED, desk.admin) if "names" in form else (OWN, desk.tenant_admin)
    asked: list[str] = []
    recorded(monkeypatch, asked, desk.engine.payments, "list_actors")
    recorded(monkeypatch, asked, desk.engine.store, "list_actors")
    refused = await desk.client.get(path + "/actors", params={name: sent}, headers=caller)
    assert refused.status_code == 422, refused.text
    assert refused.json()["errors"] == [unknown(name, sent)]
    assert asked == []  # no actor was listed
    listed = await desk.client.get(path + "/actors", params={"allotted": "true"}, headers=caller)
    assert [row["actor_id"] for row in listed.json()] == ["alice"]
    assert asked[0] == "list_actors"  # what replaced ``provisioned`` still narrows the list


# -- the body of the 422 --------------------------------------------------------------------------------


async def test_each_unknown_name_is_one_entry_and_a_name_sent_twice_is_one(desk: Desk) -> None:
    """In the order the names were first sent. A name sent twice is one entry, with every value sent."""
    refused = await desk.client.get("/v1/keys?zeta=1&alpha=&zeta=3&tenant_id=default", headers=desk.admin)
    assert refused.status_code == 422, refused.text
    assert refused.headers["content-type"] == "application/problem+json"
    assert refused.json()["errors"] == [unknown("zeta", ["1", "3"]), unknown("alpha", "")]


async def test_an_unknown_name_is_reported_with_everything_else_the_request_got_wrong(desk: Desk) -> None:
    """As an unknown body field is: one 422 says all of it, the unknown query names first."""
    listed = await desk.client.get("/v1/jobs?limit=0&nope=1", headers=desk.alice)
    assert listed.status_code == 422, listed.text
    assert [(entry["type"], entry["loc"]) for entry in listed.json()["errors"]] == [
        ("extra_forbidden", ["query", "nope"]),
        ("greater_than_equal", ["query", "limit"]),
    ]
    body = {"actor_id": "m", "tenant_id": "default", "operation_ref": "q-1", "application_id": "acme"}
    issued = await desk.client.post("/v1/keys?application_id=acme", json=body, headers=desk.admin)
    assert issued.status_code == 422, issued.text
    assert issued.json()["errors"] == [
        unknown("application_id", "acme"),
        unknown("application_id", "acme", "body"),
    ]
    assert len(await desk.engine.store.list_access_keys(None)) == 3  # and no key was issued


# -- the order against the credential -------------------------------------------------------------------


async def test_a_credential_is_asked_for_before_the_query_is_read_as_before_the_body_is(desk: Desk) -> None:
    """What an unknown body field answers, an unknown query name answers: 401 with no credential or a
    bad one, 403 where the route itself refuses the kind of credential, and 422 for a credential the
    route takes, an actor's included, whose refusal is the service's and comes after the request is
    read."""
    body = {"actor_id": "m", "tenant_id": "default", "operation_ref": "q-2"}
    bad = {"Authorization": "Bearer lpk_no-such-key"}
    for caller, expected in (({}, 401), (bad, 401), (desk.alice, 422), (desk.admin, 422)):
        in_body = await desk.client.post("/v1/keys", json={**body, "nope": 1}, headers=caller)
        in_query = await desk.client.post("/v1/keys?nope=1", json=body, headers=caller)
        listed = await desk.client.get("/v1/keys?nope=1", headers=caller)
        assert (in_body.status_code, in_query.status_code, listed.status_code) == (expected,) * 3, caller
    challenged = await desk.client.get("/v1/keys?nope=1")
    assert challenged.headers["www-authenticate"].startswith("Bearer")
    assert challenged.json()["detail"] == "a credential is required"
    # a route's own rule about the kind of credential: a tenant's own routes refuse a clearinghouse
    # admin, and the paths that name a tenant refuse a tenant admin
    key = {"actor_id": "m", "operation_ref": "q-3"}
    for path, caller in ((OWN, desk.admin), (NAMED, desk.tenant_admin)):
        in_body = await desk.client.post(path + "/keys", json={**key, "nope": 1}, headers=caller)
        in_query = await desk.client.post(path + "/keys?nope=1", json=key, headers=caller)
        listed = await desk.client.get(path + "/actors?nope=1", headers=caller)
        assert (in_body.status_code, in_query.status_code, listed.status_code) == (403, 403, 403), path
    assert len(await desk.engine.store.list_access_keys(None)) == 3  # no key was issued by any of them


async def test_a_json_body_that_cannot_be_decoded_is_answered_alone_before_a_credential_is_asked_for(
    desk: Desk,
) -> None:
    """The order above is for a body that can be decoded. FastAPI decodes a JSON body before it asks any
    dependency, so one that is no JSON is a 422 of its own: before the 401, whatever the credential, and
    without the unknown query name. It was so before #158, and an unknown body field was never in it."""
    as_json = {"Content-Type": "application/json"}
    bad = {"Authorization": "Bearer lpk_no-such-key"}
    for caller in ({}, bad, desk.alice, desk.admin):
        cut = await desk.client.post("/v1/jobs?nope=1", content=b'{"app": ', headers={**as_json, **caller})
        assert cut.status_code == 422, cut.text
        assert [(entry["type"], entry["loc"][0]) for entry in cut.json()["errors"]] == [
            ("json_invalid", "body")
        ]
    # the same request with a body that decodes is in the order: the credential, then one 422 with all of it
    wrong = {**JOB, "nope": 1}
    assert (await desk.client.post("/v1/jobs?nope=1", json=wrong)).status_code == 401
    assert (await desk.client.post("/v1/jobs?nope=1", json=wrong, headers=bad)).status_code == 401
    told = await desk.client.post("/v1/jobs?nope=1", json=wrong, headers=desk.alice)
    assert [entry["loc"] for entry in told.json()["errors"]] == [["query", "nope"], ["body", "nope"]]
    # and a body that is not sent as JSON is not decoded, so the credential is asked for first
    plain = await desk.client.post(
        "/v1/jobs?nope=1", content=b'{"app": ', headers={"Content-Type": "text/plain"}
    )
    assert plain.status_code == 401
    assert (await desk.client.get("/v1/jobs", headers=desk.alice)).json() == []  # no job started


async def test_a_listener_refuses_a_credential_it_does_not_take_before_the_query_is_read(desk: Desk) -> None:
    async with client_of(create_app(desk.engine, manage_lifecycle=False, listener="public")) as public:
        assert (await public.get("/v1/keys?nope=1", headers=desk.admin)).status_code == 403
        assert (await public.get("/v1/keys?nope=1", headers=desk.alice)).status_code == 422
    async with client_of(create_app(desk.engine, manage_lifecycle=False, listener="private")) as private:
        assert (await private.get("/v1/keys?nope=1", headers=desk.alice)).status_code == 403
        assert (await private.get("/v1/keys?nope=1", headers=desk.admin)).status_code == 422


# -- the names a route declares -------------------------------------------------------------------------


async def test_every_name_a_route_declares_is_read_as_before(
    desk: Desk, transport: ScriptedTransport
) -> None:
    """The aliases too: ``app`` is the query name of the catalog and the runner list."""
    get = desk.client.get
    assert [o["app"] for o in (await get("/v1/offerings", params={"app": "example/echo"})).json()] == [
        "example/echo"
    ]
    assert (await get("/v1/offerings", params={"app": "other/app"})).json() == []
    runners = await get("/v1/runners", params={"app": "example/echo"}, headers=desk.alice)
    assert runners.status_code == 200 and len(runners.json()) == 1
    transport.steps = [ScriptedTransport.ok(b'{"echo": "hi"}')]
    ran = await desk.client.post("/v1/jobs", params={"stream": "false"}, json=JOB, headers=desk.alice)
    assert ran.status_code == 200 and ran.json() == {"echo": "hi"}
    window = {"start": "2026-01-01T00:00:00Z", "end": "2027-01-01T00:00:00Z"}
    answers = {
        "jobs": await get(
            "/v1/jobs", params={"limit": "1", "before": "2030-01-01T00:00:00Z"}, headers=desk.alice
        ),
        "projections": await get("/v1/costs/projections", params={"limit": "1"}, headers=desk.alice),
        "summary": await get("/v1/costs/summary", params={**window, "actor_id": "alice"}, headers=desk.admin),
        "reconciliation": await get(
            "/v1/costs/reconciliation",
            params={"tenant_id": "default", "actor_id": "alice"},
            headers=desk.admin,
        ),
        "allowance": await get("/v1/allowance", params={"actor_id": "alice"}, headers=desk.admin),
        "keys": await get("/v1/keys", params={"tenant_id": "default"}, headers=desk.admin),
    }
    for prefix, caller in ((NAMED, desk.admin), (OWN, desk.tenant_admin)):
        actors = {"status": "active", "allotted": "true", "limit": "5"}
        answers[prefix + "/actors"] = await get(prefix + "/actors", params=actors, headers=caller)
        answers[prefix + "/usage"] = await get(prefix + "/usage", params={"limit": "5"}, headers=caller)
    assert {name: answer.status_code for name, answer in answers.items()} == dict.fromkeys(answers, 200)
    assert [job["actor_id"] for job in answers["jobs"].json()] == ["alice"]
    assert [row["actor_id"] for row in answers[NAMED + "/actors"].json()] == ["alice"]
    # an earlier allocation the actor never had is looked for and not found: the name was read
    earlier = {"tenant_id": "default", "actor_id": "alice", "allocation_id": "no-such-allocation"}
    assert (await get("/v1/costs/reconciliation", params=earlier, headers=desk.admin)).status_code == 404
    # a cursor is the provider's to judge, and the events feed reads all three of its names (ISS-46)
    page = await get(NAMED + "/usage", params={"cursor": "", "limit": "1"}, headers=desk.admin)
    assert page.status_code == 200
    events = await get("/v1/events", params={"after": "0", "limit": "1"}, headers=desk.admin)
    assert events.status_code == 200
    named = {"after": "0", "limit": "1", "epoch": events.json()["epoch"]}
    assert (await get("/v1/events", params=named, headers=desk.admin)).json() == events.json()
    other = await get("/v1/events", params={**named, "epoch": "another"}, headers=desk.admin)
    assert other.status_code == 410


async def test_a_streamed_job_is_asked_for_by_its_declared_name_and_refused_with_an_unknown_one(
    make_engine: EngineFactory, transport: ScriptedStreamTransport
) -> None:
    engine = await make_engine()
    await allot(engine, ActorContext(actor_id="alice"))
    _, _, alice = await keys_for(engine)
    async with client_of(create_app(engine, manage_lifecycle=False)) as client:
        refused = await client.post("/v1/jobs?stream=true&nope=1", json=JOB, headers=alice)
        assert refused.status_code == 422, refused.text
        assert refused.json()["errors"] == [unknown("nope", "1")]
        assert transport.calls == [] and (await client.get("/v1/jobs", headers=alice)).json() == []
        transport.opens = [StreamScript(events=[b"data: hi\n\n"])]
        streamed = await client.post("/v1/jobs?stream=true", json=JOB, headers=alice)
        assert streamed.status_code == 200 and streamed.content == b"data: hi\n\n"
        assert len(transport.calls) == 1 and transport.opens == []


async def test_the_request_limit_is_still_asked_first(make_engine: EngineFactory) -> None:
    """A body over the limit is 413 before a credential or a query is read, as it was."""
    engine = await make_engine()
    async with client_of(create_app(engine, manage_lifecycle=False, max_request_bytes=64)) as client:
        large = await client.post("/v1/jobs?nope=1", json={"app": "example/echo", "payload": "x" * 64})
        assert large.status_code == 413 and large.json()["code"] == "request_too_large"
        assert (await client.post("/v1/jobs?nope=1", json={"app": "example/echo"})).status_code == 401


# -- health, FastAPI's own pages, and what an application adds ------------------------------------------


async def test_health_refuses_an_unknown_name_and_fastapis_own_pages_answer_as_before(desk: Desk) -> None:
    """Health is the engine's and declares no query name. The schema and the docs pages are FastAPI's:
    its sign-in redirect page reads a query of its own, and none of them is the engine's to refuse."""
    for path in ("/livez", "/readyz"):
        assert (await desk.client.get(path)).status_code == 200
        refused = await desk.client.get(path, params={"verbose": "1"})
        assert refused.status_code == 422 and refused.json()["errors"] == [unknown("verbose", "1")]
    for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
        assert (await desk.client.get(path, params={"code": "1", "state": "2"})).status_code == 200, path


async def test_a_route_an_application_adds_reads_its_query_as_it_did(desk: Desk) -> None:
    """An embedding application adds routes to the app ``create_app`` answers (``extend``). They are not
    the engine's: one that reads its query freely still does, and one that declares its names still
    ignores another, as FastAPI does by default."""
    app = desk.app

    @app.get("/v1/corp/search")
    async def search(request: Request) -> dict[str, str]:
        return dict(request.query_params)

    @app.get("/corp/echo")
    async def echo(word: str = "") -> dict[str, str]:
        return {"word": word}

    router = APIRouter()

    @router.get("/corp/routed")
    async def routed(request: Request) -> list[str]:
        return sorted(request.query_params)

    app.include_router(router)
    anything = {"q": "cats", "application_id": "acme"}
    assert (await desk.client.get("/v1/corp/search", params=anything)).json() == anything
    assert (await desk.client.get("/corp/echo", params={"word": "hi", "nope": "1"})).json() == {"word": "hi"}
    assert (await desk.client.get("/corp/routed", params=anything)).json() == ["application_id", "q"]
    # and the engine's own routes beside them refuse as they do
    assert (await desk.client.get("/v1/keys?nope=1", headers=desk.admin)).status_code == 422


async def test_an_app_mounted_under_a_prefix_refuses_the_same(desk: Desk) -> None:
    outer = FastAPI()
    outer.mount("/engine", desk.app)
    async with client_of(outer) as client:
        assert (await client.get("/engine/v1/keys", headers=desk.admin)).status_code == 200
        refused = await client.get("/engine/v1/keys?application_id=acme", headers=desk.admin)
        assert refused.status_code == 422 and refused.json()["errors"] == [unknown("application_id", "acme")]


async def test_each_set_of_routes_mounted_by_itself_refuses_the_same(desk: Desk) -> None:
    """A caller that mounts a set itself, on an app ``shared_app`` built or on its own, gets the engine's
    routes as ``create_app`` mounts them. A route it adds beside them is its own."""
    engine = desk.engine
    work = shared_app(engine, manage_lifecycle=False)
    mount_work_routes(work, engine)
    clearinghouse = FastAPI()  # an app of the caller's own: no health route, FastAPI's own 422
    mount_clearinghouse_routes(clearinghouse, engine, deliver_allocation_keys=False)

    @work.get("/corp/search")
    @clearinghouse.get("/corp/search")
    async def search(request: Request) -> dict[str, str]:
        return dict(request.query_params)

    async with client_of(work) as client:
        assert (await client.get("/v1/keys?nope=1", headers=desk.admin)).status_code == 422
        assert (await client.get("/livez?nope=1")).status_code == 422
        assert (await client.get("/corp/search?nope=1")).json() == {"nope": "1"}
    async with client_of(clearinghouse) as client:
        refused = await client.get(NAMED + "/actors?provisioned=false", headers=desk.admin)
        # the application's own app answers FastAPI's 422, as it would without the engine's routes
        assert refused.status_code == 422 and refused.json()["detail"] == [unknown("provisioned", "false")]
        assert (await client.get("/corp/search?nope=1")).json() == {"nope": "1"}
