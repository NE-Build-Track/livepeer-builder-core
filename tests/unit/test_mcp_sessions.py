"""D73 as amended (22 December 2026): persistent apps over MCP. The session tools call the engine's session
service, as REST's session routes do, so what is tested here is the adapter: the whole journey of an app
that is submitted to and then polled, a first request sent with the open, answers over the cap or without
an end, errors, and that no call leaves a session open that its caller was never told of. Who reaches a
session is in ``test_isolation_sweep.py``."""

import asyncio
import base64
import contextlib
import gzip
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    PROTOCOL_VERSION_META_KEY,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
)
from mcp_types.version import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION
from sse_starlette.sse import AppStatus

from livepeer_builder.contracts import ActorContext, ProxiedRequest, Session, SessionRequest
from livepeer_builder.errors import RunnerCallError, SessionAppUnavailable
from livepeer_builder.mcp_server import calls, session_tools
from livepeer_builder.mcp_server.delivery import Delivery, Opened, Openings
from livepeer_builder.testing import ScriptedReply, ScriptedReservation, ScriptedReservations
from tests.conftest import EngineFactory
from tests.unit.test_job_deadline import LoopTime, loop_time  # noqa: F401  # a fixture
from tests.unit.test_mcp import Stack, _call, body, key, serving
from tests.unit.test_sessions import ALICE, APP, session_engine, settled, watcher_of

JSON = (("content-type", "application/json"),)
PLAIN = ("accept-encoding", "identity")  # asked of every app: neither the proxy nor a model decompresses
SUBMIT = {"method": "POST", "path": "/generate", "payload": {"model_id": "m", "prompt": "a cat"}}


def app_says(status: int, data: object) -> ScriptedReply:
    return ScriptedReply(status_code=status, headers=JSON, parts=(json.dumps(data).encode(),))


@asynccontextmanager
async def serving_sessions(
    make_engine: EngineFactory, *steps: ScriptedReservation | RunnerCallError, **settings: Any
) -> AsyncIterator[tuple[Stack, str]]:
    """An engine whose app has one persistent runner, over MCP and REST, and alice's key."""
    engine, _ = await session_engine(make_engine, steps)
    async with serving(engine, **settings) as stack:
        yield stack, await key(engine, "alice")


