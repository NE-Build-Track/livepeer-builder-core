"""A request is read by the names it sends, or refused (#163 review).

After the rename, the key route (``POST /v1/keys`` since #164) ignored a field it did not know and put a key in the
tenant ``default`` when the body named none: a client still sending ``application_id: "acme"`` got a key
for another tenant, with a 201. So every request body refuses a field it does not know, and no body or
query parameter puts a request in a tenant the request did not name. A ``tenant_id`` filter that is
absent narrows nothing; it never stands for a tenant.

A query ignored a name it did not know the same way: ``GET /v1/keys?application_id=acme`` answered every
tenant's keys (#158). So every route the engine registers refuses a query name it does not declare, in
every role (tests/unit/test_query_name_sweep.py calls each).
"""

from collections.abc import Iterator
from typing import Any

from fastapi.routing import APIRoute
from pydantic import BaseModel
from pydantic_core import PydanticUndefined

from livepeer_builder.http import create_app
from tests.conftest import EngineFactory
from tests.structure.test_route_params import parameters
from tests.unit.role_engines import ROLES, in_role

TENANT = "tenant_id"


def routes(app: Any) -> Iterator[APIRoute]:
    yield from (route for route in app.routes if isinstance(route, APIRoute))


def body_model(route: APIRoute) -> type[BaseModel] | None:
    model = route.body_field.field_info.annotation if route.body_field is not None else None
    return model if isinstance(model, type) and issubclass(model, BaseModel) else None


def defaults_a_tenant(default: object) -> bool:
    return default is not PydanticUndefined and default is not None


async def test_every_request_body_refuses_a_field_it_does_not_know(make_engine: EngineFactory) -> None:
    engine = await make_engine()  # API keys and the grant desk on, so every route exists
    lenient: list[str] = []
    checked = 0
    for route in routes(create_app(engine, manage_lifecycle=False)):
        model = body_model(route)
        if model is None:
            continue
        checked += 1
        if model.model_config.get("extra") != "forbid":
            lenient.append(f"{sorted(route.methods)} {route.path}: {model.__name__}")
    assert checked >= 10  # the bodies today; fewer means the walk missed some
    assert not lenient, (
        "These bodies ignore a field they do not know, so a client that still sends an old name, or "
        "misspells one, is answered as if it had not sent it. Give each model_config "
        'ConfigDict(extra="forbid") (livepeer_builder/http/bodies.py):\n' + "\n".join(lenient)
    )


async def test_no_request_is_put_in_a_tenant_it_did_not_name(make_engine: EngineFactory) -> None:
    engine = await make_engine()
    defaulted: list[str] = []
    for route in routes(create_app(engine, manage_lifecycle=False)):
        where = f"{sorted(route.methods)} {route.path}"
        for kind, field in parameters(route.dependant):
            if field.alias == TENANT and defaults_a_tenant(field.field_info.default):
                defaulted.append(f"{where}: {kind} parameter {TENANT} = {field.field_info.default!r}")
        model = body_model(route)
        held = model.model_fields.get(TENANT) if model is not None else None
        if held is not None and defaults_a_tenant(held.default):
            defaulted.append(f"{where}: body field {TENANT} = {held.default!r}")
    assert not defaulted, (
        "These requests are put in a tenant when they name none, so a client that sends the tenant under "
        "an old name lands in another one. Make tenant_id required, or None for a filter that narrows "
        "nothing:\n" + "\n".join(defaulted)
    )


async def test_every_route_the_engine_registers_refuses_a_query_name_it_does_not_declare(
    make_engine: EngineFactory,
) -> None:
    from livepeer_builder.http.query_names import FORWARDED_QUERY_PATHS, EngineRoute, ForwardedQueryRoute

    lenient: list[str] = []
    checked = 0
    for role in ROLES:
        engine = await in_role(make_engine, role)
        for listener in ("public", "private") if role == "clearinghouse" else ("only",):
            app = create_app(engine, manage_lifecycle=False, listener=listener)  # type: ignore[arg-type]
            published = app.openapi()["paths"]
            for route in routes(app):
                checked += 1
                where = f"{sorted(route.methods)} {route.path} ({role}, {listener})"
                if isinstance(route, ForwardedQueryRoute) and route.path in FORWARDED_QUERY_PATHS:
                    if route.dependant.query_params:  # the runner's query only: the engine reads none
                        lenient.append(f"{where}: a forwarded query that the engine also reads")
                    continue  # the session proxy: its query is the runner's (ISS-27, pending Mike)
                if not isinstance(route, EngineRoute):
                    lenient.append(where)
                    continue
                for method in route.methods:  # the names it takes are the names its schema publishes
                    operation = published.get(route.path, {}).get(method.lower(), {})
                    names = {p["name"] for p in operation.get("parameters", []) if p["in"] == "query"}
                    if route.query_names != names:
                        lenient.append(
                            f"{where}: takes {sorted(route.query_names)}, publishes {sorted(names)}"
                        )
    assert checked >= 100  # the routes of the three roles today; fewer means the walk missed some
    assert not lenient, (
        "These routes ignore a query name they do not declare, so a client that still sends an old name, "
        "or misspells one, is answered as if it had not sent it. Mark the function that adds each to the "
        "app with @engine_routes (livepeer_builder/http/query_names.py), as mount_work_routes is:\n"
        + "\n".join(lenient)
    )
