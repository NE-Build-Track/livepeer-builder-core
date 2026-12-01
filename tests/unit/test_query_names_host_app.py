"""The engine's routes on an app an embedding application built (#158, #205 review).

``mount_work_routes`` and the clearinghouse's mount functions add the engine's routes to any FastAPI app.
The app is the application's: it may have a route class of its own and dependencies of its own, and it
may call a mount function with the app by keyword. The engine's routes refuse a query name they do not
declare there as on the app ``create_app`` answers, and what the application set up still holds.

``tests/unit/test_unknown_query_names.py`` says what the refusal answers.
"""

import importlib
import inspect
import pkgutil
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.routing import APIRoute

import livepeer_builder.http
from livepeer_builder.http.query_names import EngineRoute
from livepeer_builder.http.work import mount_work_routes
from tests.conftest import EngineFactory
from tests.unit.role_engines import served
from tests.unit.test_query_name_check import scans_counted


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")


def refused_names(answer: httpx.Response) -> list[str]:
    """The query names a 422 refuses as unknown."""
    assert answer.status_code == 422, answer.text
    return [entry["loc"][1] for entry in answer.json()["detail"] if entry["type"] == "extra_forbidden"]


# -- the application's own route class ------------------------------------------------------------------


async def test_the_applications_route_class_still_handles_the_engines_routes(
    make_engine: EngineFactory, monkeypatch: Any
) -> None:
    """An application sets ``route_class`` to audit every request in ``get_route_handler``. The engine's
    routes were made plain ``EngineRoute``s, so the audit never saw them. They are both: the engine's
    check, and the application's handler around the route."""
    audited: list[str] = []

    class AuditRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            inner = super().get_route_handler()

            async def handler(request: Request) -> Response:
                audited.append(f"{request.url.path}?{request.url.query}")
                return await inner(request)

            return handler

    app = FastAPI()
    app.router.route_class = AuditRoute
    mount_work_routes(app, await make_engine())

    @app.get("/host")
    async def host(request: Request) -> dict[str, str]:
        return dict(request.query_params)

    assert app.router.route_class is AuditRoute  # and the app's class is what it was
    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    engines = [route for route in routes if route.path.startswith("/v1/")]
    assert len(engines) >= 18 and len(routes) == len(engines) + 1
    assert all(isinstance(route, EngineRoute) and isinstance(route, AuditRoute) for route in engines)
    assert len({type(route) for route in engines}) == 1  # one class, whichever function added the route
    assert [type(route) for route in routes if route.path == "/host"] == [AuditRoute]
    scans = scans_counted(monkeypatch)
    async with client_of(app) as client:
        assert (await client.get("/v1/offerings?app=example/echo")).status_code == 200
        assert refused_names(await client.get("/v1/offerings?nope=1&other=2")) == ["nope", "other"]
        assert (await client.get("/host?nope=1")).json() == {"nope": "1"}
    assert audited == ["/v1/offerings?app=example/echo", "/v1/offerings?nope=1&other=2", "/host?nope=1"]
    assert scans == []  # and the query is still read once, through the application's handler


# -- the app by keyword ---------------------------------------------------------------------------------


def marked() -> dict[str, Callable[..., None]]:
    """Every function of ``livepeer_builder.http`` that ``@engine_routes`` marks, by its name: each is
    a wrapped function of its module whose first parameter is the app."""
    found: dict[str, Callable[..., None]] = {}
    for module in pkgutil.iter_modules(livepeer_builder.http.__path__, "livepeer_builder.http."):
        for name, member in vars(importlib.import_module(module.name)).items():
            if not (inspect.isfunction(member) and hasattr(member, "__wrapped__")):
                continue
            if member.__module__ == module.name and next(iter(inspect.signature(member).parameters)) == "app":
                found[name] = member
    return found


MARKED = marked()


def test_every_marked_function_is_asked_by_keyword() -> None:
    assert set(MARKED) == {
        "mount_work_routes",
        "add_job_handle_routes",
        "mount_clearinghouse_admin_routes",
        "mount_runner_list_routes",
        "mount_tenant_routes",
        "mount_named_tenant_routes",
        "_health_routes",
    }


@pytest.mark.parametrize("name", sorted(MARKED))
async def test_a_mount_function_takes_the_app_by_keyword_as_by_position(
    make_engine: EngineFactory, name: str
) -> None:
    """``mount_work_routes(app=app, engine=engine)`` was a ``TypeError``: the mark made ``app``
    positional-only, which the function it marks never was. A marked function is called as it is
    written, and its signature is its own."""
    mount, engine = MARKED[name], await make_engine()
    assert list(inspect.signature(mount).parameters)[:2] == ["app", "engine"]
    assert inspect.signature(mount).parameters["app"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    more = (
        {"deliver_allocation_keys": False}
        if "deliver_allocation_keys" in inspect.signature(mount).parameters
        else {}
    )
    by_position, by_keyword, mixed = FastAPI(), FastAPI(), FastAPI()
    mount(by_position, engine, **more)
    mount(app=by_keyword, engine=engine, **more)
    mount(mixed, engine=engine, **more)
    assert set(served(by_keyword)) == set(served(mixed)) == set(served(by_position))
    for app in (by_position, by_keyword, mixed):
        assert all(isinstance(route, EngineRoute) for route in served(app).values())
        assert app.router.route_class is APIRoute  # and a route the app adds next is its own
    if name != "mount_runner_list_routes":  # which adds none where the engine holds no runner list
        assert served(by_keyword)


async def test_a_mount_function_called_without_an_app_is_the_type_error_of_the_function_itself(
    make_engine: EngineFactory,
) -> None:
    engine = await make_engine()
    with pytest.raises(TypeError, match="missing a required argument: 'app'"):
        mount_work_routes(engine=engine)  # type: ignore[call-arg]
    app = FastAPI()
    with pytest.raises(TypeError, match="unexpected keyword argument 'nope'"):
        mount_work_routes(app, engine, nope=1)  # type: ignore[call-arg]
    assert served(app) == {} and app.router.route_class is APIRoute  # refused before a route is added