def content(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


async def states(stack: Stack) -> list[tuple[str, str | None]]:
    return [(s.state, s.ending) for s in await stack.engine.sessions.list_sessions(ALICE)]


async def until_closed(stack: Stack) -> None:
    """The close of a session nobody was told of runs on after its call ended."""
    async with asyncio.timeout(5):
        while await states(stack) != [("closed", "closed")]:  # noqa: ASYNC110  # nothing tells it
            await asyncio.sleep(0.01)


def sent(held: ScriptedReservation) -> Sequence[tuple[str, str]]:
    return [(request.method, request.path) for request in held.forwarded]


async def test_an_app_is_submitted_to_polled_read_and_closed(make_engine: EngineFactory) -> None:
    held = ScriptedReservation(
        replies=[
            app_says(202, {"state": "submitting"}),
            app_says(200, {"state": "running"}),
            app_says(202, {"state": "running"}),
            app_says(200, {"url": "https://files.example/cat.png"}),
        ]
    )
    async with serving_sessions(make_engine, held) as (stack, token):
        opened = content(
            await _call(
                stack, token, "open_session", {"app": APP, "first_call": SUBMIT, "keepalive_path": "/status"}
            )
        )
        session = opened["session"]
        named = {"session_id": session["id"]}
        assert (session["state"], session["keepalive_path"], opened["replayed"]) == ("open", "/status", False)
        assert session["max_duration_s"] == 600  # not REST's hour: nobody may come back to close it
        assert opened["first_answer"]["status_code"] == 202 and opened["first_error"] is None
        poll = named | {"method": "GET", "path": "/status", "query": "a=1&b=%2F"}
        assert content(await _call(stack, token, "call_session", poll))["data"] == {"state": "running"}
        result = named | {"method": "GET", "path": "/result"}
        assert content(await _call(stack, token, "call_session", result))["status_code"] == 202
        done = content(await _call(stack, token, "call_session", result))
        assert (done["status_code"], done["data"]) == (200, {"url": "https://files.example/cat.png"})

        headers = {"Authorization": f"Bearer {token}"}
        read = await _call(stack, token, "get_session", named)
        assert (
            content(read) == (await stack.rest.get(f"/v1/sessions/{session['id']}", headers=headers)).json()
        )
        closed = content(await _call(stack, token, "close_session", named))
        again = content(await _call(stack, token, "close_session", named))
        assert (closed["state"], closed["ending"], held.stops) == ("closed", "closed", 1)
        assert again == closed  # as it ended
        after = await _call(stack, token, "call_session", result)
        assert after.is_error and (body(after)["status"], body(after)["code"]) == (404, "not_found")
        # a session's id is its job's, so its record and its cost are read as any job's
        cost = content(await _call(stack, token, "get_job_cost", {"job_id": session["id"]}))
        assert cost["status"] == "pending"
    submitted, polled = held.forwarded[0], held.forwarded[1]
    assert (submitted.method, submitted.path, submitted.headers) == ("POST", "/generate", (PLAIN, *JSON))
    assert json.loads(submitted.body) == SUBMIT["payload"]
    assert (polled.query, polled.body, polled.headers) == ("a=1&b=%2F", b"", (PLAIN,))


async def test_the_apps_error_is_its_answer_and_an_image_is_an_image(make_engine: EngineFactory) -> None:
    png = b"\x89PNG"
    held = ScriptedReservation(
        replies=[
            app_says(422, {"error": "refused"}),
            ScriptedReply(headers=(("content-type", "image/png"),), parts=(png[:2], png[2:])),
        ]
    )
    async with serving_sessions(make_engine, held) as (stack, token):
        opened = content(await _call(stack, token, "open_session", {"app": APP, "first_call": SUBMIT}))
        assert opened["first_answer"]["status_code"] == 422 and opened["session"]["state"] == "open"
        call = {"session_id": opened["session"]["id"], "method": "GET", "path": "/file"}
        answered = await _call(stack, token, "call_session", call)
        assert content(answered)["size_bytes"] == len(png)
        assert [type(block) for block in answered.content[1:]] == [ImageContent]


async def test_a_raw_body_reaches_the_app_with_its_type(make_engine: EngineFactory) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        raw = {"method": "PUT", "path": "/in", "raw_body_base64": "AAE", "content_type": "audio/wav"}
        content(await _call(stack, token, "open_session", {"app": APP, "first_call": raw}))
    (request,) = held.forwarded
    assert (request.body, request.headers) == (b"\x00\x01", (PLAIN, ("content-type", "audio/wav")))


@pytest.mark.parametrize("blank", ["", "  "])
async def test_a_blank_content_type_is_none(make_engine: EngineFactory, blank: str) -> None:
    """A raw body without its type would reach the app after the session was paid for."""
    held = ScriptedReservation(replies=[app_says(200, {})])
    async with serving_sessions(make_engine, held) as (stack, token):
        raw = {"method": "POST", "path": "/in", "raw_body_base64": "AAE", "content_type": blank}
        refused = body(await _call(stack, token, "open_session", {"app": APP, "first_call": raw}))
        assert (refused["code"], await states(stack)) == ("invalid_arguments", [])
        with_json = SUBMIT | {"content_type": blank}
        content(await _call(stack, token, "open_session", {"app": APP, "first_call": with_json}))
    assert held.forwarded[0].headers == (PLAIN, *JSON)


async def test_a_request_that_cannot_be_sent_is_refused_before_anything_is_paid(
    make_engine: EngineFactory,
) -> None:
    get = {"method": "GET", "path": "/x"}
    cases = [
        (get | {"path": "/a//secret"}, "invalid_arguments"),
        (get | {"path": "/a?b=secret"}, "invalid_arguments"),
        (get | {"payload": {}, "raw_body_base64": "AAE", "content_type": "a/b"}, "invalid_arguments"),
        (get | {"raw_body_base64": "AAE"}, "invalid_arguments"),
        (get | {"content_type": "a/b\r\nx: secret"}, "invalid_arguments"),
        (get | {"raw_body_base64": "%%%", "content_type": "a/b"}, "invalid_request"),
    ]
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        for call, code in cases:
            whole_call = {"session_id": "00000000-0000-4000-8000-000000000000", **call}
            asked = await _call(stack, token, "call_session", whole_call)
            assert asked.is_error and body(asked)["code"] == code, call
            assert "secret" not in json.dumps(body(asked)), call
            opened = await _call(stack, token, "open_session", {"app": APP, "first_call": call})
            assert opened.is_error and body(opened)["code"] == code, call
            assert "secret" not in json.dumps(body(opened)), call
        misnamed = {"app": APP, "first_call": get | {"body": {"prompt": "secret"}}}
        refused = body(await _call(stack, token, "open_session", misnamed))  # not sent without its body
        assert (refused["code"], refused["fields"]) == ("invalid_arguments", ["body"])
        assert "secret" not in json.dumps(refused)
        assert await states(stack) == [] and held.signed is None


async def test_a_failed_first_call_still_answers_with_the_open_session(make_engine: EngineFactory) -> None:
    held = ScriptedReservation(replies=[SessionAppUnavailable("the session's app could not be reached")])
    async with serving_sessions(make_engine, held) as (stack, token):
        opened = content(await _call(stack, token, "open_session", {"app": APP, "first_call": SUBMIT}))
        assert opened["first_answer"] is None
        assert (opened["first_error"]["status"], opened["first_error"]["code"]) == (
            502,
            "session_app_unavailable",
        )
        assert await states(stack) == [("open", None)]  # and the caller holds its id
        content(await _call(stack, token, "close_session", {"session_id": opened["session"]["id"]}))
        assert held.stops == 1


class Unanswering(ScriptedReservation):
    """Its app works on a request until the session ends, and the connection closes with it."""

    async def forward(self, request: ProxiedRequest) -> Any:
        self.forwarded.append(request)
        await self._stopped.wait()
        raise SessionAppUnavailable("the session's app gave no answer", may_have_acted=True)


@pytest.mark.parametrize("answering", [True, False])
@pytest.mark.parametrize(("end", "ending"), [("release", "interrupted"), ("stop_funding", "funding_stopped")])
async def test_a_session_that_ends_during_its_first_call_is_answered_as_it_ended(
    make_engine: EngineFactory, answering: bool, end: str, ending: str
) -> None:
    """It was answered as it opened, ``open``, whether or not the app had begun its answer."""
    half = ScriptedReply(headers=JSON, parts=(b'{"state": "',), held=asyncio.Event())
    held = ScriptedReservation(replies=[half]) if answering else Unanswering()
    async with serving_sessions(make_engine, held) as (stack, token):
        opening = asyncio.create_task(
            _call(stack, token, "open_session", {"app": APP, "first_call": SUBMIT, "operation_ref": "cat"})
        )
        async with asyncio.timeout(5):
            while not held.forwarded:  # noqa: ASYNC110  # nothing tells it
                await asyncio.sleep(0.01)
            getattr(held, end)()
            opened = content(await opening)
        assert (opened["session"]["state"], opened["session"]["ending"]) == ("closed", ending)
        assert await states(stack) == [("closed", ending)]
        if answering:
            assert "the session ended" in opened["first_answer"]["note"]
        else:
            assert (opened["first_error"]["status"], opened["first_error"]["code"]) == (404, "not_found")
            assert "may have done the work" in opened["first_error"]["detail"]
        assert held.stops == 1


async def test_a_repeated_open_answers_its_session_and_sends_nothing(make_engine: EngineFactory) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        ask = {"app": APP, "first_call": SUBMIT, "operation_ref": "cat-1"}
        first = content(await _call(stack, token, "open_session", ask))
        again = content(await _call(stack, token, "open_session", ask))
        assert again["session"] == first["session"] and (first["replayed"], again["replayed"]) == (
            False,
            True,
        )
        assert again["first_answer"] is None and "may have sent its own" in again["note"]
        assert sent(held) == [("POST", "/generate")]
        changed = await _call(stack, token, "open_session", ask | {"keepalive_path": "/ping"})
        assert (body(changed)["status"], body(changed)["code"]) == (409, "operation_conflict")


async def test_an_answer_over_the_cap_says_where_to_read_it(make_engine: EngineFactory) -> None:
    long = ScriptedReply(parts=(b"12345", b"67890"))
    held = ScriptedReservation(replies=[long, long, ScriptedReply(parts=(b"1234", b"5678"))])
    async with serving_sessions(make_engine, held, mcp_max_result_bytes=8) as (stack, token):
        opened = content(await _call(stack, token, "open_session", {"app": APP}))
        assert opened["first_answer"] is opened["first_error"] is None
        session_id = opened["session"]["id"]
        call = {"session_id": session_id, "method": "GET", "path": "/result", "query": "full=1"}
        over = await _call(stack, token, "call_session", call)
        note = content(over)["note"]
        assert content(over)["size_bytes"] is None and len(over.content) == 1  # the summary alone
        target = f"/v1/sessions/{session_id}/app/result?full=1"
        assert "LPB_MCP_MAX_RESULT_BYTES (8)" in note and f"GET {target}" in note
        assert "a credential the REST API accepts" in note and "MCP sign-in may not be one" in note
        assert "second time" not in note
        whole = await stack.rest.get(target, headers={"Authorization": f"Bearer {token}"})
        assert whole.content == b"1234567890"  # the note's route has it all
        assert content(await _call(stack, token, "call_session", call))["size_bytes"] == 8  # the cap itself
        held.replies.append(long)
        posted = await _call(stack, token, "call_session", call | {"method": "POST"})
        assert "second time" in content(posted)["note"]


async def test_an_answer_without_an_end_is_cut_and_does_not_hold_the_session(
    make_engine: EngineFactory,
) -> None:
    endless = ScriptedReply(headers=(("content-type", "text/event-stream"),), held=asyncio.Event())
    held = ScriptedReservation(replies=[endless])
    async with serving_sessions(make_engine, held) as (stack, token):
        session = content(await _call(stack, token, "open_session", {"app": APP}))["session"]
        call = {"session_id": session["id"], "method": "GET", "path": "/events", "timeout_s": 0.05}
        cut = await _call(stack, token, "call_session", call)
        assert cut.is_error and (body(cut)["status"], body(cut)["code"]) == (502, "session_app_unavailable")
        assert "0.05 s" in body(cut)["detail"] and "still open" in body(cut)["detail"]
        (live,) = stack.engine.sessions._live.values()  # type: ignore[attr-defined]
        assert live.in_flight == 0  # else no idle ending would come, and no keepalive be sent


async def test_an_open_whose_client_leaves_during_its_first_call_closes_the_session(
    make_engine: EngineFactory,
) -> None:
    """Its caller was never told the id: nobody else would close it before max_duration_s."""
    reached, stopped = asyncio.Event(), asyncio.Event()

    class Held(ScriptedReservation):
        async def forward(self, request: ProxiedRequest) -> Any:
            reached.set()
            await asyncio.Event().wait()

        async def stop(self) -> None:
            await super().stop()
            stopped.set()

    async with serving_sessions(make_engine, Held()) as (stack, token):
        ask = {"app": APP, "first_call": SUBMIT, "keepalive_path": "/status"}
        asking = asyncio.create_task(_call(stack, token, "open_session", ask))
        async with asyncio.timeout(5):
            await reached.wait()
            (live,) = stack.engine.sessions._live.values()  # type: ignore[attr-defined]
            asking.cancel()  # the client's connection drops, which cancels its tool call
            await stopped.wait()
            await live.watcher
        assert await states(stack) == [("closed", "closed")]


async def test_a_first_call_that_breaks_unexpectedly_closes_the_session(make_engine: EngineFactory) -> None:
    """The SDK answers a generic failure, which names no session: it is not left open and paid for."""

    class Broken(ScriptedReservation):
        async def forward(self, request: ProxiedRequest) -> Any:
            raise RuntimeError("a defect")

    held = Broken()
    async with serving_sessions(make_engine, held) as (stack, token):
        broken = await _call(stack, token, "open_session", {"app": APP, "first_call": SUBMIT})
        assert broken.is_error
        await until_closed(stack)
        assert held.stops == 1


async def test_sessions_are_listed_page_by_page(make_engine: EngineFactory) -> None:
    async with serving_sessions(
        make_engine, ScriptedReservation(session_id="s-1"), ScriptedReservation(session_id="s-2")
    ) as (stack, token):
        opened = [content(await _call(stack, token, "open_session", {"app": APP})) for _ in range(2)]
        first = content(await _call(stack, token, "list_sessions", {"limit": 1}))
        second = content(
            await _call(stack, token, "list_sessions", {"limit": 1, "cursor": first["next_cursor"]})
        )
        found = {session["id"] for page in (first, second) for session in page["sessions"]}
        assert found == {each["session"]["id"] for each in opened}
        third = await _call(stack, token, "open_session", {"app": APP})  # two at once for one actor
        assert (body(third)["status"], body(third)["code"]) == (503, "no_capacity")


@pytest.mark.parametrize("tool", ["open_session", "call_session", "close_session"])
async def test_a_reader_opens_uses_and_closes_nothing(make_engine: EngineFactory, tool: str) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        reader = await key(stack.engine, "reader", permissions=["jobs.read"])
        session = content(await _call(stack, token, "open_session", {"app": APP}))["session"]
        named = {"session_id": session["id"]}
        arguments: dict[str, Any] = {
            "open_session": {"app": APP},
            "call_session": named | {"method": "GET", "path": "/x"},
            "close_session": named,
        }[tool]
        refused = await _call(stack, reader, tool, arguments)
        assert (body(refused)["status"], body(refused)["code"]) == (403, "access_denied")
        assert held.forwarded == [] and await states(stack) == [("open", None)]


async def test_run_job_names_the_session_tool_for_a_persistent_app(make_engine: EngineFactory) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        refused = await _call(stack, token, "run_job", {"app": APP})
        answered = body(refused)
        assert (answered["status"], answered["kind"]) == (404, "no_offering")
        assert "open_session" in answered["job"]["failure"]["message"]
        assert answered["job"]["attempts"] == [] and held.signed is None  # unpaid


# -- a session nobody was told of (review of #365) ---------------------------------------------------------


@pytest.fixture
def serving_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    """A uvicorn that ended in this process, as another test's did, leaves the SSE library believing that
    the server is on its way out, and it then ends every stream at its first byte."""
    monkeypatch.setattr(AppStatus, "should_exit", False)


async def post(
    stack: Stack,
    token: str,
    arguments: dict[str, Any],
    *,
    leaves: str,
    version: str = LATEST_HANDSHAKE_VERSION,
) -> bytes:
    """``open_session`` straight through ASGI, as a server passes it on, from a client that ``leaves``:
    "never"; "told", when the server reports it gone as the answer is about to be written; "broken", when
    the write itself fails."""
    call: dict[str, Any] = {"name": "open_session", "arguments": arguments}
    if version == LATEST_MODERN_VERSION:  # the SDK answers it by another path
        call["_meta"] = {PROTOCOL_VERSION_META_KEY: version, CLIENT_CAPABILITIES_META_KEY: {}}
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}).encode()
    received, gone = False, asyncio.Event()
    got = b""

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": request, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        nonlocal got
        body = message.get("body", b"")
        if b"proxy_path" in body and leaves != "never":
            if leaves == "told":
                gone.set()
                await asyncio.sleep(1)  # cancelled: the SDK ends the response of a client that has gone
            raise OSError("client went away")
        got += body

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "path": "/mcp", "raw_path": b"/mcp", "query_string": b"", "root_path": "",
        "scheme": "http", "server": ("engine", 80), "client": ("127.0.0.1", 1),
        "headers": [
            (b"host", b"engine"), (b"authorization", f"Bearer {token}".encode()),
            (b"content-type", b"application/json"), (b"accept", b"application/json, text/event-stream"),
            (b"mcp-protocol-version", version.encode()), (b"mcp-method", b"tools/call"),
            (b"mcp-name", b"open_session"),
        ],
    }  # fmt: skip
    app: Any = stack.app
    with contextlib.suppress(OSError):
        await app(scope, receive, send)
    return got


