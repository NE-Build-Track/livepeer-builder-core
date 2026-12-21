"""Streams over REST (D37): headers wait for the first chunk, a failure after it aborts the connection,
and a client that disconnects ends the job and frees its slot under a real anyio cancel scope (D34)."""

import asyncio
import contextlib
import inspect
import json
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

import httpx
import pytest
from starlette.requests import ClientDisconnect

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.http import create_app
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.services.streams import JobStream
from livepeer_builder.testing import ScriptedStreamTransport, ScriptedTransport, StreamScript
from tests.conftest import EngineFactory
from tests.unit.test_stream_lifecycle import ended
from tests.unit.test_streaming import APP, allotted

Message = dict[str, Any]


async def bearer(engine: BuilderEngine, admin: ActorContext) -> str:
    issued = await engine.keys.issue(
        admin, kind="actor", actor_id="alice", tenant_id="default", operation_ref="issue-stream_http-27"
    )
    return issued.token


async def raw_stream(
    engine: BuilderEngine, token: str, *, disconnect_after: int | None = None, spec: str = "2.3"
) -> list[Message]:
    """POST /v1/jobs?stream=true straight through ASGI, recording every message the app sends.

    With ``disconnect_after`` the client goes away once that many body chunks arrived. Spec 2.3 is what
    uvicorn speaks: Starlette then watches for the disconnect and cancels the response in a cancel scope.
    """
    sent: list[Message] = []
    request_read = False
    gone = asyncio.Event()

    async def receive() -> Message:
        nonlocal request_read
        if not request_read:
            request_read = True
            return {"type": "http.request", "body": json.dumps({"app": APP}).encode(), "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if gone.is_set():
            raise OSError("client went away")  # how a 2.4 server reports a closed connection
        sent.append(message)
        chunks = [m for m in sent if m["type"] == "http.response.body" and m.get("body")]
        if disconnect_after is not None and len(chunks) >= disconnect_after:
            gone.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/jobs",
        "raw_path": b"/v1/jobs",
        "query_string": b"stream=true",
        "root_path": "",
        "headers": [(b"content-type", b"application/json"), (b"authorization", f"Bearer {token}".encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("engine", 80),
    }
    app = create_app(engine, manage_lifecycle=False)
    with contextlib.suppress(ClientDisconnect):  # a 2.4 server learns of a disconnect when a send fails
        await app(scope, receive, send)
    return sent


@pytest.fixture
def iterators(monkeypatch: pytest.MonkeyPatch) -> list[AsyncGenerator[bytes, None]]:
    """Every iterator the HTTP layer takes from a job stream, to see that each was closed (review of #106)."""
    taken: list[AsyncGenerator[bytes, None]] = []
    own = JobStream.__aiter__

    def recorded(stream: JobStream) -> AsyncGenerator[bytes, None]:
        taken.append(own(stream))
        return taken[-1]

    monkeypatch.setattr(JobStream, "__aiter__", recorded)
    return taken


def closed(iterator: AsyncGenerator[bytes, None]) -> bool:
    return inspect.getasyncgenstate(iterator) == inspect.AGEN_CLOSED


def job_id_of(sent: list[Message]) -> str:
    start = next(m for m in sent if m["type"] == "http.response.start")
    return dict(start["headers"])[b"livepeer-job-id"].decode()


async def test_a_failure_after_the_first_byte_aborts_the_response(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedStreamTransport
) -> None:
    engine = await allotted(make_engine, admin)
    error = RunnerCallError("http", "500", payment_sent=True, status_code=500)
    transport.opens = [StreamScript(events=[b"half", error])]
    sent = await raw_stream(engine, await bearer(engine, admin))
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert [m["body"] for m in bodies] == [b"half"]
    assert all(m["more_body"] for m in bodies)  # no closing message: the transfer is visibly cut off
    job = await engine.jobs.get(alice, UUID(job_id_of(sent)))
    assert job.state == "uncertain" and job.failure is not None and job.failure.kind == "runner_error"


async def test_failures_before_the_first_chunk_are_ordinary_error_responses(
    make_engine: EngineFactory, admin: ActorContext, transport: ScriptedStreamTransport
) -> None:
    engine = await allotted(make_engine, admin)
    headers = {"Authorization": f"Bearer {await bearer(engine, admin)}"}
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        transport.opens = [StreamScript(events=[5.0, b"late"])]  # headers, then nothing
        body = {"app": APP, "first_byte_timeout_s": 0.05}
        response = await client.post("/v1/jobs?stream=true", json=body, headers=headers)
        assert response.status_code == 504 and response.json()["job"]["failure"]["kind"] == "timeout"
        assert response.headers["livepeer-job-id"] == response.json()["job"]["id"]

        error = RunnerCallError("http", "boom", payment_sent=True, status_code=500, body="trace")
        transport.opens = [StreamScript(events=[error])]
        response = await client.post("/v1/jobs?stream=true", json={"app": APP}, headers=headers)
        assert response.status_code == 502 and response.json()["job"]["failure"]["kind"] == "runner_error"

        transport.opens = [StreamScript(events=[], content_type="application/json")]
        response = await client.post("/v1/jobs?stream=true", json={"app": APP}, headers=headers)
        assert response.status_code == 200 and response.content == b""
        job = (await client.get(f"/v1/jobs/{response.headers['livepeer-job-id']}", headers=headers)).json()
        assert job["state"] == "succeeded" and job["result"]["size_bytes"] == 0


async def test_a_client_disconnect_ends_the_job_and_frees_the_slot(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    transport: ScriptedStreamTransport,
    iterators: list[AsyncGenerator[bytes, None]],
) -> None:
    engine = await allotted(make_engine, admin, max_concurrent_jobs=1, stream_settle_s=0.05)
    token = await bearer(engine, admin)
    for spec in ("2.3", "2.4"):  # uvicorn's cancel-scope path, and a server whose send raises
        transport.opens = [StreamScript(events=[b"a", 0.05, b"b", 5.0, b"c"])]
        sent = await raw_stream(engine, token, disconnect_after=1, spec=spec)
        assert closed(iterators[-1]), spec  # by the response, as it ends
        await ended(engine)
        job = await engine.jobs.get(alice, UUID(job_id_of(sent)))
        assert job.state == "uncertain" and job.attempts[0].outcome == "abandoned", spec
        assert engine.admission.running == 0 and transport.streams[-1].closed, spec


async def test_a_client_that_disconnects_as_the_runner_finishes_still_succeeds(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedStreamTransport
) -> None:
    engine = await allotted(make_engine, admin, stream_settle_s=1.0)
    token = await bearer(engine, admin)
    for spec in ("2.3", "2.4"):  # both ways a disconnect arrives get the settle window, not an abandon
        transport.opens = [StreamScript(events=[b"a", b"b", 0.05])]  # the runner closes 50 ms later
        sent = await raw_stream(engine, token, disconnect_after=1, spec=spec)
        await ended(engine)
        job = await engine.jobs.get(alice, UUID(job_id_of(sent)))
        assert job.state == "succeeded" and job.attempts[0].outcome == "succeeded", spec


async def test_streaming_without_a_streaming_transport_is_a_400(
    make_engine: EngineFactory, admin: ActorContext
) -> None:
    engine = await allotted(make_engine, admin, supply=EngineSupply(transport=ScriptedTransport()))
    assert engine.jobs.streaming is None
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        response = await client.post(
            "/v1/jobs?stream=true",
            json={"app": APP},
            headers={"Authorization": f"Bearer {await bearer(engine, admin)}"},
        )
    assert response.status_code == 400 and "does not support streaming" in response.text


async def headers_never_sent(engine: BuilderEngine, token: str, spec: str) -> None:
    """POST /v1/jobs?stream=true with a client that is gone before the response headers go out: a 2.4
    server's send raises, and under 2.3 Starlette cancels the send when it hears the disconnect."""
    request_read = False

    async def receive() -> Message:
        nonlocal request_read
        if not request_read:
            request_read = True
            return {"type": "http.request", "body": json.dumps({"app": APP}).encode(), "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            if spec == "2.4":
                raise OSError("client went away")
            await asyncio.Event().wait()  # cancelled by the disconnect

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/jobs",
        "raw_path": b"/v1/jobs",
        "query_string": b"stream=true",
        "root_path": "",
        "headers": [(b"content-type", b"application/json"), (b"authorization", f"Bearer {token}".encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("engine", 80),
    }
    with contextlib.suppress(ClientDisconnect):
        await create_app(engine, manage_lifecycle=False)(scope, receive, send)


async def test_a_disconnect_before_the_headers_settles_like_any_other(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    transport: ScriptedStreamTransport,
    iterators: list[AsyncGenerator[bytes, None]],
) -> None:
    """#113 C27: the header send was outside the guarded block, so the stream was never told: the job
    stayed running and held its slot. Review of #106: the body had not started then, so closing it skipped
    its cleanup, and the job stream's own iterator was left open for the garbage collector."""
    engine = await allotted(make_engine, admin, max_concurrent_jobs=1, stream_settle_s=0.05)
    token = await bearer(engine, admin)
    for spec in ("2.3", "2.4"):
        seen = {job.id for job in await engine.jobs.list_jobs(alice)}
        transport.opens = [StreamScript(events=[b"a", 0.05, b"b", 5.0, b"c"])]
        await headers_never_sent(engine, token, spec)
        assert closed(iterators[-1]), spec  # by the response, before it returned
        await ended(engine)
        (job,) = [job for job in await engine.jobs.list_jobs(alice) if job.id not in seen]
        assert job.state == "uncertain" and job.attempts[0].outcome == "abandoned", spec
        assert engine.admission.running == 0 and transport.streams[-1].closed, spec
