"""ISS-35: who reaches a record of alice's, on every surface that names one: REST, the facade and MCP.

``test_access_sweep.py`` holds the two rules every operation has (no credential, no permission), and
``test_admin_route_sweep.py``, ``test_tenant_from_credential.py`` and ``test_jwt_role_sweep.py`` the admin
routes and the kinds of an admin, by key and by token. What was left is here: one table of the principals
that may ask about a job or a session, the same for each surface; the lists, which must show nobody
another's record; and the credentials that are none, under each ``LPB_AUTH``.

**A new route, facade member or tool fails here until it has a row**, so somebody decides who may use it.
"""

import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi.routing import APIRoute

from livepeer_builder import BuilderEngine, EngineSettings, EngineSupply, api
from livepeer_builder.contracts import (
    ActorContext,
    AllotRequest,
    JobRequest,
    Money,
    ProxiedRequest,
    SessionRequest,
    TopUpRequest,
)
from livepeer_builder.errors import AccessDenied, EngineError, NotFound
from livepeer_builder.http import create_app
from livepeer_builder.http.mcp import mount_mcp
from livepeer_builder.protocols import EventFeed, SessionManager
from livepeer_builder.testing import (
    FakeAllocationManager,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedTransport,
    make_engine,
    runner,
)
from tests.conftest import EngineFactory, allot
from tests.structure.test_rest_coverage import FACADES
from tests.unit.test_access_sweep import ANY_CALLER, JOBS, PUBLIC, body_for, operations, path_of, query_for
from tests.unit.test_jwt_service import IdentityProvider, jwt_settings
from tests.unit.test_jwt_service import idp as idp  # a fixture
from tests.unit.test_mcp import _call, body, serving

OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
APP, LIVE = "example/echo", "example/live"


def person(actor_id: str, tenant: str = "default", kind: str = "actor") -> ActorContext:
    permissions = JOBS if kind == "actor" else frozenset[str]()
    return ActorContext(actor_id=actor_id, tenant_id=tenant, credential_kind=kind, permissions=permissions)  # type: ignore[arg-type]


# The record is alice's, of the tenant ``default``.
PRINCIPALS = {
    "owner": person("alice"),
    "another actor": person("bob"),
    "her name in another tenant": person("alice", "other"),
    "auditor": person("aud", kind="auditor"),
    "another tenant's auditor": person("aud", "other", "auditor"),
    "tenant admin": person("boss", kind="tenant_admin"),
    "another tenant's admin": person("boss", "other", "tenant_admin"),
    "clearinghouse admin": person("root", kind="clearinghouse_admin"),
}
OUTSIDERS = (
    "another actor",
    "her name in another tenant",
    "another tenant's auditor",
    "another tenant's admin",
)
MISSING, REFUSED, REACHED = "missing", "refused", "reached"


def rule(auditor: str, admins: str = REACHED, foreign_auditor: str = MISSING) -> dict[str, str]:
    return {
        "owner": REACHED,
        "another actor": MISSING,  # as a job that does not exist (D44)
        "her name in another tenant": MISSING,
        "auditor": auditor,
        "another tenant's auditor": foreign_auditor,
        "tenant admin": admins,
        "another tenant's admin": MISSING,
        "clearinghouse admin": admins,
    }


READ = rule(auditor=REACHED)
WRITE = rule(auditor=REFUSED, foreign_auditor=REFUSED)  # an auditor writes nothing, whosever it is (D46)
RESULT = rule(auditor=MISSING, admins=MISSING)  # the answer is its owner's alone, whoever reads the job
USE = rule(
    auditor=REFUSED, admins=MISSING, foreign_auditor=REFUSED
)  # a session's traffic is its owner's alone


