"""#158: every route the engine registers refuses a query name it does not declare, read from the route
table of every role.

The routes come from ``app.routes``, for each role (``LPB_ROLE``), each listener of the role, and with
engine API keys on and off, so a route added later is asked without editing this test. Each is called
with one unknown name, by each kind of caller: it answers 422 with that name to a caller it takes, and
401 or 403 to one it does not, and never anything else. Called with every name its published schema
declares beside the unknown one, the 422 names the unknown one alone. Nothing is stored and no provider
or runner is called.

What is in ``app.routes`` and is no route of the engine's is FastAPI's own: the schema and the docs
pages, which answer as before (tests/unit/test_unknown_query_names.py).
"""

import re
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import ActorContext
from livepeer_builder.http import create_app
from livepeer_builder.http.listeners import ListenerName
from livepeer_builder.http.query_names import FORWARDED_QUERY_PATHS, ForwardedQueryRoute
from livepeer_builder.testing import FakeAllocationManager, ScriptedStreamTransport
from tests.conftest import EngineFactory
from tests.unit.role_engines import ROLES, Role, in_role, served
from tests.unit.test_admin_route_sweep import everything_stored
from tests.unit.test_listeners import KindFromHeader

UNKNOWN = "no_such_name"
REFUSED = {
    "type": "extra_forbidden",
    "loc": ["query", UNKNOWN],
    "msg": "Extra inputs are not permitted",
    "input": "1",
}
FASTAPI_OWN = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}  # not the engine's routes
KINDS = ("clearinghouse_admin", "tenant_admin", "auditor", "actor")
# A clearinghouse has two listeners, never one (http/listeners.py).
LISTENERS: dict[Role, tuple[ListenerName, ...]] = {
    "both": ("only", "public", "private"),
    "work": ("only", "public", "private"),
    "clearinghouse": ("public", "private"),
}
CASES = [(role, listener, keys) for role in ROLES for listener in LISTENERS[role] for keys in (True, False)]
# The fewest routes each app has today, with engine API keys off: fewer means the sweep missed some.
AT_LEAST = {
    ("both", "only"): 42, ("both", "public"): 28, ("both", "private"): 33,
    ("work", "only"): 18, ("work", "public"): 18, ("work", "private"): 18,
    ("clearinghouse", "public"): 12, ("clearinghouse", "private"): 17,
}  # fmt: skip
KEY_ROUTES = 5  # and this many more in each set of key routes the app has, with keys on
WITH_NAMES: dict[Role, int] = {"both": 11, "work": 9, "clearinghouse": 2}  # routes that declare a query name


async def callers(engine: BuilderEngine, keys: bool) -> dict[str, dict[str, str]]:
    """The headers of a caller of each kind, and of one with no credential."""
    if not keys:
        return {"nobody": {}, **{kind: {"x-kind": kind} for kind in KINDS}}
    assert engine.keys is not None
    operator = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
    held = {"nobody": {}}
    for kind in KINDS:
        issued = await engine.keys.issue(operator, kind=kind, actor_id=f"a-{kind}", operation_ref=f"s-{kind}")
        held[kind] = {"Authorization": f"Bearer {issued.token}"}
    return held


def filled(path: str) -> str:
    """The path with an id in each place: a job's is a UUID, and any other is stored text."""
    ids = ("job_id", "session_id")  # a job's and a session's are UUIDs, and any other is stored text
    return re.sub(r"\{(\w+)(:\w+)?\}", lambda name: str(uuid4()) if name.group(1) in ids else "default", path)


def declared(app: FastAPI, method: str, path: str) -> list[str]:
    """The query names the published schema declares for the route."""
    operation = app.openapi()["paths"].get(path, {}).get(method.lower(), {})
    return [param["name"] for param in operation.get("parameters", []) if param["in"] == "query"]


def unknown_names(answer: httpx.Response) -> list[Any]:
    """The entries of a 422 for query names the route does not know."""
    return [e for e in answer.json()["detail"] if e["loc"][0] == "query" and e["type"] == "extra_forbidden"]


