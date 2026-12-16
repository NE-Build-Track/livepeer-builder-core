"""ISS-27: the FakeEngine's sessions answer as the engine's do, for every rule the facade exposes.

One walk through ``sessions`` (and the job a session holds) runs against the engine, with its runner
scripted, and against the FakeEngine; what a caller can observe must be the same: the session, a repeat
and a conflict, the ceilings and the per-actor limit, ownership, the list, the job and its redacted
manifest, a proxied request, a socket, a close, the proxy and the socket after it, a session job refused by ``jobs.run``, and an
app no persistent runner serves.
"""

from collections.abc import Awaitable

from livepeer_builder.contracts import OPERATION_REPLAYED, JobRequest, ProxiedRequest, SessionRequest
from livepeer_builder.errors import EngineError, JobFailed
from livepeer_builder.services.redaction import HASHED
from livepeer_builder.testing import FakeEngine, ScriptedReservation
from tests.conftest import EngineFactory
from tests.unit.test_sessions import ADMIN, ALICE, APP, BOB, persistent, session_engine


async def caught(call: Awaitable[object]) -> EngineError:
    try:
        await call
    except EngineError as error:
        return error
    raise AssertionError("no error")


async def walk(engine: object) -> list[object]:
    sessions, jobs = engine.sessions, engine.jobs  # type: ignore[attr-defined]
    seen: list[object] = []
    first = await sessions.open(ALICE, SessionRequest(app=APP, operation_ref="live"))
    seen.append((first.state, first.proxy_path == f"/v1/sessions/{first.id}/app", first.job_id == first.id))
    OPERATION_REPLAYED.set(False)
    again = await sessions.open(ALICE, SessionRequest(app=APP, operation_ref="live"))
    seen.append((again == first, OPERATION_REPLAYED.get()))
    changed = SessionRequest(app=APP, operation_ref="live", idle_timeout_s=5)
    seen.append(type(await caught(sessions.open(ALICE, changed))).__name__)
    seen.append(
        type(await caught(sessions.open(ALICE, SessionRequest(app=APP, max_duration_s=10**6)))).__name__
    )
    second = await sessions.open(ALICE, SessionRequest(app=APP, keepalive_path="/ping"))
    seen.append(
        (first.keepalive_path, second.keepalive_path, second.idle_timeout_s, second.relay)
    )  # none, the caller's, 30 s
    seen.append(type(await caught(sessions.open(ALICE, SessionRequest(app=APP)))).__name__)  # two per actor
    seen.append(type(await caught(sessions.get(BOB, first.id))).__name__)
    seen.append(
        sorted(str(s.id) for s in await sessions.list_sessions(ALICE))
        == sorted([str(first.id), str(second.id)])
    )
    seen.append(list(await sessions.list_sessions(BOB)))
    job = await jobs.get(ALICE, first.job_id)
    manifests = [
        signed.manifest_id.startswith(HASHED) for attempt in job.attempts for signed in attempt.sessions
    ]
    seen.append((job.mode, job.state, [attempt.outcome for attempt in job.attempts], manifests))
    sent = ProxiedRequest(method="POST", path="/x", body=b"hi", headers=(("content-type", "text/plain"),))
    reply = await sessions.forward(ALICE, first.id, sent)
    seen.append((reply.status_code, dict(reply.headers), b"".join([chunk async for chunk in reply.chunks()])))
    socket = await sessions.connect(ALICE, first.id, ProxiedRequest(method="GET", path="/live"))
    await socket.send("ping")
    await socket.send(b"\x00")
    seen.append((await socket.receive(), await socket.receive(), socket.ending))
    await socket.close()
    for use in (sessions.forward, sessions.connect):  # its owner's alone, though an admin may read it
        seen.append(type(await caught(use(ADMIN, first.id, sent))).__name__)
    seen.append((await sessions.get(ADMIN, first.id)).id == first.id)
    closed = await sessions.close(ALICE, first.id)
    seen.append((closed.state, closed.ending, (await jobs.get(ALICE, first.job_id)).state))
    seen.append(await sessions.close(ALICE, first.id) == closed)
    seen.append(type(await caught(sessions.forward(ALICE, first.id, ProxiedRequest(method="GET")))).__name__)
    seen.append(type(await caught(sessions.connect(ALICE, first.id, ProxiedRequest(method="GET")))).__name__)
    seen.append(type(await caught(jobs.run(ALICE, JobRequest(app=APP, mode="session")))).__name__)
    failed = await caught(sessions.open(BOB, SessionRequest(app="example/none")))
    assert isinstance(failed, JobFailed) and failed.job.failure is not None
    (listed,) = await sessions.list_sessions(BOB)
    seen.append((failed.job.failure.kind, listed.state, listed.ending))
    return seen


async def test_the_fake_engines_sessions_answer_as_the_engines(make_engine: EngineFactory) -> None:
    engine, _ = await session_engine(
        make_engine, [ScriptedReservation(session_id=f"s-{n}") for n in range(2)]
    )
    expected = await walk(engine)
    assert expected[0] == ("open", True, True)  # a walk that ran, not one that agrees on nothing
    assert await walk(FakeEngine(runners=[persistent()])) == expected