@pytest.mark.usefixtures("serving_sse")
@pytest.mark.parametrize("first_call", [None, SUBMIT])
@pytest.mark.parametrize("leaves", ["told", "broken"])
@pytest.mark.parametrize("version", [LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION])
async def test_an_open_whose_answer_was_not_sent_closes_the_session(
    make_engine: EngineFactory, first_call: dict[str, Any] | None, leaves: str, version: str
) -> None:
    """Also with nothing left to wait for: the tool has returned when the client is found gone."""
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        ask = {"app": APP, "first_call": first_call, "keepalive_path": "/status"}
        await post(stack, token, ask, leaves=leaves, version=version)
        await until_closed(stack)
        assert held.stops == 1


@pytest.mark.usefixtures("serving_sse")
@pytest.mark.parametrize("version", [LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION])
async def test_an_open_whose_answer_was_sent_leaves_the_session_open(
    make_engine: EngineFactory, version: str
) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        ask = {"app": APP, "operation_ref": "cat", "keepalive_path": "/status"}
        assert b"proxy_path" in await post(stack, token, ask, leaves="never", version=version)
        await post(stack, token, ask, leaves="broken")  # a repeat's own client left: the first one's has it
        await asyncio.sleep(0.05)
        assert await states(stack) == [("open", None)] and held.stops == 0