@pytest.mark.parametrize(("role", "listener", "keys"), CASES)
async def test_every_route_refuses_a_query_name_it_does_not_declare(
    make_engine: EngineFactory,
    manager: FakeAllocationManager,
    transport: ScriptedStreamTransport,
    role: Role,
    listener: ListenerName,
    keys: bool,
) -> None:
    off = {} if keys else {"supply": EngineSupply(api_keys=None, authenticators=(KindFromHeader(),))}
    engine = await in_role(make_engine, role, **off)
    app = create_app(engine, manage_lifecycle=False, listener=listener)
    held = await callers(engine, keys)
    stored_before, calls_before = await everything_stored(engine), list(manager.calls)

    visited: set[tuple[str, str]] = set()
    with_names = 0
    wrong: list[str] = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        for route in app.routes:
            if isinstance(route, APIWebSocketRoute) and route.path in FORWARDED_QUERY_PATHS:
                continue  # the relay forwards the runner's query too: tests/unit/test_session_routes.py
            if not isinstance(route, APIRoute):
                assert getattr(route, "path", None) in FASTAPI_OWN, (
                    f"{route!r} is no APIRoute and none of FastAPI's own pages: say here whether it "
                    "refuses a query name it does not declare, and test that it does"
                )
                continue
            forwarded = isinstance(route, ForwardedQueryRoute) and route.path in FORWARDED_QUERY_PATHS
            for method in sorted(route.methods):
                visited.add((method, route.path))
                if forwarded:  # the session proxy forwards the runner's query: no name is refused
                    answers = {
                        kind: await client.request(
                            method, filled(route.path), params={UNKNOWN: "1"}, headers=h
                        )
                        for kind, h in held.items()
                    }
                    statuses = {kind: answer.status_code for kind, answer in answers.items()}
                    # nobody is answered: no credential, not the session's actor, no such session, or a
                    # transport here with no session support (501); tests/unit/test_session_routes.py
                    # sends a runner's query through an open one
                    if not set(statuses.values()) <= {401, 403, 404, 501}:
                        wrong.append(f"{method} {route.path}?{UNKNOWN}: {statuses}")
                    continue
                names = declared(app, method, route.path)
                assert UNKNOWN not in names
                with_names += bool(names)
                queries = [{UNKNOWN: "1"}, *([{**dict.fromkeys(names, "1"), UNKNOWN: "1"}] if names else [])]
                for query in queries:
                    answers = {
                        kind: await client.request(method, filled(route.path), params=query, headers=headers)
                        for kind, headers in held.items()
                    }
                    statuses = {kind: answer.status_code for kind, answer in answers.items()}
                    refused = [answer for answer in answers.values() if answer.status_code == 422]
                    if (
                        not refused  # some caller gets past the credential checks, and is refused for the name
                        or not set(statuses.values()) <= {401, 403, 422}  # and nobody is answered
                        or any(unknown_names(answer) != [REFUSED] for answer in refused)
                    ):
                        wrong.append(f"{method} {route.path}?{'&'.join(query)}: {statuses}")
    assert not wrong, (
        "These routes did not answer 422 naming the one query name they do not declare. Every route the "
        "engine registers is added inside a function marked @engine_routes "
        "(src/livepeer_builder/http/query_names.py), which refuses such a name:\n" + "\n".join(wrong)
    )
    assert visited == set(served(app))  # every route the app registers was asked
    key_sets = [prefix for prefix in ("/v1/keys", "/v1/clearinghouse/keys", "/v1/clearinghouse/tenants/{tenant_id}/keys")
                if ("GET", prefix) in visited]  # fmt: skip
    assert bool(key_sets) == keys
    assert len(visited) >= AT_LEAST[role, listener] + KEY_ROUTES * len(key_sets), sorted(visited)
    assert {("GET", "/livez"), ("GET", "/readyz")} <= visited
    assert with_names >= WITH_NAMES[role]  # the routes that declare a query name
    assert await everything_stored(engine) == stored_before  # nothing was stored
    assert manager.calls == calls_before and transport.calls == []  # and no provider or runner was called
