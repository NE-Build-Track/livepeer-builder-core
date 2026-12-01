"""The engine's routes on an app an embedding application built (#158, #205 review).

``mount_work_routes`` and the clearinghouse's mount functions add the engine's routes to any FastAPI app.
The app is the application's: it may have a route class of its own and dependencies of its own, and it
may call a mount function with the app by keyword. The engine's routes refuse a query name they do not
declare there as on the app ``create_app`` answers, and what the application set up still holds.

``tests/unit/test_unknown_query_names.py`` says what the refusal answers.
"""

from collections.abc import Callable, Coroutine
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.routing import APIRoute

from livepeer_builder.http.query_names import EngineRoute
from livepeer_builder.http.work import mount_work_routes
from tests.conftest import EngineFactory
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
