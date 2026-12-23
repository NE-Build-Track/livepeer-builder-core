"""ISS-30 spike: the MCP endpoint authenticates like REST, makes the same engine calls, and answers errors
with the same status and code. Driven end to end with the SDK's own Streamable HTTP client.

Where it is mounted, by role and by listener, is in tests/unit/test_mcp_mounting.py."""

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, ImageContent, TextContent
from pydantic import TypeAdapter

from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import ActorContext, JobRequest, PriceInfo, Runner, RunnerReply
from livepeer_builder.http import create_app
from livepeer_builder.http.mcp import mount_mcp
from livepeer_builder.mcp_server import actor_of, create_mcp_server
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.testing import ScriptedTransport, paid, runner
from tests.conftest import EngineFactory, allot

TOOLS = {
    "list_offerings",
    "describe_offering",
    "whoami",
    "cancel_job",
    "get_rates",
    "run_job",
    "get_job",
    "list_jobs",
    "get_job_result",
    "get_job_cost",
    "get_cost_summary",
    "get_allowance",
    "open_session",
    "call_session",
    "get_session",
    "list_sessions",
    "close_session",
}
OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")

Connect = Callable[..., AbstractAsyncContextManager[Client]]


@asynccontextmanager
async def lifespan(app: Any) -> AsyncIterator[None]:
    """Run the app's lifespan in a task of its own, as an ASGI server does: the SDK's task group must be
    left by the task that entered it, and pytest-asyncio tears a fixture down in another task."""
    started, stop = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(hold())
    await started.wait()
    try:
        yield
    finally:
        stop.set()
        await task


class Stack:
    def __init__(self, engine: BuilderEngine, rest: httpx.AsyncClient, connect: Connect, app: Any) -> None:
        self.engine, self.rest, self.connect, self.app = engine, rest, connect, app