class Slow(ScriptedReservation):
    """Its app holds the first request until ``finish``."""

    def __init__(self) -> None:
        super().__init__()
        self.reached, self.finish = asyncio.Event(), asyncio.Event()

    async def forward(self, request: ProxiedRequest) -> Any:
        if request.path == SUBMIT["path"]:
            self.reached.set()
            await self.finish.wait()
        return await super().forward(request)


@pytest.mark.parametrize("known_by", ["repeat", "use"])
async def test_a_session_another_call_has_the_id_of_is_not_closed_when_the_first_client_leaves(
    make_engine: EngineFactory, known_by: str
) -> None:
    held = Slow()
    async with serving_sessions(make_engine, held) as (stack, token):
        ask = {"app": APP, "first_call": SUBMIT, "operation_ref": "cat", "keepalive_path": "/status"}
        first = asyncio.create_task(_call(stack, token, "open_session", ask))
        await asyncio.wait_for(held.reached.wait(), 5)
        if known_by == "repeat":
            again = content(await _call(stack, token, "open_session", ask))
            assert again["replayed"] is True
            session_id = again["session"]["id"]
        else:
            session_id = content(await _call(stack, token, "list_sessions", {}))["sessions"][0]["id"]
        call = {"session_id": session_id, "method": "GET", "path": "/status"}
        content(await _call(stack, token, "call_session", call))
        first.cancel()
        await asyncio.sleep(0.05)
        assert content(await _call(stack, token, "call_session", call))["status_code"] == 200
        assert held.stops == 0


async def test_a_refused_use_does_not_keep_a_session_nobody_was_told_of(make_engine: EngineFactory) -> None:
    """A key that only reads lists the id, but may neither use the session nor close it."""
    held = Slow()
    async with serving_sessions(make_engine, held) as (stack, token):
        reader = await key(stack.engine, "alice", ["jobs.read"])
        ask = {"app": APP, "first_call": SUBMIT, "keepalive_path": "/status"}
        first = asyncio.create_task(_call(stack, token, "open_session", ask))
        await asyncio.wait_for(held.reached.wait(), 5)
        session_id = content(await _call(stack, reader, "list_sessions", {}))["sessions"][0]["id"]
        call = {"session_id": session_id, "method": "GET", "path": "/status"}
        assert body(await _call(stack, reader, "call_session", call))["status"] == 403
        assert await states(stack) == [("open", None)]  # the first call still waits for the app
        first.cancel()
        await until_closed(stack)
        assert held.stops == 1