@dataclass
class Records:
    """An engine where alice holds a job and an open session, and ``alice`` of ``other`` a job of her own."""

    engine: BuilderEngine
    job: UUID
    session: UUID
    allocation: str
    key: str  # the id of an engine key of alice's, which an admin reads and she does not

    def named(self, template: str) -> UUID:
        return self.session if "session_id" in template else self.job

    @property
    def ids(self) -> tuple[str, ...]:
        return str(self.job), str(self.session), self.allocation, self.key


async def recorded(engine: BuilderEngine, transport: ScriptedReservations) -> Records:
    alice, namesake = PRINCIPALS["owner"], PRINCIPALS["her name in another tenant"]
    await allot(engine, alice, namesake, PRINCIPALS["another actor"])
    transport.steps = [ScriptedTransport.ok(manifest_ids=(name,)) for name in ("m-1", "m-2")]
    job = (await engine.jobs.run(alice, JobRequest(app=APP))).job
    await engine.jobs.run(namesake, JobRequest(app=APP))
    transport.reservations = [ScriptedReservation()]
    session = await engine.sessions.open(alice, SessionRequest(app=LIVE))
    allocation = await engine.payments.allocation_for("default", "alice")
    assert allocation is not None
    assert engine.keys is not None
    key = await engine.keys.issue(OPERATOR, kind="actor", actor_id="alice", operation_ref="key-of-hers")
    return Records(engine, job.id, session.id, allocation, key.key.key_id)


RUNNERS = (
    runner(app=APP),
    runner(app=LIVE, url="https://live.example/apps/live/session").model_copy(update={"mode": "persistent"}),
)


@pytest.fixture
async def records(make_engine: EngineFactory) -> Records:
    transport = ScriptedReservations()
    engine = await make_engine(RUNNERS, supply=EngineSupply(transport=transport))
    return await recorded(engine, transport)


async def keys_of(engine: BuilderEngine) -> dict[str, str]:
    """An engine key for each principal."""
    assert engine.keys is not None
    return {
        name: (
            await engine.keys.issue(
                OPERATOR, kind=who.credential_kind, actor_id=who.actor_id, tenant_id=who.tenant_id,
                permissions=sorted(who.permissions) or None, operation_ref=f"key-{place}",
            )
        ).token
        for place, (name, who) in enumerate(PRINCIPALS.items())
    }  # fmt: skip


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def disagreements(row: str, rule: dict[str, str], found: dict[str, str]) -> list[str]:
    return [f"{row} as {who}: {found[who]}, expected {rule[who]}" for who in rule if found[who] != rule[who]]


def in_order(rule: dict[str, str]) -> list[str]:
    """Those it refuses first: a principal that may, may also end what the others ask about."""
    return sorted(rule, key=lambda who: rule[who] == REACHED)


# -- REST ---------------------------------------------------------------------------------------------------

PROXY = "/v1/sessions/{session_id}/app/{path:path}"
# Every route that names a job or a session, with who reaches it. Closing the session is last.
ROUTES: dict[tuple[str, str], dict[str, str]] = {
    ("GET", "/v1/jobs/{job_id}"): READ,
    ("GET", "/v1/jobs/{job_id}/result"): RESULT,
    ("GET", "/v1/jobs/{job_id}/cost"): READ,
    ("POST", "/v1/jobs/{job_id}/usage"): WRITE,
    ("POST", "/v1/jobs/{job_id}/cancel"): WRITE,
    ("GET", "/v1/sessions/{session_id}"): READ,
    **{(method, PROXY): USE for method in ("GET", "POST", "PUT", "PATCH", "DELETE")},
    ("POST", "/v1/sessions/{session_id}/close"): WRITE,
}


def status_means(answer: httpx.Response) -> str:
    """Reached is any answer about the record itself: a result that was not kept (410), a job that ended
    already (409)."""
    return {404: MISSING, 403: REFUSED}.get(
        answer.status_code, REACHED if answer.status_code != 401 else "401"
    )


