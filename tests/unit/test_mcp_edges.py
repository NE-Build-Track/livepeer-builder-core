"""ISS-30: the MCP adapter's edges, beside the journey in ``test_mcp.py``.

How a result is shaped for each kind of content, what a tool answers for arguments the job contract
refuses, the read tools the journey does not call, the liveness progress of a long ``run_job``, and the
gate and the mount where nothing is configured as expected (no ``[mcp]`` extra, no gate, an internal
error).
"""

import argparse
import asyncio
import json
import re
import sys
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from mcp_types import AudioContent, EmbeddedResource, ProgressNotification, TextContent

from livepeer_builder import EngineSettings, cli
from livepeer_builder.contracts import Job, JobResult
from livepeer_builder.errors import NotAuthenticated, RunnerCallError
from livepeer_builder.mcp_server import calls, tools
from livepeer_builder.mcp_server.auth import McpGate, actor_of
from livepeer_builder.mcp_server.results import job_result, tool_error
from livepeer_builder.testing import FakeEngine, ScriptedTransport
from tests.unit.test_mcp import Stack, _call, body, key, provision, stack  # noqa: F401 - stack: a fixture


def result(content: bytes, content_type: str, data: Any = None) -> JobResult:
    job = Job(
        id=uuid4(), actor_id="alice", tenant_id="default", operation_ref=None, mode="immediate",
        app="example/echo", capability=None, model=None, state="succeeded", attempts=(), failure=None,
        result=None, usage=None, created_at=datetime(2026, 1, 1, tzinfo=UTC),
        completed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )  # fmt: skip
    return JobResult(job=job, status_code=200, content=content, content_type=content_type, data=data)


def test_each_kind_of_content_is_its_own_block() -> None:
    text = job_result(result(b"hello", "text/plain; charset=utf-8"), 1024, kept=False)
    assert isinstance(text.content[1], TextContent) and text.content[1].text == "hello"
    audio = job_result(result(b"RIFF", "audio/wav"), 1024, kept=False)
    assert isinstance(audio.content[1], AudioContent) and audio.content[1].mime_type == "audio/wav"
    other = job_result(result(b"\x00\x01", "application/octet-stream"), 1024, kept=False)
    assert isinstance(other.content[1], EmbeddedResource)
    empty = job_result(result(b"", "application/octet-stream"), 1024, kept=False)
    assert len(empty.content) == 1  # the summary alone: no bytes to embed


def test_a_json_answer_that_does_not_parse_has_no_data() -> None:
    broken = job_result(result(b"{not json", "application/problem+json"), 1024, kept=False)
    assert broken.structured_content is not None and broken.structured_content["data"] is None
    nested = job_result(result(b"[" * 20_000 + b"]" * 20_000, "application/json"), 1 << 20, kept=False)
    assert nested.structured_content is not None and nested.structured_content["data"] is None
    parsed = job_result(result(b'{"n": 1}', "application/json"), 1024, kept=False)
    assert parsed.structured_content is not None and parsed.structured_content["data"] == {"n": 1}


def test_an_internal_error_is_left_to_the_sdk() -> None:
    internal = RunnerCallError("http", "a runner address", payment_sent=False)  # never leaves the services
    with pytest.raises(RunnerCallError):
        tool_error(internal)


async def test_arguments_the_job_contract_refuses_are_named_never_echoed(stack: Stack) -> None:  # noqa: F811
    token = await key(stack.engine, "alice")
    # the tool's schema takes the path; the job contract refuses it (an empty segment, #113 C3)
    refused = await _call(stack, token, "run_job", {"app": "example/echo", "path": "/a//secret-b"})
    answered = body(refused)
    assert refused.is_error and (answered["status"], answered["code"]) == (422, "invalid_arguments")
    assert answered["fields"] == ["path"] and "secret-b" not in json.dumps(answered)
    not_base64 = await _call(stack, token, "run_job", {"app": "example/echo", "raw_body_base64": "%%%"})
    assert not_base64.is_error and body(not_base64)["code"] == "invalid_request"


