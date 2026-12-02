"""ISS-27: a persistent session, end to end through the engine (D70).

The engine, the reservation adapter, the SDK's payment loop and the session proxy are real; only the
network is local (``tests/unit/session_net.py``, livepeer/node's persistent routes at v1.0.10). Each test
names what a caller or an operator sees: the session, its job, its payment evidence, what reached the
orchestrator and what reached the runner.
"""

import asyncio
import dataclasses
import json
import logging
from collections.abc import AsyncIterator

import pytest
from livepeer_gateway import remote_signer

from livepeer_builder import EngineSupply
from livepeer_builder.adapters import reservation
from livepeer_builder.adapters.sdk import SdkRunnerTransport
from livepeer_builder.contracts import OPERATION_REPLAYED, ActorContext, Session, SessionRequest
from livepeer_builder.contracts.sessions import IDLE_TIMEOUT_S
from livepeer_builder.errors import JobFailed, NoCapacity, NotFound, OperationConflict
from livepeer_builder.runtime import BuilderEngine
from tests.conftest import EngineFactory, allot
from tests.unit.session_net import SessionNet, dumped, start

APP = "example/live"


@pytest.fixture
async def net(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionNet]:
    monkeypatch.setattr(remote_signer, "PAYMENT_INTERVAL_S", 0.02)
    async for value in start():
        yield value


async def session_engine(
    make_engine: EngineFactory,
    net: SessionNet,
    *actors: ActorContext,
    runners: int = 1,
    metadata: str | None = None,
    **settings: object,
) -> BuilderEngine:
    hosts = (None, "localhost")  # a second runner on another origin: another orchestrator to fail over to
    found = tuple(net.runner(f"live-{n}", host=hosts[n], metadata=metadata) for n in range(runners))
    engine = await make_engine(
        runners=found, supply=EngineSupply(transport=SdkRunnerTransport(net.url)), **settings
    )
    await allot(engine, *actors)
    own = engine._own_sessions
    assert own is not None
    own.limits = dataclasses.replace(own.limits, check_s=0.02)
    return engine


async def ended(engine: BuilderEngine, actor: ActorContext, session: Session) -> Session:
    """Wait for the session's own end, without reading the store meanwhile: on the in-memory store every
    connection is one SQLite connection, so a read that closes while the end is being written would roll
    that write back."""
    own = engine._own_sessions
    assert own is not None
    live = own._live.get(session.id)
    if live is not None:
        try:
            await asyncio.wait_for(live.ended.wait(), 3)
        except TimeoutError:
            raise AssertionError("the session never ended") from None
    now = await engine.sessions.get(actor, session.id)
    assert now.state in ("closed", "failed"), now
    return now


# -- open ---------------------------------------------------------------------------------------------------