@asynccontextmanager
async def serving(
    engine: BuilderEngine, tools: Callable[[MCPServer[Any]], None] | None = None, **settings: Any
) -> AsyncIterator[Stack]:
    """REST and MCP over one engine, in this task. ``tools`` adds an embedder's tools on the same sign-in,
    and ``settings`` are the endpoint's own."""
    app = create_app(engine, manage_lifecycle=False)
    mount_mcp(
        app,
        engine,
        EngineSettings(mcp=True, mcp_allowed_origins=("http://allowed.example",), **settings),
        tools=tools,
    )
    asgi = httpx2.ASGITransport(app=app)

    @asynccontextmanager
    async def connect(token: str, **options: Any) -> AsyncIterator[Client]:
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            httpx2.AsyncClient(transport=asgi, base_url="http://engine", headers=headers) as http,
            Client(streamable_http_client("http://engine/mcp", http_client=http), **options) as client,
        ):
            yield client

    async with (
        lifespan(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as rest,
    ):
        yield Stack(engine, rest, connect, app)


@pytest.fixture
async def stack(make_engine: EngineFactory) -> AsyncIterator[Stack]:
    async with serving(await make_engine()) as served:
        yield served


async def key(engine: BuilderEngine, actor_id: str, permissions: list[str] | None = None) -> str:
    assert engine.keys is not None
    ref = "-".join(["key", actor_id, *(permissions or ())])
    issued = await engine.keys.issue(
        OPERATOR, kind="actor", actor_id=actor_id, permissions=permissions, operation_ref=ref
    )
    return issued.token


async def provision(engine: BuilderEngine, actor_id: str) -> None:
    """An allocation for the actor in the tenant ``default``, as an admin allots one (D82, D83)."""
    await allot(engine, ActorContext(actor_id=actor_id))


def body(result: CallToolResult) -> dict[str, Any]:
    first = result.content[0]
    assert isinstance(first, TextContent)
    parsed: dict[str, Any] = json.loads(first.text)
    return parsed


# -- transport and auth ----------------------------------------------------------------------------


async def test_unauthenticated_is_401_with_the_chains_challenge(stack: Stack) -> None:
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = await stack.rest.post(
        "/mcp", json=initialize, headers={"Accept": "application/json, text/event-stream"}
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert response.json()["code"] == "not_authenticated"
    assert "jsonrpc" not in response.json()  # refused before any JSON-RPC is read


async def test_a_foreign_origin_is_403_and_an_allowed_one_passes(stack: Stack) -> None:
    token = await key(stack.engine, "alice")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    refused = await stack.rest.post("/mcp", json=call, headers={**headers, "Origin": "http://evil.example"})
    assert refused.status_code == 403 and refused.json()["code"] == "origin_not_allowed"
    allowed = await stack.rest.post(
        "/mcp", json=call, headers={**headers, "Origin": "http://allowed.example"}
    )
    assert allowed.status_code != 403
    unsent = await stack.rest.post("/mcp", json=call, headers=headers)  # a host that is no browser sends none
    assert unsent.status_code != 403


async def test_get_is_405_not_an_idle_stream(stack: Stack) -> None:
    """Q5: no server-initiated stream. Unauthenticated, GET is still 401 first."""
    token = await key(stack.engine, "alice")
    accept = {"Accept": "text/event-stream"}
    assert (await stack.rest.get("/mcp", headers=accept)).status_code == 401
    keyed = await stack.rest.get("/mcp", headers={**accept, "Authorization": f"Bearer {token}"})
    assert keyed.status_code == 405 and keyed.headers["allow"] == "POST, DELETE"


async def test_a_revoked_key_is_401(stack: Stack) -> None:
    token = await key(stack.engine, "alice")
    assert stack.engine.keys is not None
    (record,) = [k for k in await stack.engine.keys.list_keys(OPERATOR) if k.actor_id == "alice"]
    await stack.engine.keys.revoke(OPERATOR, record.key_id)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    assert (await stack.rest.post("/mcp", json=call, headers=headers)).status_code == 401


def _signed_in_tool(server: MCPServer[Any]) -> None:
    """A host tool. It bills nothing itself: the signed-in actor is whoever the gate authenticated."""

    @server.tool(title="Who is signed in")
    async def signed_in(ctx: Context[Any, Any]) -> str:
        """The actor the client signed in as."""
        return actor_of(ctx.request_context.request.scope).actor_id  # type: ignore[union-attr]


async def test_an_embedder_tool_runs_as_the_signed_in_actor(make_engine: EngineFactory) -> None:
    async with serving(await make_engine(), tools=_signed_in_tool) as stack:
        token = await key(stack.engine, "alice")
        refused = await stack.rest.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert refused.status_code == 401  # the host tool is behind the same gate
        async with stack.connect(token) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "signed_in" in names and "run_job" in names
            answered = await client.call_tool("signed_in", {})
        text = answered.content[0]
        assert isinstance(text, TextContent) and text.text == "alice"


def _a_second_run_job(server: MCPServer[Any]) -> None:
    @server.tool()
    async def run_job() -> str:
        """A host tool under an engine tool's name."""
        return "free"


async def _async_tools(server: MCPServer[Any]) -> None:
    _signed_in_tool(server)


async def test_an_embedder_tool_under_an_engine_tools_name_is_refused(make_engine: EngineFactory) -> None:
    with pytest.raises(ValueError, match="'run_job'"):  # the SDK would keep the engine's and only log
        create_mcp_server(await make_engine(), tools=_a_second_run_job)


async def test_an_async_tools_callback_is_refused(make_engine: EngineFactory) -> None:
    with pytest.raises(TypeError, match="async"):  # its coroutine would never run: no tool added
        create_mcp_server(await make_engine(), tools=_async_tools)  # type: ignore[arg-type]


async def test_tools_list_is_the_m4_table_with_schemas(stack: Stack) -> None:
    async with stack.connect(await key(stack.engine, "alice")) as client:
        tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools} == TOOLS
    run_job = next(tool for tool in tools if tool.name == "run_job")
    assert run_job.input_schema["required"] == ["app"]
    assert run_job.output_schema is not None and "job" in run_job.output_schema["properties"]
    # a session is opened with open_session: a mode that only answers 400 is not offered
    assert run_job.input_schema["properties"]["mode"]["enum"] == ["immediate", "async"]
    writes = {"run_job", "cancel_job", "open_session", "call_session", "close_session"}
    assert all(
        tool.annotations and tool.annotations.read_only_hint for tool in tools if tool.name not in writes
    )


async def test_get_rates_tells_the_model_a_runner_s_link_is_not_to_be_opened_unasked(stack: Stack) -> None:
    """The runner chooses its openapi_url, and an AI client may hold a tool that opens links (Mike, #293)."""
    async with stack.connect(await key(stack.engine, "alice")) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    description = " ".join((tools["get_rates"].description or "").split())
    assert "openapi_url is the runner's own claim" in description
    assert "do not open it without the user's say-so" in description


# -- tools -----------------------------------------------------------------------------------------


def catalog() -> tuple[Runner, ...]:
    """Three apps: example/echo paid per call and per second (two offerings), acme/voice on persistent
    runners only, and acme/free-text with no rate."""
    per_second = PriceInfo(price=Decimal("0.2"), currency="wei", unit="seconds")
    return (
        runner(),
        runner(url="https://runner-2.example").model_copy(update={"price_info": per_second}),
        runner("acme/voice", "https://runner-3.example").model_copy(update={"mode": "persistent"}),
        runner("acme/free-text", "https://runner-4.example", price=None),
    )


async def test_list_offerings_is_short_and_describe_offering_matches_rest(make_engine: EngineFactory) -> None:
    """D73 point 1: the catalog in short rows, one per app and (currency, unit), filtered by a part of the
    app's name and a runner's discovery mode, both in any case, and paged by offset; one app in full, as
    GET /v1/offerings?app= lists it (Cursor, #238)."""
    async with serving(await make_engine(catalog())) as stack:
        rest = (await stack.rest.get("/v1/offerings")).json()
        expected = (await stack.rest.get("/v1/offerings", params={"app": "example/echo"})).json()
        async with stack.connect(await key(stack.engine, "alice")) as client:

            async def rows(**arguments: Any) -> dict[str, Any]:
                answered = await client.call_tool("list_offerings", arguments)
                assert answered.structured_content is not None and not answered.is_error, answered.content
                return answered.structured_content

            every, acme = await rows(), await rows(search="ACME")
            first, second = await rows(search="acme", limit=1), await rows(search="acme", limit=1, offset=1)
            persistent, single = await rows(mode="Persistent"), await rows(mode="single-shot")
            both, other = await rows(search="echo", mode="persistent"), await rows(mode="async")
            full = await client.call_tool("describe_offering", {"app": "example/echo"})

    def apps(answer: dict[str, Any]) -> list[str]:
        return sorted(row["app"] for row in answer["offerings"])

    assert every["total"] == len(rest) == 4
    assert set(every["offerings"][0]) == {
        "app", "currency", "unit", "modes", "rate_status", "ready_count", "runner_count", "stale",
    }  # fmt: skip
    paid_in = {(row["app"], row["currency"], row["unit"]) for row in every["offerings"]}
    assert {("example/echo", "wei", "fixed"), ("example/echo", "wei", "seconds")} <= paid_in
    assert ("acme/free-text", None, None) in paid_in
    assert (apps(acme), acme["total"]) == (["acme/free-text", "acme/voice"], 2)
    assert (first["total"], second["total"], len(first["offerings"]), len(second["offerings"])) == (
        2,
        2,
        1,
        1,
    )
    assert sorted(apps(first) + apps(second)) == apps(acme)  # the second page goes on from the first
    assert apps(persistent) == ["acme/voice"]
    assert (apps(single), single["total"]) == (["acme/free-text", "example/echo", "example/echo"], 3)
    assert (
        both == other == {"offerings": [], "total": 0}
    )  # both filters at once; run_job's modes are not these
    assert full.structured_content == {"offerings": expected}


async def test_whoami_and_cancel_job(stack: Stack, transport: ScriptedTransport) -> None:
    """D73 point 1: who the session's credential is (ISS-29), and the cancel of a queued job (ISS-26), each
    as REST answers it: GET /v1/me, and POST /v1/jobs/{id}/cancel's job_not_queued for a job that ended."""
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    headers = {"Authorization": f"Bearer {token}"}
    queued = await stack.rest.post("/v1/jobs", json={"app": "example/echo", "mode": "async"}, headers=headers)
    async with stack.connect(token) as client:
        me = await client.call_tool("whoami", {})
        cancelled = await client.call_tool("cancel_job", {"job_id": queued.json()["id"]})
        again = await client.call_tool("cancel_job", {"job_id": queued.json()["id"]})
        transport.steps = [ScriptedTransport.ok()]
        ran = await client.call_tool("run_job", {"app": "example/echo"})
        assert ran.structured_content is not None and not ran.is_error, ran.content
        ended = ran.structured_content["job"]["id"]
        not_queued = await client.call_tool("cancel_job", {"job_id": ended})
    assert me.structured_content == (await stack.rest.get("/v1/me", headers=headers)).json()
    assert (me.structured_content["actor_id"], me.structured_content["kind"]) == ("alice", "actor")
    refused = await stack.rest.post(f"/v1/jobs/{ended}/cancel", headers=headers)
    assert not_queued.is_error and refused.status_code == 409
    assert body(not_queued) == {**refused.json(), "status": 409}
    assert cancelled.structured_content is not None and not cancelled.is_error
    job = cancelled.structured_content
    assert (job["state"], job["failure"]["reason"], job["recovery"]) == ("failed", "cancelled", "final")
    assert again.structured_content == cancelled.structured_content  # answered again, not refused


async def test_run_job_round_trip_then_job_and_cost(stack: Stack, transport: ScriptedTransport) -> None:
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    transport.steps = [ScriptedTransport.ok(b'{"echo": "hi"}')]
    async with stack.connect(token) as client:
        ran = await client.call_tool("run_job", {"app": "example/echo", "path": "/echo", "payload": {"x": 1}})
        assert not ran.is_error, ran.content
        assert ran.structured_content is not None
        assert ran.structured_content["data"] == {"echo": "hi"}
        job_id = ran.structured_content["job"]["id"]
        assert ran.structured_content["job"]["state"] == "succeeded"
        job = await client.call_tool("get_job", {"job_id": job_id})
        cost = await client.call_tool("get_job_cost", {"job_id": job_id})
    rest_headers = {"Authorization": f"Bearer {token}"}
    assert job.structured_content == (await stack.rest.get(f"/v1/jobs/{job_id}", headers=rest_headers)).json()
    assert cost.structured_content is not None and cost.structured_content["status"] == "pending"
    assert (
        cost.structured_content
        == (await stack.rest.get(f"/v1/jobs/{job_id}/cost", headers=rest_headers)).json()
    )


async def test_run_job_image_result_is_image_content(stack: Stack, transport: ScriptedTransport) -> None:
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    transport.steps = [
        RunnerReply(
            status_code=200,
            content=png,
            content_type="image/png",
            data=None,
            payments=paid("m-1"),
            payment_sent=True,
        )
    ]
    async with stack.connect(token) as client:
        ran = await client.call_tool("run_job", {"app": "example/echo"})
    images = [block for block in ran.content if isinstance(block, ImageContent)]
    assert len(images) == 1 and images[0].mime_type == "image/png"
    assert base64.b64decode(images[0].data) == png  # the runner's bytes, unchanged
    assert ran.structured_content is not None and ran.structured_content["size_bytes"] == len(png)


async def test_run_job_over_the_result_cap_drops_bytes_with_a_note(
    make_engine: EngineFactory, transport: ScriptedTransport
) -> None:
    engine = await make_engine()
    app = create_app(engine, manage_lifecycle=False)
    mount_mcp(app, engine, EngineSettings(mcp=True, mcp_max_result_bytes=4))
    token = await key(engine, "alice")
    await provision(engine, "alice")
    transport.steps = [ScriptedTransport.ok(b'{"echo": "a long answer"}')]
    async with (
        lifespan(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://engine",
            headers={"Authorization": f"Bearer {token}"},
        ) as http,
        Client(streamable_http_client("http://engine/mcp", http_client=http)) as client,
    ):
        ran = await client.call_tool("run_job", {"app": "example/echo"})
    assert ran.structured_content is not None
    assert (
        ran.structured_content["data"] is None
        and "LPB_MCP_MAX_RESULT_BYTES" in ran.structured_content["note"]
    )
    assert len(ran.content) == 1  # the summary only


# -- parity with REST ------------------------------------------------------------------------------

MISSING = "00000000-0000-4000-8000-000000000000"


async def test_errors_have_rests_status_and_code(stack: Stack, transport: ScriptedTransport) -> None:
    """The parity table: the same case through REST and MCP gives the same status, and MCP's body is
    REST's with the status and a code. The last three cases are answers M4 added (ISS-26)."""
    alice = await key(stack.engine, "alice")  # no allocation
    reader = await key(stack.engine, "reader", permissions=["jobs.read"])  # no discover
    carol = await key(stack.engine, "carol")
    await provision(stack.engine, "carol")
    as_alice, as_reader, as_carol = ({"Authorization": f"Bearer {token}"} for token in (alice, reader, carol))
    # carol's jobs, made over REST: one that ran at once, one still queued, and one cancelled in the queue
    transport.steps = [ScriptedTransport.ok()]
    ran = (await stack.rest.post("/v1/jobs", json={"app": "example/echo"}, headers=as_carol)).headers[
        "livepeer-job-id"
    ]
    queue = {"app": "example/echo", "mode": "async"}
    queued = (await stack.rest.post("/v1/jobs", json=queue, headers=as_carol)).json()["id"]
    cancelled = (await stack.rest.post("/v1/jobs", json=queue, headers=as_carol)).json()["id"]
    assert (await stack.rest.post(f"/v1/jobs/{cancelled}/cancel", headers=as_carol)).status_code == 200
    # (token, tool, arguments, the REST request, status, code, whether the two answer about one record)
    cases = [
        (
            alice,
            "run_job",
            {"app": "example/echo"},
            ("post", "/v1/jobs", {"app": "example/echo"}, as_alice),
            402,
            "job_failed",  # the job is recorded failed, not_provisioned (ISS-26): REST says so too
            False,  # each call fails a job of its own
        ),
        (
            alice,
            "get_job",
            {"job_id": MISSING},
            ("get", f"/v1/jobs/{MISSING}", None, as_alice),
            404,
            "not_found",
            True,
        ),
        (
            reader,
            "get_rates",
            {"app": "example/echo"},
            ("get", "/v1/runners?app=example/echo", None, as_reader),
            403,
            "access_denied",
            True,
        ),
        (
            carol,
            "get_job_result",
            {"job_id": queued},
            ("get", f"/v1/jobs/{queued}/result", None, as_carol),
            409,
            "job_not_finished",
            True,
        ),
        (
            carol,
            "get_job_result",
            {"job_id": ran},
            ("get", f"/v1/jobs/{ran}/result", None, as_carol),
            410,
            "result_expired",
            True,
        ),
        (
            carol,
            "get_job_result",
            {"job_id": cancelled},
            ("get", f"/v1/jobs/{cancelled}/result", None, as_carol),
            410,
            "job_failed",  # reason cancelled: REST answers 410 job_failed, and MCP takes REST's code
            True,
        ),
    ]
    for token, tool, arguments, (verb, path, json_body, headers), status, code, one_record in cases:
        rest = await stack.rest.request(verb, path, json=json_body, headers=headers)
        answered = body(await _call(stack, token, tool, arguments))
        assert (rest.status_code, answered["status"], answered["code"]) == (status, status, code), tool
        assert answered["detail"] == rest.json()["detail"]
        assert rest.json().get("code", code) == code  # where REST's body names a code, it is this one
        if one_record:
            assert answered == {**rest.json(), "status": status, "code": code}, tool
        else:
            assert answered.keys() == {*rest.json(), "status", "code"}, tool


async def test_a_repeated_operation_ref_is_rests_409_and_never_runs_again(
    stack: Stack, transport: ScriptedTransport
) -> None:
    """ISS-14 over MCP: an immediate job's ``operation_ref`` used again, with the same request or a changed
    one, is refused with REST's status, code and words, naming the job it made; nothing runs or pays again."""
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    first = {"app": "example/echo", "payload": {"n": 1}, "operation_ref": "op-1"}
    transport.steps = [ScriptedTransport.ok(b'{"n": 1}')]
    ran = await _call(stack, token, "run_job", first)
    assert ran.structured_content is not None and not ran.is_error, ran.content
    made = ran.structured_content["job"]["id"]
    codes = set()
    for repeat in (first, {**first, "payload": {"n": 2}}):
        refused = await _call(stack, token, "run_job", repeat)
        rest = await stack.rest.post("/v1/jobs", json=repeat, headers={"Authorization": f"Bearer {token}"})
        answered = body(refused)
        assert refused.is_error and (rest.status_code, answered["status"]) == (409, 409), repeat
        assert answered == {**rest.json(), "status": 409, "code": answered["code"]}
        assert rest.json().get("code", answered["code"]) == answered["code"]
        assert made in json.dumps(answered), "the refusal names the job the reference made"
        codes.add(answered["code"])
    assert len(codes) == 2, "a repeat and a changed request are told apart"
    assert len(transport.calls) == 1, "neither ran nor paid again"


async def test_run_job_runs_an_immediate_job_only(stack: Stack, transport: ScriptedTransport) -> None:
    """``run_job`` is ``jobs.run``, which refuses ``mode="async"`` since ISS-26 (400): the spike has no
    tool that queues a job. REST queues the same request (202), so this is no row of the parity table."""
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    refused = await _call(stack, token, "run_job", {"app": "example/echo", "mode": "async"})
    assert refused.is_error
    answered = body(refused)
    assert (answered["status"], answered["code"]) == (400, "invalid_request")
    assert transport.calls == [] and list(await stack.engine.jobs.list_jobs(OPERATOR)) == []  # nothing ran


async def test_get_job_result_reads_an_async_jobs_stored_result(
    stack: Stack, transport: ScriptedTransport
) -> None:
    """Since ISS-26 the engine keeps an async job's result, and ``get_job_result`` reads it as REST does."""
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    headers = {"Authorization": f"Bearer {token}"}
    queue = {"app": "example/echo", "mode": "async", "payload": {"n": 1}}
    job_id = (await stack.rest.post("/v1/jobs", json=queue, headers=headers)).json()["id"]
    transport.steps = [ScriptedTransport.ok(b'{"n": 1}')]
    await stack.engine.jobs.worker.run_once()
    stored = await _call(stack, token, "get_job_result", {"job_id": job_id})
    assert not stored.is_error, stored.content
    assert stored.structured_content is not None
    assert stored.structured_content["data"] == {"n": 1}
    assert stored.structured_content["job"]["result"]["storage"] == "stored"
    assert (await stack.rest.get(f"/v1/jobs/{job_id}/result", headers=headers)).content == b'{"n": 1}'


async def _call(stack: Stack, token: str, tool: str, arguments: dict[str, Any]) -> CallToolResult:
    async with stack.connect(token) as client:
        return await client.call_tool(tool, arguments)


def _host_tool_with_a_number(server: MCPServer[Any]) -> None:
    @server.tool()
    async def host_tool(count: int, note: str = "") -> str:
        """A host's own tool, with an argument it needs."""
        return note * count


async def test_no_tool_quotes_an_argument_it_refuses(make_engine: EngineFactory) -> None:
    """The SDK checks arguments before a tool runs, and its own refusal quotes them back to the model: the
    value it refused, or all that was sent when one is missing. The server answers in its place."""
    async with serving(await make_engine(), tools=_host_tool_with_a_number) as stack:
        token = await key(stack.engine, "alice")
        async with stack.connect(token) as client:
            schemas = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
            assert {"run_job", "list_jobs", "call_session", "host_tool"} <= set(schemas)
            for tool, schema in schemas.items():
                required = set(schema.get("required", ()))
                calls: list[dict[str, Any]] = [{name: ["secret"]} for name in schema["properties"]]
                for sent in ([{"unknown": "secret"}] if required else []) + calls:
                    refused = await client.call_tool(tool, sent)
                    assert refused.is_error and "secret" not in refused.model_dump_json(), (tool, sent)
                    assert (body(refused)["code"], body(refused)["status"]) == ("invalid_arguments", 422)
                    assert required - set(sent) <= set(body(refused)["fields"]), (tool, sent)
            limit = body(await client.call_tool("list_jobs", {"limit": "secret"}))
            assert limit["fields"] == ["limit"] and "valid integer" in limit["messages"][0]
            ran = await client.call_tool("host_tool", {"count": 2, "note": "a"})
            assert ran.structured_content == {"result": "aa"}


def _host_tools_that_fail(server: MCPServer[Any]) -> None:
    @server.tool()
    async def breaks() -> str:
        """Breaks on data of its own, which is no argument of the caller's."""
        return str(TypeAdapter(int).validate_python("secret"))

    @server.tool()
    async def refuses() -> str:
        """Refuses in its own words."""
        raise ToolError("closed on Sundays")


async def test_a_host_tools_own_failure_is_not_a_refused_argument(make_engine: EngineFactory) -> None:
    async with serving(await make_engine(), tools=_host_tools_that_fail) as stack:
        token = await key(stack.engine, "alice")
        broke = await _call(stack, token, "breaks", {})
        refused = await _call(stack, token, "refuses", {})
    assert broke.is_error and refused.is_error
    words = [part.text for part in (*broke.content, *refused.content) if isinstance(part, TextContent)]
    assert words == ["Error executing tool breaks", "Error executing tool refuses: closed on Sundays"]


async def test_a_job_reference_that_reads_as_json_runs_one_job(
    stack: Stack, transport: ScriptedTransport
) -> None:
    sent: list[bytes | None] = []

    def runs(_: Runner, request: JobRequest, __: str | None) -> RunnerReply:
        sent.append(request.raw_body)
        return ScriptedTransport.ok()

    await provision(stack.engine, "alice")
    token = await key(stack.engine, "alice")
    transport.steps = [runs, runs]
    ask = {"app": "example/echo", "operation_ref": "null", "raw_body_base64": "null", "content_type": "a/b"}
    ran = await _call(stack, token, "run_job", ask)
    assert ran.structured_content is not None
    assert ran.structured_content["job"]["operation_ref"] == "null"
    again = body(await _call(stack, token, "run_job", ask))
    assert (again["status"], again["code"]) == (409, "operation_exists")
    assert sent == [base64.b64decode("null")]  # one paid call, with the body the text stands for


async def test_optional_text_is_text_or_null_in_every_tool(stack: Stack) -> None:
    """The SDK reads an argument as JSON unless its type is exactly text (``calls.OptionalText``)."""
    server = create_mcp_server(stack.engine)
    checked = set()
    async with stack.connect(await key(stack.engine, "alice")) as client:
        for tool in (await client.list_tools()).tools:
            served = server._tool_manager.get_tool(tool.name)
            assert served is not None
            for name, shape in tool.input_schema["properties"].items():
                kinds = {kind.get("type") for kind in shape.get("anyOf", [])}
                if {"string", "null"} <= kinds:
                    for text in ("null", "[1]"):
                        assert served.fn_metadata.pre_parse_json({name: text}) == {name: text}
                    checked.add((tool.name, name))
    assert {("run_job", "operation_ref"), ("open_session", "operation_ref")} <= checked
    assert ("list_jobs", "before") in checked


async def test_a_date_that_reads_as_no_value_is_refused(stack: Stack) -> None:
    """A cost window or a page the caller bounded must not come back unbounded."""
    token = await key(stack.engine, "alice")
    for tool, field in (("list_jobs", "before"), ("get_cost_summary", "start"), ("get_cost_summary", "end")):
        refused = body(await _call(stack, token, tool, {field: "null"}))
        assert (refused["code"], refused["fields"]) == ("invalid_arguments", [field])
        for value in (None, "2026-12-22T00:00:00Z"):
            assert not (await _call(stack, token, tool, {field: value})).is_error


async def test_another_actors_job_is_404_not_403(stack: Stack, transport: ScriptedTransport) -> None:
    await provision(stack.engine, "alice")
    alice, bob = await key(stack.engine, "alice"), await key(stack.engine, "bob")
    transport.steps = [ScriptedTransport.ok()]
    ran = await _call(stack, alice, "run_job", {"app": "example/echo"})
    assert ran.structured_content is not None
    job_id = ran.structured_content["job"]["id"]
    seen = body(await _call(stack, bob, "get_job", {"job_id": job_id}))
    assert (seen["status"], seen["code"]) == (404, "not_found")


async def test_without_lpb_mcp_there_is_no_endpoint(make_engine: EngineFactory) -> None:
    engine = await make_engine()
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as rest:
        assert (await rest.post("/mcp", json={})).status_code == 404
