"""ISS-27, slice 3: a session is a job that holds one paid reservation (``services/sessions.py``, D70).

The engine opens a session on a persistent runner through the paid call's failover, holds its stop address
in the SecretStore, and ends it at the first of its owner's close, its idle and total limits, the end of
its funding, and the engine's stop. Its job (mode ``session``) carries the attempts and the payment
evidence as any job does, and ends ``succeeded`` once the session it held ends.
"""

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

import anyio
import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import (
    OPERATION_REPLAYED,
    ActorContext,
    JobRequest,
    Operation,
    ProxiedRequest,
    ResourceRef,
    Runner,
    SecretRef,
    Session,
    SessionRequest,
)
from livepeer_builder.errors import (
    InvalidRequest,
    JobFailed,
    NoCapacity,
    NotFound,
    NotImplementedInMilestone,
    OperationConflict,
    OperationInProgress,
    RunnerCallError,
    SessionAppUnavailable,
)
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.runtime.session_parts import StoredSessionAddresses
from livepeer_builder.services.request_identity import request_fingerprint
from livepeer_builder.services.sessions import SessionService, session_job_request
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import (
    MemorySecretStore,
    ScriptedReply,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedTransport,
    paid,
    runner,
)
from tests.conftest import EngineFactory, allot
from tests.unit.test_job_deadline import LoopTime, loop_time  # noqa: F401 - loop_time: a fixture

APP = "example/live"
ALICE = ActorContext(actor_id="alice", permissions=frozenset({"jobs.run", "jobs.read", "costs.read"}))
BOB = ActorContext(actor_id="bob", permissions=ALICE.permissions)
ADMIN = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")


def persistent(name: str = "live-1") -> Runner:
    return runner(
        app=APP, url=f"https://{name}.example/apps/{name}/session", orchestrator_url=f"https://{name}.example"
    ).model_copy(update={"mode": "persistent"})


async def session_engine(
    make_engine: EngineFactory,
    steps: Sequence[ScriptedReservation | RunnerCallError],
    *runners: Runner,
    secrets: MemorySecretStore | None = None,
    **settings: object,
) -> tuple[BuilderEngine, ScriptedReservations]:
    transport = ScriptedReservations(reservations=list(steps))
    supply = EngineSupply(transport=transport, secret_store=secrets or MemorySecretStore())
    engine = await make_engine(runners or (persistent(),), supply=supply, **settings)
    await allot(engine, ALICE, BOB)
    assert isinstance(engine.sessions, SessionService)
    return engine, transport


async def settled() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def watcher_of(service: SessionService, session_id: UUID) -> "asyncio.Task[Session]":
    """The task that ends a session, taken while it is open. A test awaits it rather than reading the session
    back while it ends: the in-memory test store shares one connection, and a read beside the end's write
    could roll that write back."""
    watcher = service._live[session_id].watcher
    assert watcher is not None
    return watcher