async def test_an_app_or_a_job_id_the_contract_refuses_is_named_never_echoed(stack: Stack) -> None:  # noqa: F811
    """``app`` and ``job_id`` reach the tool as text and are checked there, by the contract's rules: the
    SDK's own refusal of its schema would quote the value back to the model (Cursor, #236)."""
    token = await key(stack.engine, "alice")
    cases = [
        ("get_rates", {"app": "x" * 201 + "secret-a"}, "app"),
        ("get_rates", {"app": "secret-b\u0000"}, "app"),
        ("list_offerings", {"search": "secret-c\u0000"}, "search"),
        ("list_offerings", {"mode": "x" * 201 + "secret-h"}, "mode"),
        ("describe_offering", {"app": "secret-i\u0000"}, "app"),
        ("cancel_job", {"job_id": "secret-j"}, "job_id"),
        ("run_job", {"app": "secret-d\u0000"}, "app"),
        ("get_job", {"job_id": "secret-e"}, "job_id"),
        ("get_job_result", {"job_id": "secret-f\u0000"}, "job_id"),
        ("get_job_cost", {"job_id": "12345678-secret-g"}, "job_id"),
        ("list_jobs", {"cursor": "secret-h\u0000"}, "cursor"),
        ("open_session", {"app": "secret-k\u0000"}, "app"),
        ("get_session", {"session_id": "secret-l"}, "session_id"),
        ("close_session", {"session_id": "secret-m"}, "session_id"),
        ("call_session", {"session_id": "secret-n", "method": "GET", "path": "/x"}, "session_id"),
        ("list_sessions", {"cursor": "secret-o\u0000"}, "cursor"),
    ]
    for tool, arguments, field in cases:
        refused = await _call(stack, token, tool, arguments)
        answered = body(refused)
        assert refused.is_error and (answered["status"], answered["code"]) == (422, "invalid_arguments"), tool
        assert answered["fields"] == [field] and "secret" not in json.dumps(answered), tool


async def test_the_read_tools_answer_as_rest(stack: Stack, transport: ScriptedTransport) -> None:  # noqa: F811
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    transport.steps = [ScriptedTransport.ok(), ScriptedTransport.ok()]
    for _ in range(2):
        assert not (await _call(stack, token, "run_job", {"app": "example/echo"})).is_error
    headers = {"Authorization": f"Bearer {token}"}
    first = await _call(stack, token, "list_jobs", {"limit": 1})
    assert first.structured_content is not None and first.structured_content["next_cursor"] is not None
    following = {"limit": 1, "cursor": first.structured_content["next_cursor"]}
    second = await _call(stack, token, "list_jobs", following)
    assert second.structured_content is not None
    paged = [job["id"] for page in (first, second) for job in page.structured_content["jobs"]]
    assert len(set(paged)) == 2  # both, though the clock gave them one created_at (Cursor, #236)
    summary = await _call(stack, token, "get_cost_summary", {})
    assert summary.structured_content == (await stack.rest.get("/v1/costs/summary", headers=headers)).json()
    allowance = await _call(stack, token, "get_allowance", {})
    assert allowance.structured_content == (await stack.rest.get("/v1/allowance", headers=headers)).json()
    rates = await _call(stack, token, "get_rates", {"app": "example/echo"})
    assert rates.structured_content == {
        "runners": (
            await stack.rest.get("/v1/runners", params={"app": "example/echo"}, headers=headers)
        ).json()
    }


class Progress:
    """A tool call's context as far as liveness goes: the progress notices it was asked to send."""

    def __init__(self) -> None:
        self.heard: list[str | None] = []
        self.twice = asyncio.Event()

    async def report_progress(self, progress: float, total: float | None, message: str | None) -> None:
        self.heard.append(message)
        if len(self.heard) == 2:
            self.twice.set()


async def test_a_long_run_job_reports_that_it_is_still_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calls, "PROGRESS_INTERVAL_S", 0.01)
    finish, ctx = asyncio.Event(), Progress()

    async def job() -> str:
        await finish.wait()
        return "ended"

    waiting = asyncio.ensure_future(tools._with_liveness(ctx, job(), set()))  # type: ignore[arg-type]
    await asyncio.wait_for(ctx.twice.wait(), 5)
    finish.set()
    assert await waiting == "ended" and ctx.heard[:2] == ["running, 0.01s", "running, 0.02s"]


