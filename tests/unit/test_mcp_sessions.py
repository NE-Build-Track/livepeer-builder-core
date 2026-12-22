"""D73 as amended (22 December 2026): persistent apps over MCP. The session tools call the engine's session
service, as REST's session routes do, so what is tested here is the adapter: the whole journey of an app
that is submitted to and then polled, a first request sent with the open, answers over the cap or without
an end, errors, and that no call leaves a session open that its caller was never told of. Who reaches a
session is in ``test_isolation_sweep.py``."""

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import pytest
from mcp_types import CallToolResult, ImageContent

from livepeer_builder.contracts import ProxiedRequest
from livepeer_builder.errors import RunnerCallError, SessionAppUnavailable
from livepeer_builder.testing import ScriptedReply, ScriptedReservation
from tests.conftest import EngineFactory
from tests.unit.test_mcp import Stack, _call, body, key, serving
from tests.unit.test_sessions import ALICE, APP, session_engine

JSON = (("content-type", "application/json"),)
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
    assert (submitted.method, submitted.path, submitted.headers) == ("POST", "/generate", JSON)
    assert json.loads(submitted.body) == SUBMIT["payload"]
    assert (polled.query, polled.body, polled.headers) == ("a=1&b=%2F", b"", ())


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
    assert (request.body, request.headers) == (b"\x00\x01", (("content-type", "audio/wav"),))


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
        too_long = await _call(stack, token, "open_session", {"app": APP, "max_duration_s": 10**6})
        assert (body(too_long)["status"], body(too_long)["code"]) == (400, "invalid_request")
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
        assert again["first_answer"] is None and "not sent" in again["note"]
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
        assert broken.is_error and held.stops == 1
        assert await states(stack) == [("closed", "closed")]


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