async def test_an_open_session_is_paid_running_and_names_no_runner_address(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    assert (session.state, session.job_id, session.id) == ("open", session.id, session.id)
    assert session.proxy_path == f"/v1/sessions/{session.id}/app"
    job = await engine.jobs.get(alice, session.job_id)
    assert (job.mode, job.state) == ("session", "running")
    (attempt,) = job.attempts
    assert attempt.outcome == "in_flight" and attempt.payment_sent
    assert attempt.runner_url == f"{net.url}/apps/live-0/session"  # the discovery address only
    shown = dumped(session, *(await engine.sessions.list_sessions(alice)))
    assert "/session/session_1" not in shown  # neither app_url nor control_url
    await asyncio.sleep(0.1)
    assert len(net.renewals()) >= 2  # funded while open
    await engine.sessions.close(alice, session.id)


async def test_a_session_goes_only_to_persistent_runners(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await make_engine(
        supply=EngineSupply(transport=SdkRunnerTransport(net.url))
    )  # a single-shot runner
    await allot(engine, alice)
    with pytest.raises(JobFailed, match="no persistent runner") as failed:
        await engine.sessions.open(alice, SessionRequest(app="example/echo"))
    job = failed.value.job
    assert job.failure is not None and (job.failure.kind, job.attempts) == ("no_offering", ())
    assert net.log == []
    (session,) = await engine.sessions.list_sessions(alice)
    assert (session.state, session.ending) == ("failed", "open_failed")


async def test_a_reserve_refused_after_payment_fails_over_to_another_orchestrator(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice, runners=2)
    net.reserve_status = [503]
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    job = await engine.jobs.get(alice, session.job_id)
    assert [(a.outcome, a.payment_sent) for a in job.attempts] == [("refused", True), ("in_flight", True)]
    await engine.sessions.close(alice, session.id)


async def test_a_paid_reply_that_names_no_session_fails_the_job_paid(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    net.reserve_body = {"session_id": "x", "app_url": "https://elsewhere.example/app", "control_url": "x"}
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(alice, SessionRequest(app=APP))
    job = failed.value.job
    assert job.state == "failed" and job.failure is not None and job.failure.payment_sent
    assert "elsewhere" not in dumped(job)
    await asyncio.sleep(0.1)
    assert net.renewals() == []  # funding stopped with the failed open


async def test_a_full_engine_refuses_before_anything_is_written_or_paid(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext, bob: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice, bob, max_sessions_per_actor=1, max_sessions=2)
    first = await engine.sessions.open(alice, SessionRequest(app=APP))
    asked = [line for line in net.log if line.startswith(("challenge", "reserve"))]
    with pytest.raises(NoCapacity, match="actor"):
        await engine.sessions.open(alice, SessionRequest(app=APP))
    await engine.sessions.open(bob, SessionRequest(app=APP))
    with pytest.raises(NoCapacity, match="engine"):
        await engine.sessions.open(bob, SessionRequest(app=APP))
    assert len(await engine.sessions.list_sessions(alice)) == 1
    # only bob's open reached the orchestrator: a refused open is neither challenged nor paid. (Counting
    # the signer's calls raced the payment loops, which sign before each renewal.)
    opened = [line for line in net.log if line.startswith(("challenge", "reserve"))][len(asked) :]
    assert opened == ["challenge live-0 session_2", "reserve live-0 session_2 200"]
    await engine.sessions.close(alice, first.id)
    again = await engine.sessions.open(alice, SessionRequest(app=APP))  # its slot is free again
    assert again.state == "open"


async def test_a_repeated_reference_answers_with_the_session_and_opens_nothing(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    first = await engine.sessions.open(alice, SessionRequest(app=APP, operation_ref="call-1"))
    reserves = [line for line in net.log if line.startswith("reserve")]
    again = await engine.sessions.open(
        alice, SessionRequest(app=APP, operation_ref="call-1", idle_timeout_s=9)
    )
    assert again.id == first.id and OPERATION_REPLAYED.get()
    assert [line for line in net.log if line.startswith("reserve")] == reserves
    with pytest.raises(OperationConflict):
        await engine.sessions.open(alice, SessionRequest(app="other/app", operation_ref="call-1"))
    await engine.sessions.close(alice, first.id)
    closed = await engine.sessions.open(alice, SessionRequest(app=APP, operation_ref="call-1"))
    assert (closed.id, closed.ending) == (first.id, "closed")  # in any state


# -- endings ------------------------------------------------------------------------------------------------


async def test_close_stops_funding_then_the_session_once_and_records_it(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    closed = await engine.sessions.close(alice, session.id)
    assert (closed.state, closed.ending) == ("closed", "closed") and closed.closed_at is not None
    renewals = len(net.renewals())
    await asyncio.sleep(0.1)
    assert len(net.renewals()) == renewals  # funding stopped first
    assert net.stops() == ["stop session_1"]
    job = await engine.jobs.get(alice, session.job_id)
    assert job.state == "succeeded" and job.attempts[-1].outcome == "succeeded"
    assert (await engine.sessions.close(alice, session.id)).ending == "closed"  # again: answered, no stop
    assert net.stops() == ["stop session_1"]


async def test_a_renewal_404_ends_the_session_released(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    net.released.add("session_1")  # the orchestrator released it: renewals answer 404
    done = await ended(engine, alice, session)
    assert (done.state, done.ending) == ("closed", "released")
    assert (await engine.jobs.get(alice, session.job_id)).state == "succeeded"


@pytest.mark.parametrize("declared", [True, False])
async def test_a_socketless_session_is_kept_alive_on_the_runners_declared_path_only(
    make_engine: EngineFactory,
    net: SessionNet,
    alice: ActorContext,
    monkeypatch: pytest.MonkeyPatch,
    declared: bool,
) -> None:
    """ISS-27 delta (b), pending Mike. While nothing is open through the proxy the engine sends ``GET`` on
    the runner's declared keepalive path, and livepeer/node's ``session not found`` to it ends the session
    ``released``. The signer skips every cycle here, so no renewal tells the engine instead."""
    monkeypatch.setattr(reservation, "KEEPALIVE_INTERVAL_S", 0.02)
    metadata = json.dumps({"keepalive": "/healthz"}) if declared else None
    engine = await session_engine(make_engine, net, alice, metadata=metadata)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    net.sign = [482] * 1000  # the credit covers the next interval: the SDK skips the cycle
    await asyncio.sleep(0.15)
    kept = [seen["path"] for seen in net.requests]
    assert kept == (["/healthz"] * len(kept) if declared else [])
    assert len(kept) >= (3 if declared else 0)
    if not declared:
        await engine.sessions.close(alice, session.id)
        return
    net.released.add("session_1")
    done = await ended(engine, alice, session)
    assert (done.state, done.ending) == ("closed", "released")
    assert net.stops() == ["stop session_1"]  # answered 404: already released


async def test_a_refused_renewal_ends_the_session_funding_stopped_and_stops_it(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    net.renewal_status = 403
    done = await ended(engine, alice, session)
    assert done.ending == "funding_stopped"
    assert net.stops() == ["stop session_1"]


async def test_an_idle_session_ends_idle_and_one_in_use_does_not(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP, idle_timeout_s=1))
    traffic = engine.session_traffic
    assert traffic is not None
    for _ in range(3):  # a request every half second keeps it open past its idle limit
        reply = await traffic.request(alice, session.id, "GET", "/ping", "", (), b"")
        await reply.aclose()
        await asyncio.sleep(0.5)
    assert (await engine.sessions.get(alice, session.id)).state == "open"
    done = await ended(engine, alice, session)
    assert done.ending == "idle" and net.stops() == ["stop session_1"]


async def test_the_idle_default_is_the_nodes_and_an_open_connection_is_in_flight(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    """ISS-27 delta (c), pending Mike: 30 s by default, livepeer/node's own idle timeout, and a request or
    socket held open through the proxy is what the engine's keepalive sees as in flight."""
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    assert session.idle_timeout_s == IDLE_TIMEOUT_S == 30
    own = engine._own_sessions
    assert own is not None
    live = own._live[session.id]
    assert not live.in_flight()
    with live.connection():
        assert live.in_flight()
    assert not live.in_flight()
    await engine.sessions.close(alice, session.id)


async def test_a_session_ends_at_its_max_duration(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP, max_duration_s=1))
    done = await ended(engine, alice, session)
    assert done.ending == "max_duration"


async def test_engine_stop_ends_open_sessions_and_stops_them(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice, session_drain_timeout_s=0)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    own = engine._own_sessions
    assert own is not None
    await own.drain()
    assert (await engine.sessions.get(alice, session.id)).ending == "engine_stopped"
    assert net.stops() == ["stop session_1"]


async def test_a_restart_stops_the_session_it_interrupted_from_the_stored_address(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    own = engine._own_sessions
    assert own is not None
    live = own._live.pop(session.id)  # the process died: nothing in memory ends it
    live._watcher.cancel()
    await engine.jobs.recover_interrupted()
    assert await own.recover() == 1
    done = await engine.sessions.get(alice, session.id)
    assert (done.state, done.ending) == ("failed", "interrupted")
    assert (await engine.jobs.get(alice, session.job_id)).state == "uncertain"
    assert net.stops() == ["stop session_1"]
    await live.reservation.stop()  # the test's own cleanup of the funding task the process lost


async def test_another_actor_cannot_use_read_or_close_a_session(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext, bob: ActorContext
) -> None:
    engine = await session_engine(make_engine, net, alice, bob)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    traffic = engine.session_traffic
    assert traffic is not None
    with pytest.raises(NotFound):
        await traffic.request(bob, session.id, "GET", "/", "", (), b"")
    with pytest.raises(NotFound):
        await engine.sessions.get(bob, session.id)
    with pytest.raises(NotFound):
        await engine.sessions.close(bob, session.id)
    await engine.sessions.close(alice, session.id)


async def test_no_record_or_log_line_holds_a_session_address(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    engine = await session_engine(make_engine, net, alice)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    net.renewal_status = 403
    await ended(engine, alice, session)
    job = await engine.jobs.get(alice, session.job_id)
    # Every logger in the engine's process, the SDK's and aiohttp's client too; not the test server's access
    # log, which names the addresses it served, nor the SQL driver's echo of the test's own statements.
    harness = ("aiohttp.access", "aiohttp.server", "aiosqlite", "sqlalchemy")
    ours = [record for record in caplog.records if not record.name.startswith(harness)]
    every = dumped(job, *(await engine.sessions.list_sessions(alice)))
    every += " ".join(f"{record.getMessage()} {record.__dict__}" for record in ours)
    assert "/session/session_1" not in every
