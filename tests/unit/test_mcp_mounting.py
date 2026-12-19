"""ISS-30 spike on M4: where the MCP endpoint is mounted, and who may call it.

MCP belongs to the work half of the engine (D73 as amended on 18 November 2026; the ISS-30 guide,
"Amended on 18 November 2026"). ``lpb serve`` therefore mounts it, when ``LPB_MCP=true``, on each
listener's app that serves the work routes, to the credentials that listener takes (#167), and on no app
of an engine in its ``clearinghouse`` role. It is off by default.

The endpoint is one mounted Starlette route. It is no ``APIRoute``, so it is no route of the REST
contract: the query name sweep (tests/unit/test_query_name_sweep.py) and the structure tests read
``APIRoute``s, and hold it apart as they hold FastAPI's own pages. The last test here says so for an app
that has it, and pins what it does with a query.

The apps are built by ``http.server._app``, which is what ``serve`` and ``build_app`` build each
listener's app with. A request is answered by the gate, before the SDK's session manager is needed:
401 without a credential, 403 for one the listener does not take, and 405 for a ``GET`` it accepted.
"""

import functools

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.applications import Starlette
from starlette.routing import Mount, Route

from livepeer_builder import BuilderEngine, EngineSettings, EngineSupply
from livepeer_builder.contracts import ActorContext, AuthRequest
from livepeer_builder.http import create_app
from livepeer_builder.http.listeners import ROUTE_GROUPS, ListenerName, serves_the_work_half
from livepeer_builder.http.mcp import mount_mcp
from livepeer_builder.http.query_names import EngineRoute
from livepeer_builder.http.server import _app
from livepeer_builder.http.work import mount_work_routes
from tests.conftest import EngineFactory
from tests.unit.role_engines import ROLES, Role, in_role, served
from tests.unit.test_listeners import KindFromHeader
from tests.unit.test_query_name_sweep import FASTAPI_OWN, KINDS, LISTENERS

MCP_ON = EngineSettings(mcp=True)
APPS = [(role, listener) for role in ROLES for listener in LISTENERS[role]]
MOUNTED = [(role, listener) for role, listener in APPS if role != "clearinghouse"]
ACCEPTED = 405  # the gate took the credential, and a GET is then refused: no stream is offered


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine")


async def by_kind(make_engine: EngineFactory, role: Role) -> BuilderEngine:
    """An engine in ``role`` whose callers say their credential's kind in a header, with engine keys off."""
    return await in_role(
        make_engine, role, supply=EngineSupply(api_keys=None, authenticators=(KindFromHeader(),))
    )


def test_mcp_is_off_by_default() -> None:
    assert EngineSettings().mcp is False
    assert EngineSettings.from_env({}).mcp is False
    on = EngineSettings.from_env(
        {"LPB_MCP": "true", "LPB_MCP_ALLOWED_ORIGINS": "http://a.example, http://b.example"}
    )
    assert (on.mcp, on.mcp_path, on.mcp_allowed_origins) == (
        True,
        "/mcp",
        ("http://a.example", "http://b.example"),
    )


@pytest.mark.parametrize(("role", "listener"), APPS)
async def test_without_lpb_mcp_no_listener_serves_it(
    make_engine: EngineFactory, role: Role, listener: ListenerName
) -> None:
    engine = await by_kind(make_engine, role)
    app = _app(engine, EngineSettings(), None, listener, manage_lifecycle=False)
    assert [route.path for route in app.routes] == [
        route.path for route in create_app(engine, manage_lifecycle=False, listener=listener).routes
    ]
    async with client_of(app) as client:
        for kind in KINDS:
            assert (await client.post("/mcp", json={}, headers={"x-kind": kind})).status_code == 404


@pytest.mark.parametrize(("role", "listener"), APPS)
async def test_mcp_is_mounted_where_the_work_routes_are_and_never_on_a_clearinghouse(
    make_engine: EngineFactory, role: Role, listener: ListenerName
) -> None:
    """The role decides, then the listener: the same table that serves the job routes. An engine in its
    ``clearinghouse`` role serves no MCP endpoint on either listener, with ``LPB_MCP=true`` and to any
    credential: 404, as for its job routes."""
    engine = await by_kind(make_engine, role)
    app = _app(engine, MCP_ON, None, listener, manage_lifecycle=False)
    has_job_routes = ("POST", "/v1/jobs") in served(app)
    assert serves_the_work_half(role, listener) == has_job_routes == (role != "clearinghouse")
    async with client_of(app) as client:
        nobody = await client.post("/mcp", json={})
        admin = await client.get("/mcp", headers={"x-kind": "clearinghouse_admin"})
    if role == "clearinghouse":
        assert (nobody.status_code, admin.status_code) == (404, 404)
        assert "/mcp" not in [getattr(route, "path", None) for route in app.routes]
    else:
        assert nobody.status_code == 401 and nobody.json()["code"] == "not_authenticated"
        assert admin.status_code in (ACCEPTED, 403)  # by the listener, below


async def test_an_embedder_passes_its_settings_to_the_mount(make_engine: EngineFactory) -> None:
    """``mount_mcp`` serves the settings it is given, here through ``Extend`` as ``serve`` and ``build_app``
    call it. It has no default: one would serve ``/mcp`` with no allowed origin whatever ``LPB_MCP_*`` the
    engine was started with (#236 review)."""
    engine = await by_kind(make_engine, "work")
    settings = EngineSettings(mcp_path="/agent")
    extend = functools.partial(mount_mcp, settings=settings)
    app = _app(engine, EngineSettings(), extend, "only", manage_lifecycle=False)
    async with client_of(app) as client:
        assert (await client.post("/agent", json={})).status_code == 401  # the gate: no credential
        assert (await client.post("/mcp", json={})).status_code == 404