async def test_a_request_through_an_open_session_reads_nothing_from_the_store(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live traffic would wait for the database at every request. Whose an open session is never changes, so the
    engine answers that from the session it holds. Anybody else is refused as before, and so is its owner
    once it has ended."""
    engine, _ = await session_engine(make_engine, [ScriptedReservation()])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    read, reads = engine.sessions._sessions.get_session, []

    async def counted(session_id: UUID) -> Session | None:
        reads.append(session_id)
        return await read(session_id)

    monkeypatch.setattr(engine.sessions._sessions, "get_session", counted)
    asked = ProxiedRequest(method="GET", path="/x")
    reply = await engine.sessions.forward(ALICE, session.id, asked)
    assert [chunk async for chunk in reply.chunks()] == [] and reply.status_code == 200
    socket = await engine.sessions.connect(ALICE, session.id, asked)
    await socket.close()
    for other in (BOB, ADMIN):
        with pytest.raises(NotFound, match="not found"):
            await engine.sessions.forward(other, session.id, asked)
    assert reads == []
    await engine.sessions.close(ALICE, session.id)
    with pytest.raises(NotFound, match="is not open"):
        await engine.sessions.forward(ALICE, session.id, asked)


async def test_a_session_opens_on_a_persistent_runner_and_its_job_holds_the_reservation(
    make_engine: EngineFactory,
) -> None:
    held = ScriptedReservation()
    engine, transport = await session_engine(make_engine, [held])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert (session.state, session.proxy_path) == ("open", f"/v1/sessions/{session.id}/app")
    job = await engine.jobs.get(ALICE, session.job_id)
    # the reserving attempt is in flight while the session is open, and ends with it (Cursor, #225)
    assert (job.mode, job.state, [a.outcome for a in job.attempts]) == ("session", "running", ["in_flight"])
    evidence = await engine.jobs.get(ADMIN, session.job_id)  # its owner reads a keyed hash (P2)
    assert evidence.attempts[0].sessions[0].manifest_id == "manifest-1"  # the payment evidence, as a job's
    shown = session.model_dump_json() + job.model_dump_json()
    assert held.app_url not in shown and held.control_url not in shown  # P2: never on a record
    await engine.sessions.close(ALICE, session.id)
    ended = await engine.jobs.get(ADMIN, session.job_id)
    assert (ended.state, [a.outcome for a in ended.attempts]) == ("succeeded", ["succeeded"])
    assert (
        ended.attempts[0].ended_at is not None and ended.attempts[0].sessions[0].manifest_id == "manifest-1"
    )
    assert transport.calls == [(persistent().url, transport.calls[0][1])]


async def test_an_app_no_persistent_runner_serves_fails_before_payment(make_engine: EngineFactory) -> None:
    engine, transport = await session_engine(make_engine, [], runner(app=APP))
    with pytest.raises(JobFailed, match="no persistent runner") as failed:
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert failed.value.job.failure is not None and failed.value.job.failure.kind == "no_offering"
    assert transport.calls == []
    (listed,) = await engine.sessions.list_sessions(ALICE)
    assert (listed.state, listed.ending) == ("failed", "open_failed")


async def test_an_immediate_job_never_supersedes_a_session_s_job_under_its_reference(
    make_engine: EngineFactory,
) -> None:
    """A session's job and an immediate job can have one fingerprint (only async adds its mode). An open
    that failed before any runner is still a session's: an immediate job under its reference is a
    conflict, as an async one is, and runs nothing."""
    engine, transport = await session_engine(make_engine, [], runner(app=APP))
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(ALICE, SessionRequest(app=APP, operation_ref="live-1"))
    immediate = JobRequest(
        app=APP, operation_ref="live-1", payload={"max_duration_s": 3600, "idle_timeout_s": 30}
    )
    assert request_fingerprint(immediate) == request_fingerprint(
        session_job_request(SessionRequest(app=APP, operation_ref="live-1"))
    )
    with pytest.raises(OperationConflict) as conflict:
        await engine.jobs.run(ALICE, immediate)
    assert conflict.value.job is not None and conflict.value.job.id == failed.value.job.id
    assert transport.calls == []


class Returns:
    """A SelectionPolicy that returns the runners it holds, whatever it was given (the contract allows a
    runner discovery did not list)."""

    def __init__(self, *runners: Runner) -> None:
        self.runners = runners

    def order(self, candidates: Sequence[Runner], request: JobRequest) -> Sequence[Runner]:
        del candidates, request
        return self.runners


async def policy_engine(
    make_engine: EngineFactory, *returned: Runner
) -> tuple[BuilderEngine, ScriptedReservations]:
    transport = ScriptedReservations(reservations=[ScriptedReservation()])
    supply = EngineSupply(transport=transport, secret_store=MemorySecretStore(), selection=Returns(*returned))
    engine = await make_engine((persistent(),), supply=supply)
    await allot(engine, ALICE)
    return engine, transport


async def test_a_policy_never_sends_a_session_s_reserve_to_a_runner_that_takes_jobs(
    make_engine: EngineFactory,
) -> None:
    """#216's re-check, from the session's side: what a SelectionPolicy returns is held to the session's
    rule, so a reserve goes only to a persistent runner."""
    engine, transport = await policy_engine(make_engine, runner(app=APP), persistent("live-2"))
    await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert [url for url, _ in transport.calls] == [persistent("live-2").url]


async def test_a_policy_left_with_no_persistent_runner_fails_before_payment(
    make_engine: EngineFactory,
) -> None:
    engine, transport = await policy_engine(make_engine, runner(app=APP))
    with pytest.raises(JobFailed, match="selected") as failed:
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert failed.value.job.failure is not None and failed.value.job.failure.kind == "no_offering"
    assert transport.calls == []


async def test_a_reserve_refused_after_signing_fails_over_to_another_orchestrator(
    make_engine: EngineFactory,
) -> None:
    refused = RunnerCallError(
        "refused", "HTTP 503", payment_sent=True, payments=paid("m-refused"), status_code=503
    )
    engine, transport = await session_engine(
        make_engine, [refused, ScriptedReservation()], persistent("live-1"), persistent("live-2")
    )
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    job = await engine.jobs.get(ALICE, session.job_id)
    assert [a.outcome for a in job.attempts] == ["refused", "in_flight"]  # until the session ends
    assert len({url for url, _ in transport.calls}) == 2


async def test_the_session_limits_refuse_before_any_reserve(make_engine: EngineFactory) -> None:
    engine, transport = await session_engine(
        make_engine, [ScriptedReservation(session_id=f"s-{n}") for n in range(3)], max_sessions_per_actor=2
    )
    await engine.sessions.open(ALICE, SessionRequest(app=APP))
    await engine.sessions.open(ALICE, SessionRequest(app=APP))
    with pytest.raises(NoCapacity, match="actor"):
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert len(transport.calls) == 2
    await engine.sessions.open(BOB, SessionRequest(app=APP))  # another actor has slots of its own


async def test_a_request_past_a_ceiling_is_refused(make_engine: EngineFactory) -> None:
    engine, _ = await session_engine(make_engine, [], session_max_duration_s=60)
    with pytest.raises(InvalidRequest, match="LPB_SESSION_MAX_DURATION_S"):
        await engine.sessions.open(ALICE, SessionRequest(app=APP, max_duration_s=61))


async def test_a_repeated_open_answers_the_same_session_and_another_request_is_a_conflict(
    make_engine: EngineFactory,
) -> None:
    engine, transport = await session_engine(make_engine, [ScriptedReservation()])
    first = await engine.sessions.open(ALICE, SessionRequest(app=APP, operation_ref="live-1"))
    OPERATION_REPLAYED.set(False)
    again = await engine.sessions.open(ALICE, SessionRequest(app=APP, operation_ref="live-1"))
    assert again == first and OPERATION_REPLAYED.get() and len(transport.calls) == 1
    with pytest.raises(OperationConflict):
        await engine.sessions.open(ALICE, SessionRequest(app=APP, operation_ref="live-1", idle_timeout_s=5))
    with pytest.raises(InvalidRequest, match=r"sessions\.open"):
        await engine.jobs.run(ALICE, JobRequest(app=APP, mode="session"))


async def test_a_repeat_with_another_keepalive_path_is_a_conflict(make_engine: EngineFactory) -> None:
    """The keepalive path decides whether idle runs, so it is part of what a repeat is compared by: either
    way round, another path under the same operation_ref is a conflict, never the first session handed
    back (Cursor, #225)."""
    engine, _ = await session_engine(make_engine, [ScriptedReservation(), ScriptedReservation()])
    held = SessionRequest(app=APP, operation_ref="held", keepalive_path="/healthz")
    await engine.sessions.open(ALICE, held)
    for other in (None, "/ping"):
        with pytest.raises(OperationConflict):
            await engine.sessions.open(ALICE, held.model_copy(update={"keepalive_path": other}))
    await engine.sessions.open(ALICE, SessionRequest(app=APP, operation_ref="bare"))
    with pytest.raises(OperationConflict):
        await engine.sessions.open(
            ALICE, SessionRequest(app=APP, operation_ref="bare", keepalive_path="/healthz")
        )
    assert await engine.sessions.open(ALICE, held) is not None  # the same request is a repeat


async def test_a_repeat_with_another_relay_is_a_conflict(make_engine: EngineFactory) -> None:
    """The relay is the caller's wire protocol, so a repeat is compared by it too; the default compares as
    a request that names verbatim (Cursor, #225)."""
    engine, _ = await session_engine(make_engine, [ScriptedReservation()])
    framed = SessionRequest(app=APP, operation_ref="framed", relay="frames")
    first = await engine.sessions.open(ALICE, framed)
    with pytest.raises(OperationConflict):
        await engine.sessions.open(ALICE, framed.model_copy(update={"relay": "verbatim"}))
    assert await engine.sessions.open(ALICE, framed) == first


async def test_an_open_that_loses_the_race_for_its_reference_answers_the_winners_session(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two opens of one request can both find the reference free. The one whose job write loses is a
    repeat (D70 point 5): it answers the winner's session, not the immediate-job rule's
    operation_in_progress, and reserves nothing (Cursor, #225)."""
    engine, transport = await session_engine(make_engine, [ScriptedReservation()])
    request = SessionRequest(app=APP, operation_ref="raced")
    first = await engine.sessions.open(ALICE, request)

    async def free(*args: object) -> tuple[None, None]:
        return None, None  # as when the other open had not written its job yet

    monkeypatch.setattr(engine.sessions, "_repeat", free)
    OPERATION_REPLAYED.set(False)
    assert await engine.sessions.open(ALICE, request) == first
    assert OPERATION_REPLAYED.get() and len(transport.calls) == 1


async def test_a_session_job_whose_row_is_not_written_yet_is_in_progress(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between its job and its session row, an open holds its reference with no session to answer: a
    repeat is in progress, not a conflict, which would say the request differed (Cursor, #225)."""
    engine, _ = await session_engine(make_engine, [ScriptedReservation()])
    request = SessionRequest(app=APP, operation_ref="half")
    await engine.sessions.open(ALICE, request)

    async def unwritten(session_id: UUID) -> None:
        return None

    monkeypatch.setattr(engine.sessions._sessions, "get_session", unwritten)
    with pytest.raises(OperationInProgress):
        await engine.sessions.open(ALICE, request)


async def test_a_session_row_that_cannot_be_written_ends_its_job(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job is written before the session row: when the row fails, the job ends as a failed reserve's
    does, so it never holds its reference running, and a repeat opens anew (Cursor, #225)."""
    engine, transport = await session_engine(make_engine, [ScriptedReservation()])
    request = SessionRequest(app=APP, operation_ref="unwritten")
    create = engine.sessions._sessions.create_session

    async def fails(session: object) -> None:
        raise OSError("the store went away")

    monkeypatch.setattr(engine.sessions._sessions, "create_session", fails)
    with pytest.raises(OSError, match="went away"):
        await engine.sessions.open(ALICE, request)
    (job,) = await engine.jobs.list_jobs(ALICE)
    assert (job.state, transport.calls) == ("failed", [])
    monkeypatch.setattr(engine.sessions._sessions, "create_session", create)
    opened = await engine.sessions.open(ALICE, request)  # supersedes the job that never reached one
    assert opened.state == "open" and opened.job_id != job.id


async def test_a_close_stops_the_reservation_once_and_ends_the_job(make_engine: EngineFactory) -> None:
    held = ScriptedReservation()
    engine, _ = await session_engine(
        make_engine, [held, ScriptedReservation(session_id="s-2")], max_sessions_per_actor=1
    )
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    closed = await engine.sessions.close(ALICE, session.id)
    assert (closed.state, closed.ending, held.stops) == ("closed", "closed", 1)
    assert await engine.sessions.close(ALICE, session.id) == closed  # as it ended
    assert (await engine.jobs.get(ALICE, session.job_id)).state == "succeeded"
    await engine.sessions.open(ALICE, SessionRequest(app=APP))  # its slot is free again


@pytest.mark.parametrize(
    ("end", "ending", "stops"),
    # a renewal 404 nobody asked for is "interrupted": the 404 carries no reason, and an orchestrator that
    # restarted answers it too. Every ending stops, and a released session's stop is answered 404.
    [("release", "interrupted", 1), ("stop_funding", "funding_stopped", 1)],
)
async def test_the_end_of_the_funding_ends_the_session(
    make_engine: EngineFactory, end: str, ending: str, stops: int
) -> None:
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    watcher = watcher_of(engine.sessions, session.id)
    getattr(held, end)()
    ended = await asyncio.wait_for(watcher, 2)
    assert (ended.state, ended.ending, held.stops) == ("closed", ending, stops)


async def test_idle_and_max_duration_end_a_session_on_the_loops_clock(
    make_engine: EngineFactory,
    loop_time: LoopTime,  # noqa: F811
) -> None:
    idle, long = ScriptedReservation(session_id="s-idle"), ScriptedReservation(session_id="s-long")
    engine, _ = await session_engine(make_engine, [idle, long])
    quiet = await engine.sessions.open(ALICE, SessionRequest(app=APP, idle_timeout_s=30, max_duration_s=600))
    busy = await engine.sessions.open(BOB, SessionRequest(app=APP, idle_timeout_s=30, max_duration_s=60))
    quiet_end, busy_end = (watcher_of(engine.sessions, opened.id) for opened in (quiet, busy))
    for _ in range(3):  # bob's traffic keeps his session from going idle, until its whole time is up
        loop_time.advance(25)
        engine.sessions.touch(busy.id)
        await settled()
    assert (await asyncio.wait_for(quiet_end, 2)).ending == "idle"
    assert (await asyncio.wait_for(busy_end, 2)).ending == "max_duration"


async def test_the_engines_stop_closes_open_sessions(make_engine: EngineFactory) -> None:
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    await engine.sessions.drain()
    ended = await engine.sessions.get(ALICE, session.id)
    assert (ended.ending, held.stops) == ("engine_stopped", 1)


async def test_a_restart_stops_what_it_finds_open_from_the_stored_address(make_engine: EngineFactory) -> None:
    held, secrets = ScriptedReservation(), MemorySecretStore()
    engine, _ = await session_engine(make_engine, [held], secrets=secrets)
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    # a second engine on the same stores, as after a crash: the first never ended its session
    later, again = await session_engine(make_engine, [], secrets=secrets)
    await later.jobs.recover_interrupted()  # as start() does, before the sessions
    assert await later.sessions.recover() == 1
    assert again.stopped_addresses == [held.control_url]
    recovered = await later.sessions.get(ALICE, session.id)
    assert (recovered.state, recovered.ending) == ("closed", "interrupted")
    job = await later.jobs.get(ALICE, session.job_id)
    assert (job.state, job.failure and job.failure.kind) == ("uncertain", "interrupted")  # it had paid
    # an open session is in progress, not a lost final save: its attempt is in flight until it ends
    failure = job.failure and job.failure.reason
    assert (failure, job.category, job.recovery) == ("restart", "execution", "check")  # Cursor, #225


async def test_a_restart_ends_a_free_open_session_failed_and_final(make_engine: EngineFactory) -> None:
    """A free reserve has returned and signed nothing, so its payment is known: a restart ends the open
    session's job failed / restart / final, not uncertain as a call still under way would be (Cursor,
    #225). A paid one is uncertain (test_a_restart_stops_what_it_finds_open_from_the_stored_address)."""
    free, secrets = ScriptedReservation(manifest_ids=(), payment_sent=False), MemorySecretStore()
    engine, _ = await session_engine(make_engine, [free], secrets=secrets)
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    later, _ = await session_engine(make_engine, [], secrets=secrets)
    await later.jobs.recover_interrupted()
    job = await later.jobs.get(ALICE, session.job_id)
    failure = job.failure and (job.failure.kind, job.failure.reason)
    assert (job.state, failure, job.recovery) == ("failed", ("interrupted", "restart"), "final")
    assert (await later.costs.for_job(ALICE, job.id)).attempts == ()  # it signed nothing: no charge


@pytest.mark.parametrize(("paid", "state"), [(False, "failed"), (True, "uncertain")])
async def test_an_open_that_fails_after_its_reserve_returned_is_uncertain_only_when_it_paid(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch, paid: bool, state: str
) -> None:
    """The reserve returned, then the engine could not write the open session: what the reserve paid is
    known, so a free one's job is failed, not uncertain as a call still under way would be (Cursor, #225)."""
    reserved = ScriptedReservation(manifest_ids=("manifest-1",) if paid else (), payment_sent=paid)
    engine, _ = await session_engine(make_engine, [reserved])

    async def fails(*args: object) -> None:
        raise OSError("the store went away")

    monkeypatch.setattr(engine.sessions._sessions, "save_session", fails)
    with pytest.raises(OSError, match="went away"):
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    (job,) = await engine.jobs.list_jobs(ALICE)
    assert (job.state, job.failure and job.failure.kind) == (state, "runner_error")


@pytest.mark.parametrize("paid", [False, True])
async def test_a_session_whose_job_end_was_lost_is_a_lost_final_save(
    make_engine: EngineFactory, store: SqlStore, monkeypatch: pytest.MonkeyPatch, paid: bool
) -> None:
    """The session ended and its attempt was written succeeded, then the job's end was not: a restart
    finds the lost final save of any job (G3, D71), ``uncertain`` even when nothing was paid, since the
    caller of close may never have seen the end. Only a reserve still in flight is an open session
    (Cursor, #225)."""
    reserved = ScriptedReservation(manifest_ids=("manifest-1",) if paid else (), payment_sent=paid)
    secrets = MemorySecretStore()
    engine, _ = await session_engine(make_engine, [reserved], secrets=secrets)
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))

    async def lost(*args: object, **kwargs: object) -> None:
        raise OSError("the store went away")

    monkeypatch.setattr(store, "finish_job", lost)
    with pytest.raises(OSError, match="went away"):
        await engine.sessions.close(ALICE, session.id)
    monkeypatch.undo()
    later, _ = await session_engine(make_engine, [], secrets=secrets)
    await later.jobs.recover_interrupted()
    job = await later.jobs.get(ALICE, session.job_id)
    assert [a.outcome for a in job.attempts] == ["succeeded"]
    failure = job.failure and (job.failure.kind, job.failure.reason)
    assert (job.state, failure, job.category) == (
        "uncertain",
        ("interrupted", "final_save_failed"),
        "reporting",
    )


async def test_the_attempt_is_written_succeeded_before_the_session_row_says_closed(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed session row comes after the attempt's succeeded, never before: a restart that finds the
    attempt in flight then finds the session open too, and one that finds the attempt succeeded finds
    the lost final save, free or paid. The row's write failing after the attempt's is that lost end
    (Cursor, #225)."""
    free, secrets = ScriptedReservation(manifest_ids=(), payment_sent=False), MemorySecretStore()
    engine, _ = await session_engine(make_engine, [free], secrets=secrets)
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    save = engine.sessions._sessions.save_session

    async def lost(ended: Session, secret: object) -> None:
        if ended.state == "closed":
            raise OSError("the store went away")
        await save(ended, secret)  # type: ignore[arg-type]

    monkeypatch.setattr(engine.sessions._sessions, "save_session", lost)
    with pytest.raises(OSError, match="went away"):
        await engine.sessions.close(ALICE, session.id)
    monkeypatch.undo()
    later, _ = await session_engine(make_engine, [], secrets=secrets)
    await later.jobs.recover_interrupted()
    job = await later.jobs.get(ALICE, session.job_id)
    assert [a.outcome for a in job.attempts] == ["succeeded"]
    assert (job.state, job.failure and job.failure.reason) == ("uncertain", "final_save_failed")


async def test_a_close_while_the_session_is_still_opening_ends_what_it_opens(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeat hands a caller the ``opening`` row's id while the reserve is under way. Its close waits for
    the open to settle and then ends what it opened: it never answers ``opening`` while the opener goes on
    to keep, and pay for, the reservation (Cursor, #225)."""
    held = ScriptedReservation()
    engine, transport = await session_engine(make_engine, [held])
    reserve, asked, go = transport.reserve, asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> ScriptedReservation:
        asked.set()
        await go.wait()
        return await reserve(*args, **kwargs)

    monkeypatch.setattr(transport, "reserve", slow)
    opening = asyncio.ensure_future(engine.sessions.open(ALICE, SessionRequest(app=APP)))
    await asyncio.wait_for(asked.wait(), 5)
    (row,) = await engine.sessions.list_sessions(ALICE)
    assert row.state == "opening"
    closing = asyncio.ensure_future(engine.sessions.close(ALICE, row.id))
    await settled()
    assert not closing.done()  # it waits for the open
    go.set()
    await opening
    closed = await asyncio.wait_for(closing, 5)
    assert (closed.state, closed.ending, held.stops) == ("closed", "closed", 1)


async def test_a_close_as_soon_as_the_opening_row_is_readable_waits_for_the_open(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait is armed before the ``opening`` row is written: a close that reads the row the moment it
    commits, before the reserve starts, still waits for the open and ends it (Cursor, #225, #227)."""
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    create, written, go = engine.sessions._sessions.create_session, asyncio.Event(), asyncio.Event()

    async def held_after_commit(session: Session) -> None:
        await create(session)
        written.set()
        await go.wait()

    monkeypatch.setattr(engine.sessions._sessions, "create_session", held_after_commit)
    opening = asyncio.ensure_future(engine.sessions.open(ALICE, SessionRequest(app=APP)))
    await asyncio.wait_for(written.wait(), 5)
    (row,) = await engine.sessions.list_sessions(ALICE)
    closing = asyncio.ensure_future(engine.sessions.close(ALICE, row.id))
    await asyncio.wait({closing}, timeout=0.5)  # time for its reads: a close that does not wait has returned
    assert not closing.done()
    go.set()
    await opening
    closed = await asyncio.wait_for(closing, 5)
    assert (closed.state, closed.ending, held.stops) == ("closed", "closed", 1)


async def test_a_close_waiting_on_an_open_cancelled_under_anyio_wakes_to_its_failure(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under anyio (Starlette) a cancelled scope raises again at every await, so an open's cleanup runs as
    one shielded task, which settles it last: the waiting close wakes to ``open_failed`` (Cursor, #227)."""
    engine, transport = await session_engine(make_engine, [ScriptedReservation()])
    asked, scopes = asyncio.Event(), list[anyio.CancelScope]()

    async def hangs(*args: Any, **kwargs: Any) -> ScriptedReservation:
        asked.set()
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    async def opens() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await engine.sessions.open(ALICE, SessionRequest(app=APP))

    monkeypatch.setattr(transport, "reserve", hangs)
    opening = asyncio.ensure_future(opens())
    await asyncio.wait_for(asked.wait(), 5)
    (row,) = await engine.sessions.list_sessions(ALICE)
    closing = asyncio.ensure_future(engine.sessions.close(ALICE, row.id))
    await settled()
    scopes[0].cancel()
    closed = await asyncio.wait_for(closing, 5)
    assert (closed.state, closed.ending) == ("failed", "open_failed")
    await opening


async def test_an_opening_row_written_before_its_insert_raised_ends_open_failed(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``create_session`` can raise after its insert committed (a cancel or a pool error while the connection
    goes back): the row is recorded ``open_failed`` too, never left ``opening`` for a close or a repeat to
    answer (Cursor, #225, #226). An update for an insert that did not commit matches no row."""
    engine, transport = await session_engine(make_engine, [ScriptedReservation()])
    create = engine.sessions._sessions.create_session

    async def committed_then_raised(session: Session) -> None:
        await create(session)
        raise OSError("the connection did not go back")

    monkeypatch.setattr(engine.sessions._sessions, "create_session", committed_then_raised)
    with pytest.raises(OSError, match="did not go back"):
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    (row,) = await engine.sessions.list_sessions(ALICE)
    assert (row.state, row.ending, transport.calls) == ("failed", "open_failed", [])


async def test_a_close_whose_read_overlapped_a_failed_open_answers_the_failure(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The open can fail and settle while the close is reading the row: the close then finds nothing to
    wait for, and reads the row again rather than answer the ``opening`` it read (Cursor, #225)."""
    refused = RunnerCallError("refused", "HTTP 503", payment_sent=False, status_code=503)
    engine, transport = await session_engine(make_engine, [refused])
    reserve, asked, fail = transport.reserve, asyncio.Event(), asyncio.Event()

    async def fails_when_told(*args: Any, **kwargs: Any) -> ScriptedReservation:
        asked.set()
        await fail.wait()
        return await reserve(*args, **kwargs)

    get, opens = engine.sessions._sessions.get_session, list[asyncio.Future[Session]]()

    async def stale(session_id: UUID) -> Session | None:
        read = await get(session_id)
        if read is not None and read.state == "opening" and not fail.is_set():
            fail.set()  # the open fails while this read is under way, and settles before it returns
            await asyncio.wait(opens)
        return read

    monkeypatch.setattr(transport, "reserve", fails_when_told)
    opening = asyncio.ensure_future(engine.sessions.open(ALICE, SessionRequest(app=APP)))
    opens.append(opening)
    await asyncio.wait_for(asked.wait(), 5)
    (row,) = await engine.sessions.list_sessions(ALICE)
    monkeypatch.setattr(engine.sessions._sessions, "get_session", stale)
    closed = await asyncio.wait_for(engine.sessions.close(ALICE, row.id), 5)
    assert (closed.state, closed.ending) == ("failed", "open_failed")
    with pytest.raises(JobFailed):
        await opening


async def test_a_restart_stops_a_session_that_never_reached_open_and_ends_it_open_failed(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop address's reference is written onto the ``opening`` row before the row says ``open``. A
    restart between the two stops the paid reservation from it, and ends a session that never opened as an
    open that failed: ``failed`` / ``open_failed``, not ``closed`` (Cursor, #225)."""
    held, secrets = ScriptedReservation(), MemorySecretStore()
    engine, _ = await session_engine(make_engine, [held], secrets=secrets)
    save, reached, never = engine.sessions._sessions.save_session, asyncio.Event(), asyncio.Event()

    async def stops_at_open(session: Session, secret: Any) -> None:
        if session.state == "open":
            reached.set()
            await never.wait()  # the process stops here: the open row is never written
        await save(session, secret)

    monkeypatch.setattr(engine.sessions._sessions, "save_session", stops_at_open)
    opening = asyncio.ensure_future(engine.sessions.open(ALICE, SessionRequest(app=APP)))
    await asyncio.wait_for(reached.wait(), 5)
    later, again = await session_engine(make_engine, [], secrets=secrets)
    assert await later.sessions.recover() == 1
    assert again.stopped_addresses == [held.control_url]  # its reference was on the opening row
    (row,) = await later.sessions.list_sessions(ALICE)
    assert (row.state, row.ending) == ("failed", "open_failed")
    opening.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await opening


async def test_another_actors_session_is_not_found_and_an_admin_lists_every_actors(
    make_engine: EngineFactory,
) -> None:
    engine, _ = await session_engine(make_engine, [ScriptedReservation()])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    for call in (engine.sessions.get, engine.sessions.close):
        with pytest.raises(NotFound):
            await call(BOB, session.id)
    assert [item.id for item in await engine.sessions.list_sessions(ADMIN)] == [session.id]
    assert await engine.sessions.list_sessions(BOB) == []


class LetsAnybody:
    """A supplied AccessPolicy that refuses nothing."""

    def check(self, actor: ActorContext, operation: Operation, resource: ResourceRef | None = None) -> None:
        return


@pytest.mark.parametrize(
    "caller",
    [ADMIN, ActorContext(actor_id="tenant-operator", credential_kind="tenant_admin")],
    ids=["clearinghouse admin", "tenant admin"],
)
async def test_an_admin_reads_and_closes_another_actors_session_and_never_uses_it(
    make_engine: EngineFactory, caller: ActorContext
) -> None:
    """What passes through a session is its owner's alone, as a job's result is. Ending one stays an
    admin's too, so a session nobody should pay for can be stopped."""
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    for use in (engine.sessions.forward, engine.sessions.connect):
        with pytest.raises(NotFound, match=f"session {session.id} not found"):
            await use(caller, session.id, ProxiedRequest(method="GET"))
    assert (held.forwarded, held.connected) == ([], [])  # nothing reached the app
    assert await engine.sessions.get(caller, session.id) == session
    assert (await engine.sessions.close(caller, session.id)).ending == "closed"


async def test_no_supplied_policy_lets_another_actor_use_a_session(make_engine: EngineFactory) -> None:
    held = ScriptedReservation()
    supply = EngineSupply(
        transport=ScriptedReservations(reservations=[held]),
        secret_store=MemorySecretStore(),
        policy=LetsAnybody(),
    )
    engine = await make_engine((persistent(),), supply=supply)
    await allot(engine, ALICE)
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    same_name = ALICE.model_copy(update={"tenant_id": "another"})  # an actor id is unique in its tenant only
    for caller in (BOB, same_name):
        for use in (engine.sessions.forward, engine.sessions.connect):
            with pytest.raises(NotFound):
                await use(caller, session.id, ProxiedRequest(method="GET"))
    assert (held.forwarded, held.connected) == ([], [])


class NoKeyStore(MemorySecretStore):
    """The built-in store without LPB_SECRET_KEY: it stores nothing."""

    async def put(self, name: str, secret: str) -> SecretRef:
        raise InvalidRequest("storing secrets needs LPB_SECRET_KEY (encrypted database store)")


async def test_without_a_secret_key_the_stop_address_is_held_in_memory() -> None:
    """Refusing the open there would waste the payment already made: the session runs, and only the stop
    after a restart is lost."""
    session_id, other = uuid4(), uuid4()
    addresses = StoredSessionAddresses(NoKeyStore())
    ref = await addresses.keep(session_id, "https://orch.example/session/s-1/control")
    assert (
        "orch.example" not in ref.ref
        and await addresses.read(ref) == "https://orch.example/session/s-1/control"
    )
    await addresses.forget(ref)
    with pytest.raises(NotFound):  # as after a restart: recovery skips the stop
        await addresses.read(ref)
    kept = StoredSessionAddresses(MemorySecretStore())
    stored = await kept.keep(other, "https://orch.example/control")
    assert await kept.read(stored) == "https://orch.example/control"
    await kept.forget(stored)


async def test_an_engine_whose_transport_cannot_reserve_keeps_sessions_reserved(
    make_engine: EngineFactory,
) -> None:
    engine = await make_engine((persistent(),), supply=EngineSupply(transport=ScriptedTransport()))
    assert not isinstance(engine.sessions, SessionService)  # the placeholder: 501 after the permission
    with pytest.raises(
        NotImplementedInMilestone, match="this engine does not offer persistent sessions: it "
    ) as refused:
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert (refused.value.milestone, refused.value.ticket) == (
        "M4",
        "ISS-27",
    )  # the milestone that built them
    assert "not implemented until" not in str(refused.value)  # built in M4: not a feature still to come


async def test_no_idle_ending_while_an_answer_streams(
    make_engine: EngineFactory,
    loop_time: LoopTime,  # noqa: F811
) -> None:
    """A server-sent event stream is traffic for as long as it lasts: the idle timer counts from its end."""
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    session = await engine.sessions.open(
        ALICE, SessionRequest(app=APP, idle_timeout_s=30, max_duration_s=600)
    )
    watcher = watcher_of(engine.sessions, session.id)
    streaming = asyncio.Event()
    held.replies.append(ScriptedReply(parts=(b"data: 1\n\n",), held=streaming))
    reply = await engine.sessions.forward(ALICE, session.id, ProxiedRequest(method="GET", path="/events"))
    chunks = reply.chunks()
    assert await anext(chunks) == b"data: 1\n\n"
    for _ in range(3):  # 75 seconds with the stream open: no idle ending
        loop_time.advance(25)
        await settled()
    assert not watcher.done()
    streaming.set()
    assert [chunk async for chunk in chunks] == []  # the stream ended: the timer starts now
    loop_time.advance(25)
    await settled()
    assert not watcher.done()
    loop_time.advance(10)
    assert (await asyncio.wait_for(watcher, 2)).ending == "idle"
    with pytest.raises(NotFound):  # and its proxy is gone with it
        await engine.sessions.forward(ALICE, session.id, ProxiedRequest(method="GET", path="/"))


async def test_a_session_that_ends_before_its_app_answers_is_not_found(make_engine: EngineFactory) -> None:
    """The connection closes with the session: not an app to send to again, as an open session's is."""

    class Unanswering(ScriptedReservation):
        async def forward(self, request: ProxiedRequest) -> Any:
            await self._stopped.wait()
            raise SessionAppUnavailable("the session's app gave no answer", may_have_acted=True)

    engine, _ = await session_engine(make_engine, [Unanswering()])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    asked = asyncio.create_task(
        engine.sessions.forward(ALICE, session.id, ProxiedRequest(method="POST", path="/generate"))
    )
    await settled()
    assert (await engine.sessions.close(ALICE, session.id)).state == "closed"
    with pytest.raises(NotFound, match="ended before its app answered; the app may have done the work"):
        await asyncio.wait_for(asked, 2)


async def test_the_keepalive_path_is_the_callers_then_the_runners_then_none(
    make_engine: EngineFactory,
) -> None:
    """The open reply names the path the engine keeps the session alive with; None means only an open
    request or socket holds it, so the caller knows to hold one (ISS-27)."""
    declares = [ScriptedReservation(session_id=f"s-{n}", keepalive="/healthz") for n in range(2)]
    engine, _ = await session_engine(make_engine, [*declares, ScriptedReservation(session_id="s-2")])
    sessions = engine.sessions
    assert sessions is not None
    callers = await sessions.open(ALICE, SessionRequest(app=APP, keepalive_path="/ping"))
    runners = await sessions.open(ALICE, SessionRequest(app=APP))
    nobodys = await sessions.open(BOB, SessionRequest(app=APP))
    assert (callers.keepalive_path, runners.keepalive_path, nobodys.keepalive_path) == (
        "/ping",
        "/healthz",
        None,
    )
    await settled()
    assert (declares[0].kept, declares[1].kept) == (["/ping"], ["/healthz"])
    assert (await sessions.get(ALICE, callers.id)).keepalive_path == "/ping"  # stored, as the reply said


async def test_the_node_saying_the_session_is_gone_ends_it_interrupted(make_engine: EngineFactory) -> None:
    held = ScriptedReservation(keepalive="/healthz")
    engine, _ = await session_engine(make_engine, [held])
    assert engine.sessions is not None
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    watcher = watcher_of(engine.sessions, session.id)
    held.gone()  # a keepalive answered 404 "session not found", which nobody asked for
    ended = await asyncio.wait_for(watcher, 2)
    assert (ended.state, ended.ending, held.stops) == ("closed", "interrupted", 1)


async def test_idle_does_not_run_while_the_keepalive_holds_a_session(
    make_engine: EngineFactory,
    loop_time: LoopTime,  # noqa: F811
) -> None:
    """A peer-to-peer call sends the engine nothing: while the keepalive holds the session the idle limit
    does not run, and max_duration_s ends a session its caller left."""
    kept, bare = (
        ScriptedReservation(session_id="s-kept", keepalive="/healthz"),
        ScriptedReservation(session_id="s-bare"),
    )
    engine, _ = await session_engine(make_engine, [kept, bare])
    sessions = engine.sessions
    assert sessions is not None
    held = await sessions.open(ALICE, SessionRequest(app=APP, max_duration_s=600))
    idle = await sessions.open(BOB, SessionRequest(app=APP, max_duration_s=600))
    held_end, idle_end = (watcher_of(sessions, opened.id) for opened in (held, idle))
    sessions.touch(held.id)  # each caller's first traffic: the setup deadline is met
    sessions.touch(idle.id)
    loop_time.advance(31)
    await settled()
    assert (await asyncio.wait_for(idle_end, 2)).ending == "idle"  # 30 s, the default
    assert not held_end.done()
    loop_time.advance(600)
    assert (await asyncio.wait_for(held_end, 2)).ending == "max_duration"


async def test_a_session_its_caller_never_uses_ends_idle_after_the_setup_deadline(
    make_engine: EngineFactory,
    loop_time: LoopTime,  # noqa: F811
) -> None:
    """The keepalive starts at the reservation, so a session whose work never starts would be held and paid
    for: with no caller traffic within 10 s of the open it ends idle, keepalive or not."""
    held = ScriptedReservation(keepalive="/healthz")
    engine, _ = await session_engine(make_engine, [held])
    assert engine.sessions is not None
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    watcher = watcher_of(engine.sessions, session.id)
    loop_time.advance(9)
    await settled()
    assert not watcher.done()
    loop_time.advance(2)
    ended = await asyncio.wait_for(watcher, 2)
    assert (ended.ending, held.stops) == ("idle", 1)


async def test_a_session_held_by_its_keepalive_alone_for_long_is_logged_once(
    make_engine: EngineFactory,
    loop_time: LoopTime,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    held = ScriptedReservation(keepalive="/healthz")
    engine, _ = await session_engine(make_engine, [held])
    assert engine.sessions is not None
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP, max_duration_s=7200))
    engine.sessions.touch(session.id)
    with caplog.at_level(logging.WARNING, logger="livepeer_builder"):
        for _ in range(3):
            loop_time.advance(600)
            await settled()
    held_alone = [r for r in caplog.records if getattr(r, "event", "") == "sessions.held_by_keepalive"]
    assert len(held_alone) == 1 and getattr(held_alone[0], "session_id", "") == str(session.id)


async def test_an_ending_whose_write_failed_is_written_by_a_later_close(make_engine: EngineFactory) -> None:
    """The session stays live until its row and its job are written: a close after a failed write writes
    the ending and finishes the job, and the reservation is stopped once (Cursor, #225)."""
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    sessions = engine.sessions
    assert isinstance(sessions, SessionService)
    session = await sessions.open(ALICE, SessionRequest(app=APP))
    watcher = watcher_of(sessions, session.id)
    save, failed = sessions._sessions.save_session, []

    async def fails_once(*args: object) -> None:
        if not failed:
            failed.append(True)
            raise OSError("the store is down")
        await save(*args)  # type: ignore[arg-type]

    sessions._sessions.save_session = fails_once  # type: ignore[method-assign]
    held.stop_funding()
    with pytest.raises(OSError, match="store is down"):
        await asyncio.wait_for(watcher, 2)
    assert (await sessions.get(ALICE, session.id)).state == "open"
    closed = await sessions.close(ALICE, session.id)
    assert (closed.state, closed.ending) == ("closed", "funding_stopped")
    assert (await engine.jobs.get(ALICE, session.job_id)).state == "succeeded"
    assert held.stops == 2  # the failed end's, and the close's: a second stop is harmless


def test_a_keepalive_path_is_a_normal_path_and_the_idle_default_is_the_nodes() -> None:
    assert SessionRequest(app=APP).idle_timeout_s == 30  # livepeer/node's own 30 s
    assert SessionRequest(app=APP, keepalive_path="/healthz").keepalive_path == "/healthz"
    for refused in ("healthz", "/a?x=1", "/a/../b", "/a#b"):
        with pytest.raises(ValueError, match=r"path"):
            SessionRequest(app=APP, keepalive_path=refused)