async def test_progress_goes_only_to_a_caller_that_asked_and_never_carries_the_runners_bytes(
    stack: Stack,  # noqa: F811
    transport: ScriptedTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(calls, "PROGRESS_INTERVAL_S", 0.01)
    token = await key(stack.engine, "alice")
    await provision(stack.engine, "alice")
    answer = b'{"runner": "secret-bytes"}'
    # The client's handler only sees a notice once the response stream delivers it, and that stream stays
    # open until the runner returns. Waiting on the handler before opening the gate would never return.
    # The server's own report is the moment a notice has been sent.
    sent: asyncio.Event | None = None
    real_liveness = tools._with_liveness

    async def liveness(ctx: tools.Ctx, work: object, detached: set[object]) -> object:
        class _Watch:
            def __getattr__(self, name: str) -> object:
                return getattr(ctx, name)

            async def report_progress(self, *args: object, **kwargs: object) -> None:
                if sent is not None:
                    sent.set()
                await ctx.report_progress(*args, **kwargs)  # type: ignore[arg-type]

        return await real_liveness(_Watch(), work, detached)  # type: ignore[arg-type]

    monkeypatch.setattr(tools, "_with_liveness", liveness)

    async def heard(asked: bool) -> list[ProgressNotification]:
        nonlocal sent
        notices: list[ProgressNotification] = []
        sent = asyncio.Event()

        async def handle(message: object) -> None:
            if isinstance(message, ProgressNotification):
                notices.append(message)

        async def listen(progress: float, total: float | None, message: str | None) -> None:
            return None

        transport.gate, transport.steps = asyncio.Event(), [ScriptedTransport.ok(answer)]
        async with stack.connect(token, message_handler=handle) as client:
            call = asyncio.ensure_future(
                client.call_tool(
                    "run_job", {"app": "example/echo"}, progress_callback=listen if asked else None
                )
            )
            if asked:  # hold the runner until a notice has been sent, then let it answer
                await asyncio.wait_for(sent.wait(), 5)
            transport.gate.set()
            ran = await call
        assert not ran.is_error and ran.structured_content is not None, ran.content
        assert ran.structured_content["data"] == {"runner": "secret-bytes"}
        return notices

    asked = await heard(asked=True)
    assert asked and all(re.fullmatch(r"running, [\d.]+s", notice.params.message or "") for notice in asked)
    assert "secret-bytes" not in "".join(notice.model_dump_json() for notice in asked)
    assert await heard(asked=False) == []  # no progress token, no notice


async def test_a_cancelled_call_leaves_its_job_running_until_it_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calls, "PROGRESS_INTERVAL_S", 0.01)
    finish, detached = asyncio.Event(), set[asyncio.Future[object]]()

    async def job() -> str:
        await finish.wait()
        return "ended"

    waiting = asyncio.ensure_future(tools._with_liveness(Progress(), job(), detached))  # type: ignore[arg-type]
    await asyncio.sleep(0.03)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    (held,) = detached  # the job runs on, held for the endpoint to end before the engine stops
    finish.set()
    assert await held == "ended" and not detached


async def test_the_gate_passes_what_is_not_http_and_refuses_with_rests_problem() -> None:
    passed: list[str] = []

    async def app(scope: Any, _: Any, __: Any) -> None:
        passed.append(scope["type"])

    gate = McpGate(app, FakeEngine())  # type: ignore[arg-type]
    await gate({"type": "lifespan"}, None, None)  # type: ignore[arg-type]
    assert passed == ["lifespan"]
    with pytest.raises(RunnerCallError):  # an internal error is the server's to report, never a body
        await gate._refuse(None, RunnerCallError("http", "a runner address", payment_sent=False))  # type: ignore[arg-type]
    with pytest.raises(NotAuthenticated, match="without its authentication gate"):
        actor_of({})


def test_the_mount_and_lpb_serve_say_which_extra_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from livepeer_builder.http.mcp import MCP_EXTRA_HINT, mount_mcp

    monkeypatch.setitem(sys.modules, "livepeer_builder.mcp_server", None)  # as without the [mcp] extra
    with pytest.raises(RuntimeError, match=MCP_EXTRA_HINT.split(":")[0]):
        mount_mcp(None, None, EngineSettings())  # type: ignore[arg-type]
    monkeypatch.setenv("LPB_MCP", "true")
    monkeypatch.setattr(cli.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(SystemExit) as stopped:
        asyncio.run(cli._serve(argparse.Namespace()))
    assert stopped.value.code == 2