async def test_an_app_serves_mcp_once(make_engine: EngineFactory) -> None:
    """With ``LPB_MCP=true`` the app already serves it, so an ``extend`` that mounts it again is refused
    when the app is built, not served by two session managers."""
    engine = await by_kind(make_engine, "work")
    extend = functools.partial(mount_mcp, settings=MCP_ON)
    with pytest.raises(RuntimeError, match="already serves /mcp"):
        _app(engine, MCP_ON, extend, "only", manage_lifecycle=False)


def test_the_rule_follows_the_work_halfs_group_in_the_listener_table() -> None:
    """``serves_the_work_half`` reads ``ROUTE_GROUPS``: MCP goes where the group of the job routes goes,
    so moving that group moves MCP with it."""
    (work,) = [group for group in ROUTE_GROUPS if group.mount is mount_work_routes]
    for role, listener in APPS:
        assert serves_the_work_half(role, listener) == (role != "clearinghouse" and work.served_by(listener))
    assert not serves_the_work_half("clearinghouse", "only")


@pytest.mark.parametrize(("role", "listener"), MOUNTED)
async def test_mcp_takes_the_credentials_its_listener_takes_as_a_work_route_does(
    make_engine: EngineFactory, role: Role, listener: ListenerName
) -> None:
    """#167: the public listener refuses a clearinghouse admin credential and the private one takes no
    other, with 403 and the words a REST route answers. One listener takes every kind."""
    engine = await by_kind(make_engine, role)
    app = _app(engine, MCP_ON, None, listener, manage_lifecycle=False)
    takes = {
        "only": set(KINDS),
        "public": set(KINDS) - {"clearinghouse_admin"},
        "private": {"clearinghouse_admin"},
    }[listener]
    async with client_of(app) as client:
        for kind in KINDS:
            over_mcp = await client.get("/mcp", headers={"x-kind": kind})
            over_rest = await client.get("/v1/jobs", headers={"x-kind": kind})
            assert over_mcp.status_code == (ACCEPTED if kind in takes else 403), kind
            if kind not in takes:  # the listener's refusal, in a REST route's words
                assert over_rest.status_code == 403 and "listener" in over_rest.json()["detail"]
                assert over_mcp.json() == {**over_rest.json(), "code": "access_denied"}


@pytest.mark.parametrize(("role", "listener"), MOUNTED)
async def test_the_mcp_endpoint_is_no_apiroute_and_no_route_of_the_rest_contract(
    make_engine: EngineFactory, role: Role, listener: ListenerName
) -> None:
    """With ``LPB_MCP=true`` the app has one route more, and it is not the engine's ``APIRoute``: a
    mounted Starlette route outside the published schema, held apart from the query name rule as
    FastAPI's own pages are. Every ``APIRoute`` is what it is without MCP, an ``EngineRoute`` the sweep
    asks. The endpoint reads no query: one sent to it changes no answer."""
    engine = await by_kind(make_engine, role)
    app = _app(engine, MCP_ON, None, listener, manage_lifecycle=False)
    without = create_app(engine, manage_lifecycle=False, listener=listener)

    others = [route for route in app.routes if not isinstance(route, APIRoute)]
    session_socket = "/v1/sessions/{session_id}/app/{path:path}"  # the session relay's WebSocket (ISS-27)
    assert {getattr(route, "path", None) for route in others} == FASTAPI_OWN | {
        MCP_ON.mcp_path,
        session_socket,
    }
    (endpoint,) = [route for route in others if getattr(route, "path", None) == MCP_ON.mcp_path]
    assert type(endpoint) is Route and endpoint.include_in_schema is False
    assert MCP_ON.mcp_path not in app.openapi()["paths"]
    assert app.openapi()["paths"].keys() == without.openapi()["paths"].keys()

    assert served(app).keys() == served(without).keys()  # the REST routes are the ones the sweep asks
    assert all(isinstance(route, EngineRoute) for route in served(app).values())

    kind = "clearinghouse_admin" if listener == "private" else "actor"
    async with client_of(app) as client:
        for headers, status in (({}, 401), ({"x-kind": kind}, ACCEPTED)):
            plain = await client.get("/mcp", headers=headers)
            queried = await client.get("/mcp", params={"no_such_name": "1"}, headers=headers)
            assert (plain.status_code, queried.status_code) == (status, status)
            assert queried.json() == plain.json()  # never the 422 of a route of the engine


class SeesThePath(KindFromHeader):
    """``KindFromHeader``, keeping the path each request was authenticated for."""

    def __init__(self) -> None:
        self.paths: list[str] = []

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        self.paths.append(request.path)
        return await super().authenticate(request)


async def test_an_app_mounted_under_a_prefix_authenticates_mcp_by_the_path_rest_uses(
    make_engine: EngineFactory,
) -> None:
    """An authenticator may decide by path. Mounted under a prefix, it sees the same kind of path for the
    MCP endpoint as for a REST route: the whole path, prefix included (Cursor, #236)."""
    seen = SeesThePath()
    engine = await in_role(make_engine, "work", supply=EngineSupply(api_keys=None, authenticators=(seen,)))
    outer = Starlette(
        routes=[Mount("/prefix", app=_app(engine, MCP_ON, None, "only", manage_lifecycle=False))]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=outer), base_url="http://engine"
    ) as client:
        await client.get("/prefix/v1/jobs", headers={"x-kind": "actor"})
        await client.get("/prefix/mcp", headers={"x-kind": "actor"})
    assert seen.paths == ["/prefix/v1/jobs", "/prefix/mcp"]