async def test_every_route_that_names_a_job_or_a_session_reaches_whom_its_row_says(records: Records) -> None:
    app = create_app(records.engine, manage_lifecycle=False)
    routes = {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute) and ("{job_id}" in route.path or "{session_id}" in route.path)
        for method in route.methods
    }
    assert routes.keys() == ROUTES.keys(), (
        "give each route a row in ROUTES, and drop the row of one that is gone"
    )
    tokens, wrong = await keys_of(records.engine), []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        for (method, path), expected in ROUTES.items():
            route, found = routes[method, path], {}
            for who in in_order(expected):
                answer = await client.request(
                    method,
                    path_of(route, str(records.named(path))),
                    json=body_for(route),
                    params=query_for(route),
                    headers=bearer(tokens[who]),
                )
                found[who] = status_means(answer)
            wrong += disagreements(f"{method} {path}", expected, found)
    assert not wrong, "\n".join(wrong)


async def test_no_list_shows_an_outsider_a_record_of_hers(records: Records) -> None:
    """Every read that names no record, of both halves, from the route table: no answer carries the id of
    alice's job, session or allocation to a principal it is not for. She is shown each of them somewhere."""
    app = create_app(records.engine, manage_lifecycle=False)
    reads = [route for method, route in operations(app) if method == "GET" and "{" not in route.path]
    assert len(reads) >= 12
    tokens, wrong = await keys_of(records.engine), []
    shown: set[str] = set()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        for route in reads:
            for who in (*OUTSIDERS, "owner"):
                params = query_for(route)
                answer = await client.get(route.path, params=params, headers=bearer(tokens[who]))
                carried = {each for each in records.ids if each in answer.text}
                if who == "owner":
                    shown |= carried
                elif carried:
                    wrong.append(f"GET {route.path} as {who}")
    assert not wrong, "\n".join(wrong)
    assert shown == set(records.ids) - {records.key}


# -- the facade -----------------------------------------------------------------------------------------------

