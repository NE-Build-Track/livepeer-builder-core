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
from typing import Annotated, Any

import httpx
import pytest
from fastapi import Depends, FastAPI, Query, Request, Response, Security
from fastapi.routing import APIRoute
from fastapi.security import APIKeyQuery
from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field

import livepeer_builder.http
from livepeer_builder.http import query_names
from livepeer_builder.http.query_names import FORWARDED_QUERY_PATHS, EngineRoute, ForwardedQueryRoute
from livepeer_builder.http.work import mount_work_routes
from tests.conftest import EngineFactory
from tests.unit.role_engines import served
from tests.unit.test_query_name_check import scans_counted


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")


def published(app: FastAPI, path: str = "/v1/offerings") -> set[str]:
    """The query names the app's schema publishes for ``GET path``."""
    parameters = app.openapi()["paths"][path]["get"].get("parameters", [])
    return {parameter["name"] for parameter in parameters if parameter["in"] == "query"}


def taken(app: FastAPI, path: str = "/v1/offerings") -> frozenset[str]:
    """The query names the engine's route at ``GET path`` takes."""
    route = served(app)["GET", path]
    assert isinstance(route, EngineRoute)
    return route.query_names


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
    forwarding = [route for route in engines if route.path in FORWARDED_QUERY_PATHS]  # the session proxy
    assert forwarding and all(isinstance(route, ForwardedQueryRoute) for route in forwarding)
    # one class, whichever function added the route, and one more for the proxy's
    assert len({type(route) for route in engines if route not in forwarding}) == 1
    assert len({type(route) for route in forwarding}) == 1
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


# -- the application's own dependencies -----------------------------------------------------------------


class Filters(BaseModel):
    region: str | None = None
    top: int | None = Field(None, alias="max-items")
    zone: str | None = Field(None, validation_alias=AliasChoices("zone", "az"))


