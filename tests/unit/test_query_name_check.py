"""The check behind a refused query name: what it costs and how it is declared (#158, #205 review).

A route of the engine refuses a query name it does not declare, before it asks for a credential's
permission and on the routes that ask for none. So what the check costs is paid for any request: it
reads a query once however many names it holds, it is no parameter of any published operation, and it
never waits for a worker thread.

``tests/unit/test_unknown_query_names.py`` says what the refusal answers.
"""

import functools
import inspect
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

import httpx
import pytest
from fastapi import FastAPI, Query, Request, Response
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import ImmutableMultiDict, QueryParams

from livepeer_builder.http import create_app
from livepeer_builder.http.query_names import EngineRoute, engine_routes
from tests.conftest import EngineFactory
from tests.unit.role_engines import ROLES, in_role


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")


async def engine_apps(make_engine: EngineFactory) -> list[FastAPI]:
    """The app of each role, and of each listener of a clearinghouse."""
    apps = []
    for role in ROLES:
        engine = await in_role(make_engine, role)
        for listener in ("public", "private") if role == "clearinghouse" else ("only",):
            apps.append(create_app(engine, manage_lifecycle=False, listener=listener))  # type: ignore[arg-type]
    return apps


def check_of(route: EngineRoute) -> Dependant:
    """The dependency an ``EngineRoute`` adds to its route: the one whose only parameter is ``_``."""
    [check] = [d for d in route.dependant.dependencies if [f.name for f in d.query_params] == ["_"]]
    return check


def scans_counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every call of Starlette's ``getlist``, which walks the whole query to find one name's values."""
    scans: list[str] = []
    scan = ImmutableMultiDict.getlist

    def counted(self: ImmutableMultiDict[Any, Any], key: Any) -> list[Any]:
        scans.append(key)
        return scan(self, key)

    monkeypatch.setattr(ImmutableMultiDict, "getlist", counted)
    return scans


@pytest.mark.parametrize("path", ["/livez", "/v1/offerings", "/v1/keys"])
async def test_a_query_is_read_once_however_many_names_it_holds(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """FastAPI asks a query for the values of each distinct name a query parameter model is sent, and
    Starlette walks the whole query for each: n unknown names were n walks of n, on a route that asks
    for no credential and before the 401 of one that does (16,000 names: 4.9 s). Counted, not timed."""
    engine = await make_engine()
    assert engine.keys is not None
    admin = {"Authorization": f"Bearer {(await engine.keys.bootstrap_admin()).token}"}
    scans = scans_counted(monkeypatch)
    async with client_of(create_app(engine, manage_lifecycle=False)) as client:
        for count in (50, 400):
            names = [f"n{index}" for index in range(count)]
            refused = await client.get(f"{path}?{'&'.join(names)}", headers=admin)
            assert refused.status_code == 422, refused.text
            assert [entry["loc"] for entry in refused.json()["errors"]] == [["query", name] for name in names]
            assert scans == [], f"{len(scans)} walks of a query of {count} names"


async def test_the_entries_are_fastapis_own_for_the_same_query(make_engine: EngineFactory) -> None:
    """Reading the query once changes no answer. On the locked FastAPI the entries, their order and
    what a name sent twice is answered are those of a plain FastAPI route whose query parameter model
    forbids every name. (FastAPI before 0.123.2 answers such a route the last value of a repeated name;
    the engine answers them all there too, as the next test says.)"""

    class Nothing(BaseModel):
        model_config = ConfigDict(extra="forbid")

    plain = FastAPI()

    @plain.get("/livez")
    async def livez(_: Annotated[Nothing, Query()]) -> dict[str, str]:
        return {}

    query = "zeta=1&alpha=&zeta=3&beta=x&alpha=2&gamma&zeta=1&%C3%A9=%00"
    async with client_of(create_app(await make_engine(), manage_lifecycle=False)) as client:
        engine_answer = await client.get(f"/livez?{query}")
    async with client_of(plain) as client:
        fastapi_answer = await client.get(f"/livez?{query}")
    assert engine_answer.status_code == fastapi_answer.status_code == 422
    assert (
        engine_answer.json()["errors"] == fastapi_answer.json()["detail"]
    )  # the problem lists FastAPI's own entries
    named = [entry["loc"][1] for entry in engine_answer.json()["errors"]]
    assert named == ["zeta", "alpha", "beta", "gamma", "é"]  # each once, in the order first sent


async def test_a_name_sent_twice_is_answered_with_every_value_whatever_fastapi_collects() -> None:
    """The contract says a name sent twice is one entry whose ``input`` is the list of its values.
    FastAPI 0.115 to 0.123.1 hand a query parameter model the last value alone, so the engine answered
    ``"3"`` there and ``["1", "3"]`` on the lock. The check takes the values from the query itself and
    not from what FastAPI collected. Here FastAPI is handed a query that answers the last value alone,
    as those versions read it, through a request an application's route class put in place."""

    class LastValueOnly(QueryParams):
        def getlist(self, key: Any) -> list[str]:
            return [self[key]] if key in self else []

    class LastValueRequest(Request):
        @functools.cached_property
        def query_params(self) -> QueryParams:
            return LastValueOnly(self.scope["query_string"])

    class LastValueRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            inner = super().get_route_handler()

            async def handler(request: Request) -> Response:
                return await inner(LastValueRequest(request.scope, request.receive))

            return handler

    @engine_routes
    def mount(app: FastAPI) -> None:
        @app.get("/items")
        async def items(limit: int = 1) -> dict[str, int]:
            return {"limit": limit}

    app = FastAPI()
    app.router.route_class = LastValueRoute
    mount(app)
    async with client_of(app) as client:
        refused = await client.get("/items?zeta=1&alpha=&zeta=3&limit=2&limit=5&beta=x&zeta=1")
    assert refused.status_code == 422, refused.text
    assert [(entry["loc"], entry["input"]) for entry in refused.json()["detail"]] == [
        (["query", "zeta"], ["1", "3", "1"]),
        (["query", "alpha"], ""),
        (["query", "beta"], "x"),
    ]