Ask = Callable[[Records, ActorContext], Awaitable[Any]]
USD = Money.model_validate({"amount": "0.01", "currency": "USD"})
OWN: dict[str, tuple[dict[str, str], Ask]] = {
    "jobs.get": (READ, lambda r, a: r.engine.jobs.get(a, r.job)),
    "jobs.result": (RESULT, lambda r, a: r.engine.jobs.result(a, r.job)),
    "costs.for_job": (READ, lambda r, a: r.engine.costs.for_job(a, r.job)),
    "jobs.report_usage": (WRITE, lambda r, a: r.engine.jobs.report_usage(a, r.job, {"seconds": 1})),
    "jobs.cancel": (WRITE, lambda r, a: r.engine.jobs.cancel(a, r.job)),
    "sessions.get": (READ, lambda r, a: r.engine.sessions.get(a, r.session)),
    "sessions.forward": (USE, lambda r, a: r.engine.sessions.forward(a, r.session, ProxiedRequest(method="GET", path="/x"))),
    "sessions.connect": (USE, lambda r, a: r.engine.sessions.connect(a, r.session, ProxiedRequest(method="GET", path="/x"))),
    "sessions.close": (WRITE, lambda r, a: r.engine.sessions.close(a, r.session)),
}  # fmt: skip
# What answers with the caller's own records: an outsider finds none of hers in it, or is refused.
LISTS: dict[str, Ask] = {
    "jobs.list_jobs": lambda r, a: r.engine.jobs.list_jobs(a),
    "costs.recent": lambda r, a: r.engine.costs.recent(a),
    "costs.summary": lambda r, a: r.engine.costs.summary(a),
    "sessions.list_sessions": lambda r, a: r.engine.sessions.list_sessions(a),
    "events.after": lambda r, a: r.engine.events.after(a, 0),
    "payments.allowance": lambda r, a: r.engine.payments.allowance(a),
    "payments.list_actors": lambda r, a: r.engine.payments.list_actors(a),
    "keys.list_keys": lambda r, a: r.engine.keys.list_keys(a),  # type: ignore[union-attr]
    "whoami": lambda r, a: r.engine.whoami(a),
}
TO_ALLOT = AllotRequest(operation_ref="x", tenant_id="default", actor_id="alice", amount=USD)
TOP_UP = TopUpRequest(amount=USD, operation_ref="x")
# What an admin does to a tenant, asked of hers: no outsider may, and neither may she.
ADMIN: dict[str, Ask] = {
    "keys.issue": lambda r, a: r.engine.keys.issue(a, kind="actor", actor_id="alice", operation_ref="x"),  # type: ignore[union-attr]
    "keys.get": lambda r, a: r.engine.keys.get(a, r.key),  # type: ignore[union-attr]
    "keys.rotate": lambda r, a: r.engine.keys.rotate(a, r.key, operation_ref="x"),  # type: ignore[union-attr]
    "keys.revoke": lambda r, a: r.engine.keys.revoke(a, r.key),  # type: ignore[union-attr]
    "costs.reconcile": lambda r, a: r.engine.costs.reconcile(a, "default", "alice"),
    "costs.sync_now": lambda r, a: r.engine.costs.sync_now(a),
    "payments.allot": lambda r, a: r.engine.payments.allot(a, TO_ALLOT),
    "payments.allot_for_delivery": lambda r, a: r.engine.payments.allot_for_delivery(a, TO_ALLOT),
    "payments.rotate_payment_key": lambda r, a: r.engine.payments.rotate_payment_key(a, "default", "alice", "x"),
    "payments.rotate_for_delivery": lambda r, a: r.engine.payments.rotate_for_delivery(a, "default", "alice", "x"),
    "payments.top_up": lambda r, a: r.engine.payments.top_up(a, "default", "alice", TOP_UP),
    "payments.top_up_grant": lambda r, a: r.engine.payments.top_up_grant(a, "default", TOP_UP),
    "payments.set_status": lambda r, a: r.engine.payments.set_status(a, "default", "alice", "paused"),
    "payments.revoke": lambda r, a: r.engine.payments.revoke(a, "default", "alice"),
    "payments.get_actor": lambda r, a: r.engine.payments.get_actor(a, "default", "alice"),
    "payments.get_allocation": lambda r, a: r.engine.payments.get_allocation(a, "default", "alice"),
    "payments.tenants.onboard": lambda r, a: r.engine.payments.tenants.onboard(a, "x", USD, operation_ref="x"),  # type: ignore[union-attr]
    "payments.tenants.list_tenants": lambda r, a: r.engine.payments.tenants.list_tenants(a),  # type: ignore[union-attr]
    "payments.tenants.grant": lambda r, a: r.engine.payments.tenants.grant(a, "default"),  # type: ignore[union-attr]
    "payments.tenants.set_status": lambda r, a: r.engine.payments.tenants.set_status(a, "default", "paused", operation_ref="x"),  # type: ignore[union-attr]
    "payments.usage.page": lambda r, a: r.engine.payments.usage.page(a, "default"),  # type: ignore[union-attr]
    "payments.wallet.report": lambda r, a: r.engine.payments.wallet.report(a),  # type: ignore[union-attr]
}  # fmt: skip
# Members that make a record of the caller's own, or hold none of anybody's.
NOBODYS = {
    "jobs.run", "jobs.submit", "jobs.streaming.stream", "sessions.open", "discovery.offerings",
    "discovery.runners", "discovery.candidates", "runner_list.document", "keys.bootstrap_admin", "health",
    "start", "stop",
}  # fmt: skip


def facade_members() -> set[str]:
    return {
        f"{prefix}.{name}" if prefix else name
        for prefix, facade in FACADES
        for name, member in inspect.getmembers(facade)
        if not name.startswith("_") and inspect.isfunction(member)
    }