async def test_a_use_refused_as_its_client_leaves_does_not_keep_the_session(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call is cancelled after the refusal and before it has read it."""
    held, refused = Slow(), asyncio.Event()

    async def cancelled_first(_: object, work: asyncio.Future[Any]) -> None:
        await asyncio.wait({work})
        refused.set()
        raise asyncio.CancelledError

    async with serving_sessions(make_engine, held) as (stack, token):
        reader = await key(stack.engine, "alice", ["jobs.read"])
        ask = {"app": APP, "first_call": SUBMIT, "keepalive_path": "/status"}
        first = asyncio.create_task(_call(stack, token, "open_session", ask))
        await asyncio.wait_for(held.reached.wait(), 5)
        session_id = content(await _call(stack, reader, "list_sessions", {}))["sessions"][0]["id"]
        call = {"session_id": session_id, "method": "GET", "path": "/status"}
        with monkeypatch.context() as patched:
            patched.setattr(session_tools, "with_liveness", cancelled_first)
            use = asyncio.create_task(_call(stack, reader, "call_session", call))
            await asyncio.wait_for(refused.wait(), 5)
        use.cancel()
        first.cancel()
        await until_closed(stack)
        assert held.stops == 1 and sent(held) == []


@pytest.mark.parametrize("reader_first", [True, False])
async def test_a_session_is_closed_as_its_opener_and_not_as_whoever_joined_first(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch, reader_first: bool
) -> None:
    """Two keys of one actor under one reference: the one that only reads is refused, and may not close."""
    held, asked, refuse = Slow(), asyncio.Event(), asyncio.Event()
    async with serving_sessions(make_engine, held) as (stack, token):
        reader = await key(stack.engine, "alice", ["jobs.read"])
        opens = stack.engine.sessions.open

        async def checked_late(actor: ActorContext, request: SessionRequest) -> Session:
            if "jobs.run" not in actor.permissions:
                asked.set()
                await refuse.wait()
            return await opens(actor, request)

        monkeypatch.setattr(stack.engine.sessions, "open", checked_late)
        ask = {"app": APP, "first_call": SUBMIT, "operation_ref": "cat", "keepalive_path": "/status"}
        calls = {}
        for who, reached in [(reader, asked), (token, held.reached)][:: 1 if reader_first else -1]:
            calls[who] = asyncio.create_task(_call(stack, who, "open_session", ask))
            await asyncio.wait_for(reached.wait(), 5)
        refuse.set()
        assert body(await calls[reader])["status"] == 403
        assert await states(stack) == [("open", None)]
        calls[token].cancel()
        await until_closed(stack)
        assert held.stops == 1


async def test_a_session_is_not_closed_under_a_call_that_uses_it(make_engine: EngineFactory) -> None:
    held, using = Slow(), {"method": "POST", "path": SUBMIT["path"]}
    async with serving_sessions(make_engine, held) as (stack, token):
        first = asyncio.create_task(_call(stack, token, "open_session", {"app": APP, "first_call": SUBMIT}))
        await asyncio.wait_for(held.reached.wait(), 5)
        held.reached.clear()
        session_id = content(await _call(stack, token, "list_sessions", {}))["sessions"][0]["id"]
        use = asyncio.create_task(_call(stack, token, "call_session", {"session_id": session_id, **using}))
        await asyncio.wait_for(held.reached.wait(), 5)  # the app has it, and has not answered
        first.cancel()
        await asyncio.sleep(0.05)
        held.finish.set()
        assert content(await use)["status_code"] == 200
        assert await states(stack) == [("open", None)] and held.stops == 0


def test_being_told_of_a_session_does_not_keep_the_one_that_replaced_it() -> None:
    """A repeat is answered with a session that then reaches no runner, so another call under the same
    reference opens a new one: who has the first one's id cannot close the second."""
    closed: list[UUID] = []
    openings = Openings(lambda _, session_id: closed.append(session_id))
    replaced, replacement = uuid4(), uuid4()
    repeat, again = openings.join(ALICE, "cat"), openings.join(ALICE, "cat")
    again.opened = Opened(ALICE, replacement)
    openings.leave(repeat, replaced)
    openings.leave(again, None)
    assert closed == [replacement]


class Reserving:
    """The network answers a reserve it was paid for only at ``finish``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reached, self.finish = asyncio.Event(), asyncio.Event()
        reserve = ScriptedReservations.reserve

        async def held(transport: ScriptedReservations, *args: Any, **kwargs: Any) -> ScriptedReservation:
            self.reached.set()
            await self.finish.wait()
            return await reserve(transport, *args, **kwargs)

        monkeypatch.setattr(ScriptedReservations, "reserve", held)


async def test_a_client_that_leaves_during_the_reserve_leaves_no_runner_held(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The network's answer names the address the stop is sent to: a reserve cut short stops nothing."""
    held, network = ScriptedReservation(), Reserving(monkeypatch)
    async with serving_sessions(make_engine, held) as (stack, token):
        ask = {"app": APP, "first_call": SUBMIT, "operation_ref": "cat", "keepalive_path": "/status"}
        first = asyncio.create_task(_call(stack, token, "open_session", ask))
        await asyncio.wait_for(network.reached.wait(), 5)
        first.cancel()
        await asyncio.sleep(0.05)
        assert await states(stack) == [("opening", None)]
        network.finish.set()
        await until_closed(stack)
        assert held.stops == 1 and sent(held) == []  # nobody is there to read the first answer


async def test_a_session_a_repeat_was_told_of_during_the_reserve_stays_open(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    held, network = ScriptedReservation(), Reserving(monkeypatch)
    async with serving_sessions(make_engine, held) as (stack, token):
        ask = {"app": APP, "operation_ref": "cat", "keepalive_path": "/status"}
        first = asyncio.create_task(_call(stack, token, "open_session", ask))
        await asyncio.wait_for(network.reached.wait(), 5)
        again = content(await _call(stack, token, "open_session", ask))
        assert (again["replayed"], again["session"]["state"]) == (True, "opening")
        first.cancel()
        await asyncio.sleep(0.05)
        network.finish.set()
        await asyncio.sleep(0.05)
        call = {"session_id": again["session"]["id"], "method": "GET", "path": "/status"}
        assert content(await _call(stack, token, "call_session", call))["status_code"] == 200
        assert held.stops == 0


async def test_a_reserve_that_fails_after_its_client_left_ends_as_any_other(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = Reserving(monkeypatch)
    refused = RunnerCallError("http", "no", status_code=500, payment_sent=True)
    async with serving_sessions(make_engine, refused) as (stack, token):
        first = asyncio.create_task(_call(stack, token, "open_session", {"app": APP}))
        await asyncio.wait_for(network.reached.wait(), 5)
        first.cancel()
        network.finish.set()
        async with asyncio.timeout(5):
            while await states(stack) != [("failed", "open_failed")]:  # noqa: ASYNC110  # nothing tells it
                await asyncio.sleep(0.01)


async def test_a_reserve_nobody_waits_for_does_not_hold_up_the_engines_stop(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = Reserving(monkeypatch)  # which never answers
    async with asyncio.timeout(5):
        async with serving_sessions(make_engine, ScriptedReservation()) as (stack, token):
            first = asyncio.create_task(_call(stack, token, "open_session", {"app": APP}))
            await network.reached.wait()
            first.cancel()
            await asyncio.sleep(0.05)
        assert await states(stack) == [("failed", "open_failed")]


@pytest.mark.usefixtures("serving_sse")
async def test_the_last_of_the_calls_that_told_nobody_closes_the_session(make_engine: EngineFactory) -> None:
    held = Slow()
    async with serving_sessions(make_engine, held) as (stack, token):
        ask = {"app": APP, "first_call": SUBMIT, "operation_ref": "cat"}
        first = asyncio.create_task(post(stack, token, ask, leaves="broken"))
        await asyncio.wait_for(held.reached.wait(), 5)
        await post(stack, token, ask, leaves="broken")  # the repeat's answer was not sent either
        assert await states(stack) == [("open", None)]  # the first may still tell its client
        held.finish.set()
        await first
        await until_closed(stack)


@pytest.mark.parametrize("said", [b'{"a": "\\ud800"}', b"[" * 250 + b"]" * 250, b"[" * 5000 + b"]" * 5000])
async def test_json_that_cannot_be_written_back_is_text_with_a_note(
    make_engine: EngineFactory, said: bytes
) -> None:
    """It broke the answer that names the session, which stayed open and paid for."""
    reply = ScriptedReply(headers=JSON, parts=(said,))
    async with serving_sessions(make_engine, ScriptedReservation(replies=[reply])) as (stack, token):
        opened = await _call(stack, token, "open_session", {"app": APP, "first_call": SUBMIT})
        first = content(opened)["first_answer"]
        assert first["data"] is None and "cannot be written back" in first["note"]
        block = opened.content[1]
        assert isinstance(block, TextContent) and block.text.encode() == said
        assert await states(stack) == [("open", None)]


# -- the answer, and what the client is told to do next (review of #365) ------------------------------------


async def test_both_tools_say_that_they_are_still_running(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calls, "PROGRESS_INTERVAL_S", 0.01)
    held = Slow()
    heard: list[str | None] = []

    async def listen(progress: float, total: float | None, message: str | None) -> None:
        heard.append(message)

    async def answered(client: Any, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        heard.clear()
        held.reached.clear()
        held.finish.clear()
        asking = asyncio.create_task(client.call_tool(tool, arguments, progress_callback=listen))
        await asyncio.wait_for(held.reached.wait(), 5)
        await asyncio.sleep(0.05)  # some notices; this transport hands them over with the answer
        held.finish.set()
        answer = content(await asking)
        assert heard and heard[0] == "running, 0.01s"
        return answer

    async with serving_sessions(make_engine, held) as (stack, token), stack.connect(token) as client:
        opened = await answered(client, "open_session", {"app": APP, "first_call": SUBMIT})
        assert opened["first_answer"]["status_code"] == 200
        call = {"session_id": opened["session"]["id"], **SUBMIT}
        assert (await answered(client, "call_session", call))["status_code"] == 200


async def test_a_cancelled_call_session_lets_go_of_the_session(make_engine: EngineFactory) -> None:
    held = Slow()
    async with serving_sessions(make_engine, held) as (stack, token):
        session = content(await _call(stack, token, "open_session", {"app": APP}))["session"]
        call = {"session_id": session["id"], **SUBMIT}
        asking = asyncio.create_task(_call(stack, token, "call_session", call))
        await asyncio.wait_for(held.reached.wait(), 5)
        (live,) = stack.engine.sessions._live.values()  # type: ignore[attr-defined]
        assert live.in_flight == 1
        asking.cancel()
        async with asyncio.timeout(5):
            while live.in_flight:  # noqa: ASYNC110  # nothing tells it
                await asyncio.sleep(0.01)
        assert await states(stack) == [("open", None)]


async def test_an_answer_the_sessions_end_cut_off_says_so(make_engine: EngineFactory) -> None:
    begun = asyncio.Event()

    class Announced(ScriptedReservation):
        async def forward(self, request: ProxiedRequest) -> Any:
            begun.set()
            return await super().forward(request)

    half = ScriptedReply(headers=JSON, parts=(b'{"state": "',), held=asyncio.Event())
    async with serving_sessions(make_engine, Announced(replies=[half])) as (stack, token):
        session = content(await _call(stack, token, "open_session", {"app": APP}))["session"]
        named = {"session_id": session["id"]}
        call = named | {"method": "GET", "path": "/result"}
        reading = asyncio.create_task(_call(stack, token, "call_session", call))
        await asyncio.wait_for(begun.wait(), 5)
        content(await _call(stack, token, "close_session", named))
        cut = content(await reading)
        assert (cut["status_code"], cut["size_bytes"], cut["data"]) == (200, 11, None)
        assert "the session ended" in cut["note"] and "may not be all" in cut["note"]


async def test_a_request_the_app_may_have_acted_on_is_checked_and_not_sent_again(
    make_engine: EngineFactory,
) -> None:
    def endless() -> ScriptedReply:
        return ScriptedReply(held=asyncio.Event())

    def broken() -> ScriptedReply:
        return ScriptedReply(parts=(b"a", SessionAppUnavailable("the session's app broke off its answer")))

    unreached = SessionAppUnavailable("the session's app could not be reached")
    dropped = SessionAppUnavailable("the session's app gave no answer", may_have_acted=True)
    held = ScriptedReservation(
        replies=[endless(), endless(), endless(), broken(), broken(), dropped, unreached]
    )
    async with serving_sessions(make_engine, held) as (stack, token):
        first = SUBMIT | {"timeout_s": 0.05}
        opened = content(await _call(stack, token, "open_session", {"app": APP, "first_call": first}))
        assert opened["first_error"]["recovery"] == "check"
        advice = []
        for method in ("POST", "GET", "POST", "GET", "POST", "POST"):
            call = {"session_id": opened["session"]["id"], "method": method, "path": "/x", "timeout_s": 0.05}
            failed = await _call(stack, token, "call_session", call)
            assert failed.is_error and body(failed)["code"] == "session_app_unavailable"
            advice.append(body(failed)["recovery"])
        assert advice == ["check", "retry", "check", "retry", "check", "retry"]  # the last never reached it


async def test_a_repeat_after_the_session_ended_says_that_a_new_reference_is_needed(
    make_engine: EngineFactory,
) -> None:
    async with serving_sessions(make_engine, ScriptedReservation()) as (stack, token):
        ask = {"app": APP, "first_call": SUBMIT, "operation_ref": "cat"}
        session = content(await _call(stack, token, "open_session", ask))["session"]
        content(await _call(stack, token, "close_session", {"session_id": session["id"]}))
        again = content(await _call(stack, token, "open_session", ask))
        assert (again["replayed"], again["session"]["state"]) == (True, "closed")
        assert "has ended (closed)" in again["note"] and "new operation_ref" in again["note"]
        assert "paid for" in again["note"] and "call_session" not in again["note"]
        assert "may have sent its own" in again["note"]  # the app may have done the work already


def test_a_repeat_while_the_session_opens_says_to_wait() -> None:
    now = datetime.now(UTC)
    opening = Session(
        id=uuid4(), job_id=uuid4(), tenant_id="default", actor_id="alice", app=APP, state="opening",
        proxy_path="/x", created_at=now, opened_at=None, closed_at=None,
    )  # fmt: skip
    note = session_tools._of_a_repeat(opening, True)
    assert "Use get_session until it is open" in note and "may have sent its own" in note
    failed = opening.model_copy(update={"state": "failed", "ending": "open_failed"})
    assert "may have" not in session_tools._of_a_repeat(failed, True)  # no app was reached


@pytest.mark.parametrize(
    ("keepalive", "open_until", "ending"), [("/healthz", 3600, "max_duration"), (None, 30, "idle")]
)
async def test_a_stream_that_bypasses_the_engine_lasts_as_long_as_its_keepalive_holds_it(
    make_engine: EngineFactory,
    loop_time: LoopTime,  # noqa: F811
    keepalive: str | None,
    open_until: int,
    ending: str,
) -> None:
    """WebRTC media goes peer to peer: after its offer the engine sees no traffic at all."""
    held = ScriptedReservation(keepalive=keepalive, replies=[app_says(200, {"sdp": "answer"})])
    async with serving_sessions(make_engine, held) as (stack, token):
        offer = {"method": "POST", "path": "/offer", "payload": {"sdp": "offer"}}
        ask = {"app": APP, "first_call": offer, "max_duration_s": 3600}
        opened = content(await _call(stack, token, "open_session", ask))
        assert opened["first_answer"]["data"] == {"sdp": "answer"}
        watcher = watcher_of(stack.engine.sessions, UUID(opened["session"]["id"]))
        loop_time.advance(open_until - 5)
        await settled()
        assert not watcher.done() and held.stops == 0
        loop_time.advance(10)
        assert (await asyncio.wait_for(watcher, 2)).ending == ending
        assert held.stops == 1


async def test_an_engine_with_a_lower_idle_limit_opens_sessions(make_engine: EngineFactory) -> None:
    engine, _ = await session_engine(make_engine, [ScriptedReservation()], session_max_idle_s=20)
    async with serving(engine, session_max_idle_s=20) as stack:
        opened = content(await _call(stack, await key(engine, "alice"), "open_session", {"app": APP}))
        assert opened["session"]["idle_timeout_s"] == 20


async def test_a_compressed_answer_is_a_blob_and_named(make_engine: EngineFactory) -> None:
    packed = gzip.compress(b'{"state": "done"}')
    reply = ScriptedReply(headers=(*JSON, ("content-encoding", "gzip")), parts=(packed,))
    async with serving_sessions(make_engine, ScriptedReservation(replies=[reply])) as (stack, token):
        opened = await _call(stack, token, "open_session", {"app": APP, "first_call": SUBMIT})
        first = content(opened)["first_answer"]
        assert first["data"] is None and "compressed its answer (gzip)" in first["note"]
        blob = opened.content[1]
        assert isinstance(blob, EmbeddedResource) and isinstance(blob.resource, BlobResourceContents)
        assert base64.b64decode(blob.resource.blob) == packed


async def test_a_refused_argument_is_named_and_never_quoted(make_engine: EngineFactory) -> None:
    """Whether the schema refuses it or the tool does, the answer is the same and names the field."""
    held = ScriptedReservation()
    get = {"method": "GET", "path": "/x"}
    named = get | {"session_id": "00000000-0000-4000-8000-000000000000"}
    cases: list[tuple[str, dict[str, Any], str]] = [
        ("open_session", {"app": APP, "max_duration_s": "secret"}, "max_duration_s"),
        ("open_session", {"app": APP, "max_duration_s": 0}, "max_duration_s"),
        ("open_session", {"app": APP, "first_call": "secret"}, "request"),
        ("open_session", {"app": APP, "first_call": get | {"timeout_s": "secret"}}, "timeout_s"),
        ("open_session", {"app": APP, "first_call": get | {"method": "secret"}}, "method"),
        ("open_session", {"app": APP, "first_call": get | {"payload": "secret"}}, "payload"),
        ("call_session", named | {"timeout_s": "secret"}, "timeout_s"),
        ("call_session", named | {"timeout_s": 3601}, "timeout_s"),
        ("call_session", named | {"method": "secret"}, "method"),
        ("call_session", named | {"payload": "secret"}, "payload"),
        *(  # text the tool itself reads
            (tool, more | {"session_id": "secret"}, "session_id")
            for tool, more in (("call_session", get), ("get_session", {}), ("close_session", {}))
        ),
        ("list_sessions", {"cursor": "secret\x00"}, "cursor"),
        *(("list_sessions", {"limit": bad}, "limit") for bad in ("secret", ["secret"], "null", 0, 501)),
        *(
            (tool, valid | {field: {"a": "secret"}}, field)  # not text
            for tool, valid, fields in (
                ("open_session", {"app": APP}, ("app", "keepalive_path", "operation_ref")),
                (
                    "call_session",
                    named,
                    ("session_id", "path", "query", "raw_body_base64", "content_type"),
                ),
                ("get_session", {}, ("session_id",)),
                ("list_sessions", {}, ("cursor",)),
                ("close_session", {}, ("session_id",)),
            )
            for field in fields
        ),
    ]
    async with serving_sessions(make_engine, held) as (stack, token):
        for tool, arguments, field in cases:
            refused = await _call(stack, token, tool, arguments)
            assert refused.is_error and "secret" not in refused.model_dump_json(), arguments
            assert (body(refused)["code"], body(refused)["fields"]) == ("invalid_arguments", [field])
        assert held.signed is None
        async with stack.connect(token) as client:
            tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
    duration = tools["open_session"]["properties"]["max_duration_s"]
    assert (duration["type"], duration["exclusiveMinimum"], duration["default"]) == ("integer", 0, 600)
    call, null = tools["open_session"]["properties"]["first_call"]["anyOf"]
    assert call["required"] == ["method", "path"] and null == {"type": "null"}
    method = tools["call_session"]["properties"]["method"]
    assert method["enum"] == ["GET", "POST", "PUT", "PATCH", "DELETE"]
    assert tools["call_session"]["required"] == ["session_id", "method", "path"]
    assert tools["call_session"]["properties"]["path"]["type"] == "string"
    limit = tools["list_sessions"]["properties"]["limit"]
    assert (limit["type"], limit["minimum"], limit["maximum"], limit["default"]) == ("integer", 1, 500, 20)


@pytest.mark.parametrize(
    ("engine_limit", "longest", "default"),
    [(86_400, 3600, 600), (1800, 1800, 600), (300, 300, 300)],  # the engine's own limit when it is lower
)
async def test_a_session_over_mcp_is_asked_for_no_longer_than_its_ceiling(
    make_engine: EngineFactory, engine_limit: int, longest: int, default: int
) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held, session_max_duration_s=engine_limit) as (stack, token):
        async with stack.connect(token) as client:
            tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
        listed = tools["open_session"]["properties"]["max_duration_s"]
        assert (listed.get("maximum"), listed["default"]) == (longest, default)
        assert f"at most {longest}" in listed["description"]
        over = await _call(stack, token, "open_session", {"app": APP, "max_duration_s": longest + 1})
        assert over.is_error and str(longest + 1) not in over.model_dump_json()
        assert (body(over)["code"], body(over)["fields"]) == ("invalid_arguments", ["max_duration_s"])
        assert await states(stack) == [] and held.signed is None  # nothing reserved, nothing paid
        opened = content(await _call(stack, token, "open_session", {"app": APP, "max_duration_s": longest}))
        assert opened["session"]["max_duration_s"] == longest


async def test_a_page_of_sessions_is_as_long_as_its_limit(make_engine: EngineFactory) -> None:
    held = [ScriptedReservation(session_id=f"s-{n}") for n in range(2)]
    async with serving_sessions(make_engine, *held) as (stack, token):
        for _ in held:
            content(await _call(stack, token, "open_session", {"app": APP}))
        for limit in (1, "1"):  # a number written as text is one, as for every tool
            page = content(await _call(stack, token, "list_sessions", {"limit": limit}))
            rest = {"limit": 500, "cursor": page["next_cursor"]}
            last = content(await _call(stack, token, "list_sessions", rest))
            assert (len(page["sessions"]), len(last["sessions"]), last["next_cursor"]) == (1, 1, None)


@pytest.mark.parametrize("text", ["null", "[1]", '{"a": 1}'])
async def test_a_reference_that_reads_as_json_opens_one_session(
    make_engine: EngineFactory, text: str
) -> None:
    """The SDK reads an argument as JSON unless its type is exactly text: the reference was dropped, and
    its repeat paid for a second session."""
    held = [ScriptedReservation(session_id=f"s-{n}") for n in range(2)]
    async with serving_sessions(make_engine, *held) as (stack, token):
        ask = {"app": APP, "operation_ref": text}
        first = content(await _call(stack, token, "open_session", ask))
        again = content(await _call(stack, token, "open_session", ask))
        assert (first["replayed"], again["replayed"]) == (False, True)
        assert first["session"]["id"] == again["session"]["id"]
        assert len(content(await _call(stack, token, "list_sessions", {}))["sessions"]) == 1
        assert held[0].signed is not None and held[1].signed is None  # one reserve, one payment


async def test_a_keepalive_path_that_reads_as_json_is_refused_before_the_reserve(
    make_engine: EngineFactory,
) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        for text in ("null", "[1]"):
            ask = {"app": APP, "keepalive_path": text}
            refused = body(await _call(stack, token, "open_session", ask))
            assert (refused["code"], refused["fields"]) == ("invalid_arguments", ["keepalive_path"])
            assert "start" in refused["messages"][0]  # the path rule's words: it was read as text
        assert held.signed is None


async def test_text_that_reads_as_json_reaches_the_app_as_text(make_engine: EngineFactory) -> None:
    held = ScriptedReservation()
    async with serving_sessions(make_engine, held) as (stack, token):
        opened = content(await _call(stack, token, "open_session", {"app": APP}))
        call = {"session_id": opened["session"]["id"], "method": "POST", "path": "/x"}
        raw = {"raw_body_base64": "null", "content_type": "text/plain"}
        content(await _call(stack, token, "call_session", call | raw))
        assert held.forwarded[-1].body == base64.b64decode("null") != b""
        content(await _call(stack, token, "call_session", call | {"payload": {}, "content_type": "null"}))
        assert ("content-type", "null") in held.forwarded[-1].headers
        for text in ("null", "[1]"):
            content(await _call(stack, token, "call_session", call | {"query": text}))
            assert held.forwarded[-1].query == text


async def test_a_cursor_that_reads_as_json_is_refused_and_a_null_one_is_none(
    make_engine: EngineFactory,
) -> None:
    async with serving_sessions(make_engine, ScriptedReservation()) as (stack, token):
        nothing = {"keepalive_path": None, "operation_ref": None, "first_call": None}
        content(await _call(stack, token, "open_session", {"app": APP} | nothing))
        assert len(content(await _call(stack, token, "list_sessions", {"cursor": None}))["sessions"]) == 1
        for tool in ("list_sessions", "list_jobs"):
            for text in ("null", "[1]"):
                refused = await _call(stack, token, tool, {"cursor": text})
                assert refused.is_error and body(refused)["status"] in (400, 422), (tool, text)


async def test_a_request_that_is_over_already_did_not_send_its_answer() -> None:
    delivery = Delivery(None, None)  # type: ignore[arg-type]
    delivery.close()
    settled: list[bool] = []
    delivery.when_sent("an id", settled.append)
    assert settled == [False]