async def test_a_declared_name_sent_twice_is_read_with_every_value_in_order() -> None:
    @engine_routes
    def mount(app: FastAPI) -> None:
        @app.get("/tagged")
        async def tagged(tag: Annotated[list[str], Query()], limit: int = 1) -> dict[str, Any]:
            return {"tag": tag, "limit": limit}

    app = FastAPI()
    mount(app)
    async with client_of(app) as client:
        read = await client.get("/tagged?tag=b&limit=2&tag=a&tag=b")
        assert read.json() == {"tag": ["b", "a", "b"], "limit": 2}
        refused = await client.get("/tagged?tag=b&nope=1&tag=a")
        assert [entry["loc"] for entry in refused.json()["detail"]] == [["query", "nope"]]


async def test_the_check_is_no_parameter_of_any_published_operation(make_engine: EngineFactory) -> None:
    """The check reads the query through a parameter of its own, ``_``. FastAPI 0.115 to 0.156 published
    it as a required query parameter of every operation that declares another one, so a generated
    client was told to send a name the route refuses. It is declared hidden from the schema, which
    every version reads; the locked version publishes no parameter for a model with no field."""
    checked = 0
    for app in await engine_apps(make_engine):
        for route in app.routes:
            if isinstance(route, EngineRoute) and not route.passes_query:  # the session proxy has no check
                checked += 1
                [own] = check_of(route).query_params
                assert own.field_info.include_in_schema is False, f"{sorted(route.methods)} {route.path}"
        published = [
            (method, path, parameter["name"])
            for path, item in app.openapi()["paths"].items()
            for method, operation in item.items()
            for parameter in operation.get("parameters", [])
        ]
        assert len(published) >= 3  # the operations that declare a parameter were read
        assert [found for found in published if found[2] == "_"] == []
    assert checked >= 100  # the routes of the three roles today; fewer means the walk missed some


async def test_the_check_never_waits_for_a_worker_thread(make_engine: EngineFactory) -> None:
    """FastAPI runs a dependency that is a plain function on the worker pool, and an ``async`` one on
    the event loop. The check has nothing to do when it runs, so it is ``async``: ``/livez`` and
    ``/readyz`` answer while every worker thread is held by something slow."""
    checked = 0
    for app in await engine_apps(make_engine):
        for route in app.routes:
            if isinstance(route, EngineRoute) and not route.passes_query:  # the session proxy has no check
                checked += 1
                assert inspect.iscoroutinefunction(check_of(route).call), (
                    f"{sorted(route.methods)} {route.path}"
                )
    assert checked >= 100