def test_every_facade_member_has_a_row() -> None:
    assert {facade for _, facade in FACADES} >= {api.ActorApi, EventFeed, SessionManager}
    rows = OWN.keys() | LISTS.keys() | ADMIN.keys() | NOBODYS
    unswept = sorted(facade_members() - rows)
    assert not unswept, f"say who reaches each of {unswept}: a row in OWN, LISTS, ADMIN or NOBODYS"
    assert not rows - facade_members(), "drop the rows of members that are gone"


async def asked(ask: Ask, records: Records, who: str) -> tuple[str, str]:
    """What came of it, and the answer's text."""
    try:
        return REACHED, repr(await ask(records, PRINCIPALS[who]))
    except NotFound as missing:
        return MISSING, str(missing)
    except AccessDenied as refused:
        return REFUSED, str(refused)
    except EngineError as other:  # about the record itself, as a result that was not kept
        # a key's rotate and revoke say 400 of one that is not the caller's, as of none (access.md)
        return MISSING if "no active key" in str(other) else REACHED, repr(other)


async def test_every_facade_member_that_names_a_record_reaches_whom_its_row_says(records: Records) -> None:
    wrong: list[str] = []
    for name, (expected, ask) in OWN.items():
        found = {who: (await asked(ask, records, who))[0] for who in in_order(expected)}
        wrong += disagreements(name, expected, found)
    assert not wrong, "\n".join(wrong)


async def test_no_facade_list_shows_an_outsider_a_record_of_hers(records: Records) -> None:
    wrong, shown = [], ""
    for name, ask in LISTS.items():
        shown += (await asked(ask, records, "owner"))[1]
        for who in OUTSIDERS:
            found, text = await asked(ask, records, who)
            if any(each in text for each in records.ids):
                wrong.append(f"{name} as {who}: {found}")
    assert not wrong, "\n".join(wrong)
    assert all(each in shown for each in records.ids if each != records.key)


async def test_no_facade_admin_member_takes_an_actor_or_another_tenants_admin(
    records: Records, manager: FakeAllocationManager
) -> None:
    calls, wrong = list(manager.calls), []
    for name, ask in ADMIN.items():
        for who in ("owner", *OUTSIDERS):
            found, _ = await asked(ask, records, who)
            if found == REACHED:
                wrong.append(f"{name} as {who}")
    assert not wrong, "\n".join(wrong)
    assert manager.calls == calls  # the payment provider heard nothing of it


# -- MCP -----------------------------------------------------------------------------------------------------

# Every tool: who reaches the job or the session it names, or None for one that names none and answers as a list does.
TOOLS: dict[str, dict[str, str] | None] = {
    "get_job": READ, "get_job_result": RESULT, "get_job_cost": READ, "cancel_job": WRITE,
    "list_jobs": None, "get_cost_summary": None, "get_allowance": None, "whoami": None, "get_rates": None,
    "list_offerings": None, "describe_offering": None, "list_sessions": None,
    "get_session": READ, "call_session": USE,
    "close_session": WRITE,  # last: it ends what the others ask about
}  # fmt: skip
MAKES_ITS_OWN = {"run_job", "open_session"}
TOOL_ARGUMENTS = {
    "get_rates": {"app": APP},
    "describe_offering": {"app": APP},
    "call_session": {"method": "GET", "path": "/x"},
}


async def test_every_tool_reaches_whom_its_row_says(records: Records) -> None:
    tokens, wrong = await keys_of(records.engine), []
    async with serving(records.engine) as stack:
        async with stack.connect(tokens["owner"]) as client:
            served = {tool.name for tool in (await client.list_tools()).tools}
        assert served == TOOLS.keys() | MAKES_ITS_OWN, "give each tool a row in TOOLS"
        for tool, expected in TOOLS.items():
            if expected is None:
                for who in OUTSIDERS:
                    answer = await _call(stack, tokens[who], tool, TOOL_ARGUMENTS.get(tool, {}))
                    if any(each in answer.model_dump_json() for each in records.ids):
                        wrong.append(f"{tool} as {who}")
                continue
            found = {}
            for who in in_order(expected):
                named = {
                    "session_id" if tool.endswith("_session") else "job_id": str(
                        records.session if tool.endswith("_session") else records.job
                    )
                }
                answer = await _call(stack, tokens[who], tool, named | TOOL_ARGUMENTS.get(tool, {}))
                status = body(answer).get("status") if answer.is_error else None
                found[who] = {404: MISSING, 403: REFUSED}.get(status, REACHED)  # type: ignore[arg-type]
            wrong += disagreements(tool, expected, found)
    assert not wrong, "\n".join(wrong)