class Paging(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    page_size: int | None = Field(None, alias="pageSize")


async def filters(asked: Annotated[Filters, Query()]) -> None: ...


async def paging(asked: Annotated[Paging | None, Query()] = None) -> None: ...


async def test_the_fields_of_an_applications_query_model_are_names_the_engines_routes_take(
    make_engine: EngineFactory,
) -> None:
    """An application's dependency may read its query through a model (``Annotated[Filters, Query()]``).
    The check read the parameter's own name and not the model's fields, so every name the schema
    published for it was refused. A field is taken under each name FastAPI reads it by."""
    app = FastAPI(dependencies=[Depends(filters), Depends(paging)])
    mount_work_routes(app, await make_engine())
    assert published(app) == {"app", "region", "max-items", "zone", "pageSize"}
    assert taken(app) == published(app) | {"az", "page_size"}  # and the other names a field is read by
    assert not {"asked", "top"} & taken(app)  # not the parameter's name, nor a field's behind its alias
    async with client_of(app) as client:
        for query in ("region=eu&max-items=2&zone=a&pageSize=5", "az=b&page_size=5", "app=example/echo"):
            assert (await client.get(f"/v1/offerings?{query}")).status_code == 200, query
        assert refused_names(await client.get("/v1/offerings?region=eu&nope=1&top=2")) == ["nope", "top"]
        wrong = await client.get("/v1/offerings?max-items=many&nope=1")  # the model's own refusal beside it
        assert sorted((entry["type"], entry["loc"]) for entry in wrong.json()["detail"]) == [
            ("extra_forbidden", ["query", "nope"]),
            ("int_parsing", ["query", "max-items"]),
        ]


async def aliased(trace_id: Annotated[str, Query(validation_alias="x-trace")]) -> None: ...


async def test_a_parameter_of_an_applications_dependency_is_taken_under_the_name_fastapi_reads_it_by(
    make_engine: EngineFactory,
) -> None:
    """A parameter with a validation alias is read under it, and published under it, by the locked
    FastAPI. Whatever name the schema publishes for the parameter is the name the route takes."""
    app = FastAPI(dependencies=[Depends(aliased)])
    mount_work_routes(app, await make_engine())
    assert taken(app) == published(app) == {"app", "x-trace"}
    async with client_of(app) as client:
        assert (await client.get("/v1/offerings?x-trace=t")).status_code == 200
        assert refused_names(await client.get("/v1/offerings?x-trace=t&trace_id=t")) == ["trace_id"]


async def either(
    trace_id: Annotated[str, Query(validation_alias=AliasChoices("x-trace", "trace"))],
) -> None: ...


async def test_a_parameter_read_by_any_of_several_names_is_taken_under_each_and_not_under_its_own(
    make_engine: EngineFactory,
) -> None:
    """A parameter whose validation alias is a choice of names is read by each of them and published
    under the first. Its own name does not fill it, so it is no name of the route (#205 review)."""
    app = FastAPI(dependencies=[Depends(either)])
    mount_work_routes(app, await make_engine())
    assert published(app) == {"app", "x-trace"}
    assert taken(app) == {"app", "x-trace", "trace"}
    async with client_of(app) as client:
        assert (await client.get("/v1/offerings?x-trace=t")).status_code == 200
        assert (await client.get("/v1/offerings?trace=t")).status_code == 200
        assert "trace_id" in refused_names(await client.get("/v1/offerings?x-trace=t&trace_id=t"))


async def by_a_path_too(
    trace_id: Annotated[str, Query(validation_alias=AliasChoices(AliasPath("a", "b"), "trace"))],
) -> None: ...


async def test_a_parameter_whose_choices_are_not_all_names_is_taken_under_its_own_name(
    make_engine: EngineFactory,
) -> None:
    """FastAPI reads a choice of names only when every choice is a name. One with a path among them is
    read, and published, under the parameter's own name, and the string choice does not fill it
    (#205 review)."""
    app = FastAPI(dependencies=[Depends(by_a_path_too)])
    mount_work_routes(app, await make_engine())
    assert taken(app) == published(app) == {"app", "trace_id"}
    async with client_of(app) as client:
        assert (await client.get("/v1/offerings?trace_id=t")).status_code == 200
        assert "trace" in refused_names(await client.get("/v1/offerings?trace_id=t&trace=t"))


async def test_a_fastapi_that_does_not_read_a_choice_of_names_has_the_parameter_under_its_own(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FastAPI before 0.156.3 reads and publishes a parameter with a choice of names under its own name
    (run by hand on 0.115.14, 0.156.1 and 0.156.2). The engine takes the name the installed FastAPI reads, so on
    those it is the parameter's own. The locked FastAPI reads the choices: this pins the other branch."""
    monkeypatch.setattr(query_names, "_READS_CHOICES", False)
    app = FastAPI(dependencies=[Depends(either)])
    mount_work_routes(app, await make_engine())
    assert taken(app) == {"app", "trace_id"}


@pytest.mark.parametrize(
    ("version", "reads"),
    [
        ("0.115.14", False),
        ("0.156.2", False),  # run by hand: published and filled as the parameter's own name
        ("0.156.3", True),  # run by hand: the first release that reads the choices
        ("0.156.8", True),
        ("0.157.0", True),
        ("0.163.1", True),
        ("1.0.0", True),
        ("0.156.3.dev1", True),
        ("0.156", False),
    ],
)
def test_the_release_that_first_reads_a_choice_of_names_is_told_by_its_whole_version(
    version: str, reads: bool
) -> None:
    """FastAPI 0.156.3 is the first release that reads a query parameter by a choice of names. The
    patch number counts: 0.156.2 does not read one, and taking it for 0.157 refused the names 0.156.3
    to 0.156.8 read (#205 review)."""
    assert query_names.reads_choices(version) is reads


async def test_the_name_of_an_applications_api_key_in_the_query_is_one_the_engines_routes_take(
    make_engine: EngineFactory,
) -> None:
    """``APIKeyQuery`` reads its key from the request itself, under the name the scheme was given, and
    declares no query parameter. It is a name of the route all the same: the schema tells a client to
    send it."""
    app = FastAPI(dependencies=[Security(APIKeyQuery(name="api_key"))])
    mount_work_routes(app, await make_engine())
    schemes = app.openapi()["components"]["securitySchemes"]
    keys = [scheme for scheme in schemes.values() if scheme["type"] == "apiKey"]
    assert [(scheme["in"], scheme["name"]) for scheme in keys] == [("query", "api_key")]
    assert taken(app) == {"app", "api_key"}
    async with client_of(app) as client:
        assert (await client.get("/v1/offerings?api_key=k")).status_code == 200
        assert (await client.get("/v1/offerings")).status_code in (401, 403)  # the scheme's own refusal
        assert refused_names(await client.get("/v1/offerings?api_key=k&nope=1")) == ["nope"]


# -- where the application declares a dependency ---------------------------------------------------------


async def trace(trace_id: Annotated[str, Query()]) -> None: ...


async def test_a_dependency_declared_on_the_app_before_the_mount_is_read(make_engine: EngineFactory) -> None:
    """The supported way to give every route of an app a query input: declare the dependency on the app
    itself, before the engine's routes are added to it. Each route is built with it, so its name is one
    the route takes."""
    app = FastAPI(dependencies=[Depends(trace)])
    mount_work_routes(app, await make_engine())
    assert taken(app) == published(app) == {"app", "trace_id"}
    async with client_of(app) as client:
        assert (await client.get("/v1/offerings?trace_id=t")).status_code == 200
        assert refused_names(await client.get("/v1/offerings?trace_id=t&nope=1")) == ["nope"]
        missing = await client.get("/v1/offerings")
        assert [(entry["type"], entry["loc"]) for entry in missing.json()["detail"]] == [
            ("missing", ["query", "trace_id"])
        ]


async def test_limit_a_query_input_of_a_parent_routers_dependency_is_refused(
    make_engine: EngineFactory,
) -> None:
    """A stated limit, not a promise (docs/contracts/access.md, "Not the engine's routes"): the engine's
    routes are mounted on an app directly. Included under a parent router whose dependencies read a
    query, a route of the engine was built before that dependency was known: the schema publishes the
    dependency's name for it, and the route refuses the name, so no request to it is answered. This
    test pins what happens today, so that a change in it is noticed and the documents follow."""
    inner = FastAPI()
    mount_work_routes(inner, await make_engine())
    host = FastAPI()
    host.include_router(inner.router, dependencies=[Depends(trace)])
    assert published(host) == {"app", "trace_id"}  # a client is told to send it
    async with client_of(host) as client:
        assert refused_names(await client.get("/v1/offerings?trace_id=t")) == ["trace_id"]  # and is refused
        missing = await client.get("/v1/offerings")
        assert [(entry["type"], entry["loc"]) for entry in missing.json()["detail"]] == [
            ("missing", ["query", "trace_id"])
        ]
    # A parent router that reads no query changes nothing on the locked FastAPI. (One that builds each
    # route again on inclusion, 0.115 to 0.135 at least, answers each unknown name twice.)
    plain = FastAPI()
    plain.include_router(inner.router, prefix="/engine")
    async with client_of(plain) as client:
        assert (await client.get("/engine/v1/offerings?app=example/echo")).status_code == 200
        assert refused_names(await client.get("/engine/v1/offerings?nope=1")) == ["nope"]