# -- credentials that are none -------------------------------------------------------------------------------


async def dead_and_live(
    engine: BuilderEngine, manager: FakeAllocationManager, idp: IdentityProvider, auth: str
) -> tuple[dict[str, str], list[str]]:
    """Every credential that opens nothing here, and the ones that do."""
    issued: list[str] = []
    dead = {
        "a payment key": next(secret for _, secret, revoked in manager.keys.values() if not revoked),
        "an expired token": idp.token(iat=int(time.time()) - 900, exp=int(time.time()) - 600),
        "a token of another audience": idp.token(aud="https://another.example"),
    }
    if engine.keys is not None:
        for use in ("live", "revoked", "rotated"):
            key = await engine.keys.issue(OPERATOR, kind="actor", actor_id="alice", operation_ref=use)
            if use == "live":
                issued.append(key.token)
                continue
            dead[f"a {use} key"] = key.token
            if use == "revoked":
                await engine.keys.revoke(OPERATOR, key.key.key_id)
            else:
                issued.append((await engine.keys.rotate(OPERATOR, key.key.key_id, operation_ref="r")).token)
    else:
        dead["an engine's key, with keys off"] = "lpk_" + "a" * 43
    if "jwt" in auth:
        issued.append(idp.token())
    else:
        dead["a token, with tokens off"] = idp.token()
    return dead, issued


@pytest.mark.parametrize("auth", ["api_keys", "jwt", "jwt,api_keys"])
async def test_a_credential_that_is_none_is_401_on_every_operation_and_at_mcp(
    idp: IdentityProvider, auth: str
) -> None:
    """A payment key pays at the signer and opens nothing here (D87). The rest were good once, or are good
    under another ``LPB_AUTH``."""
    manager = FakeAllocationManager()
    supply = EngineSupply(allocation_manager=manager, grants_manager=manager)
    chosen: dict[str, Any] = jwt_settings(idp, auth) if "jwt" in auth else {"auth": auth}
    async with make_engine(supply=supply, **chosen) as engine:
        await allot(engine, PRINCIPALS["owner"])
        dead, live = await dead_and_live(engine, manager, idp, auth)
        app = create_app(engine, manage_lifecycle=False)
        mount_mcp(app, engine, EngineSettings(mcp=True))
        swept = [(method, route) for method, route in operations(app) if (method, route.path) not in PUBLIC]
        assert len(swept) > 20
        wrong: list[str] = []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://engine"
        ) as client:
            for what, token in dead.items():
                for method, route in swept:
                    path = path_of(route, "00000000-0000-0000-0000-000000000000")
                    answer = await client.request(
                        method, path, json=body_for(route), params=query_for(route), headers=bearer(token)
                    )
                    if (answer.status_code, answer.json().get("code")) != (401, "not_authenticated"):
                        wrong.append(f"{method} {route.path} with {what}: {answer.status_code}")
                listed = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                answer = await client.post("/mcp", json=listed, headers=bearer(token))
                if answer.status_code != 401:
                    wrong.append(f"/mcp with {what}: {answer.status_code}")
            for token in live:
                assert {("GET", "/v1/me")} == ANY_CALLER
                assert (await client.get("/v1/me", headers=bearer(token))).status_code == 200
        assert not wrong, "\n".join(wrong)
