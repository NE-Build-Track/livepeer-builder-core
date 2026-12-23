"""One ``jobs.finished`` line for each running job that ends, so an operator can follow jobs in the log."""

import asyncio
import logging
from typing import Any, Literal

import anyio
import pytest

from livepeer_builder.contracts import ActorContext, JobRequest, Runner
from livepeer_builder.errors import JobFailed
from livepeer_builder.protocols import RunnerReply
from livepeer_builder.testing import FixedClock, ScriptedTransport
from tests.conftest import EngineFactory, allot
from tests.unit.test_async_jobs import APP, queued


def finished(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, float]]:
    """Each line's job, state and seconds."""
    lines = [vars(record) for record in caplog.records if getattr(record, "event", "") == "jobs.finished"]
    return [(line["job_id"], line["state"], line["seconds"]) for line in lines]


def events(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [getattr(record, "event", "") for record in caplog.records]


@pytest.fixture
def takes_2_5_s(transport: ScriptedTransport, clock: FixedClock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="livepeer_builder.services.failover")

    def answer(_: Runner, __: JobRequest, ___: str | None) -> RunnerReply:
        clock.advance(2.5)
        return ScriptedTransport.ok(b"the runner's words")

    transport.steps = [answer]


@pytest.mark.usefixtures("takes_2_5_s")
async def test_a_job_that_succeeds_says_so_once_with_how_long_it_ran(
    make_engine: EngineFactory, alice: ActorContext, caplog: pytest.LogCaptureFixture
) -> None:
    engine = await make_engine()
    await allot(engine, alice)
    result = await engine.jobs.run(alice, JobRequest(app=APP, payload={"prompt": "a secret plan"}))

    assert finished(caplog) == [(str(result.job.id), "succeeded", 2.5)]
    [line] = [vars(record) for record in caplog.records if getattr(record, "event", "") == "jobs.finished"]
    assert "secret plan" not in str(line) and "the runner's words" not in str(line)


async def test_a_job_that_fails_says_so(
    make_engine: EngineFactory, alice: ActorContext, caplog: pytest.LogCaptureFixture
) -> None:
    """Here before any runner was asked: the actor has no allocation."""
    caplog.set_level(logging.INFO, logger="livepeer_builder.services.failover")
    engine = await make_engine()
    with pytest.raises(JobFailed) as failed:
        await engine.jobs.run(alice, JobRequest(app=APP))

    assert finished(caplog) == [(str(failed.value.job.id), "failed", 0.0)]


@pytest.mark.usefixtures("takes_2_5_s")
async def test_an_async_job_is_timed_from_its_claim_and_not_from_its_submit(
    make_engine: EngineFactory, alice: ActorContext, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    engine = await make_engine()
    await allot(engine, alice)
    job = await engine.jobs.submit(alice, queued())
    clock.advance(60)
    assert finished(caplog) == []  # it waits, and has not ended
    await engine.jobs.worker.run_once()

    assert finished(caplog) == [(str(job.id), "succeeded", 2.5)]


@pytest.mark.usefixtures("takes_2_5_s")
async def test_a_job_that_had_already_ended_is_not_said_to_finish_again(
    make_engine: EngineFactory, alice: ActorContext, caplog: pytest.LogCaptureFixture
) -> None:
    engine = await make_engine()
    await allot(engine, alice)
    job = (await engine.jobs.run(alice, JobRequest(app=APP))).job
    caplog.clear()
    await engine.jobs._dispatcher.finish(job, "failed", None, None, job.attempts)

    assert finished(caplog) == []
    assert events(caplog) == ["jobs.finish_missed"]


@pytest.mark.usefixtures("takes_2_5_s")
@pytest.mark.parametrize("paused", ["before the commit", "after the commit"])
@pytest.mark.parametrize("cancels", ["once", "at every await"])
async def test_a_caller_that_leaves_while_the_end_is_written_loses_neither_the_end_nor_its_line(
    make_engine: EngineFactory,
    alice: ActorContext,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    paused: Literal["before the commit", "after the commit"],
    cancels: Literal["once", "at every await"],
) -> None:
    """The clean-up of a cancelled run would write another end, ``uncertain``. It waits for the first,
    which says that the job succeeded. ``at every await`` is how an anyio scope cancels, and so Starlette
    (D34): the caller is then gone at once, and nothing keeps the event loop busy until the end is
    written."""
    engine = await make_engine()
    await allot(engine, alice)
    store = engine.jobs._dispatcher._store
    write, reached, go_on = store.finish_job, asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> Any:
        ended = await write(*args, **kwargs) if paused == "after the commit" else None
        reached.set()
        await go_on.wait()
        return ended if paused == "after the commit" else await write(*args, **kwargs)

    monkeypatch.setattr(store, "finish_job", slow)
    scope = anyio.CancelScope()

    async def caller() -> None:
        with scope:
            await engine.jobs.run(alice, JobRequest(app=APP))

    run = asyncio.create_task(caller())
    await reached.wait()
    if cancels == "once":
        run.cancel()
    else:
        scope.cancel()
    await asyncio.sleep(0.02)
    assert run.done() == (cancels == "at every await") and finished(caplog) == []
    go_on.set()
    await asyncio.wait({run}, timeout=5)

    assert run.done() and run.cancelled() == (cancels == "once")
    await asyncio.sleep(0.05)  # an anyio scope does not wait for the clean-up
    [job] = await engine.jobs.list_jobs(alice)
    assert job.state == "succeeded" and "jobs.finish_missed" not in events(caplog)
    assert finished(caplog) == [(str(job.id), "succeeded", 2.5)]


@pytest.mark.usefixtures("takes_2_5_s")
@pytest.mark.parametrize("cancels", ["once", "at every await"])
async def test_a_write_that_hangs_does_not_hold_a_caller_that_leaves(
    make_engine: EngineFactory,
    alice: ActorContext,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    cancels: Literal["once", "at every await"],
) -> None:
    """The clean-up waits half of ``finalize_timeout_s`` for it, and then ends the job itself."""
    engine = await make_engine(stream_finalize_timeout_s=0.1)
    await allot(engine, alice)
    store = engine.jobs._dispatcher._store
    write, reached = store.finish_job, asyncio.Event()

    async def hangs_once(*args: Any, **kwargs: Any) -> Any:
        if reached.is_set():
            return await write(*args, **kwargs)
        reached.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(store, "finish_job", hangs_once)
    scope = anyio.CancelScope()

    async def caller() -> None:
        with scope:
            await engine.jobs.run(alice, JobRequest(app=APP))

    run = asyncio.create_task(caller())
    await reached.wait()
    if cancels == "once":
        run.cancel()
    else:
        scope.cancel()
    await asyncio.wait({run}, timeout=2)

    assert run.done()
    await asyncio.sleep(0.1)  # an anyio scope does not wait for the clean-up
    [job] = await engine.jobs.list_jobs(alice)
    assert finished(caplog) == [(str(job.id), job.state, 2.5)]
    assert job.state == "uncertain"


@pytest.mark.usefixtures("takes_2_5_s")
async def test_a_write_confirmed_after_the_caller_gave_up_is_still_said_to_finish_once(
    make_engine: EngineFactory,
    alice: ActorContext,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation ends the wait and not the write: the success is stored, and its line follows."""
    engine = await make_engine(stream_finalize_timeout_s=0.05)
    await allot(engine, alice)
    store = engine.jobs._dispatcher._store
    write, reached, go_on = store.finish_job, asyncio.Event(), asyncio.Event()

    async def late(*args: Any, **kwargs: Any) -> Any:
        ended = await write(*args, **kwargs)
        if not reached.is_set():
            reached.set()
            await go_on.wait()
        return ended

    monkeypatch.setattr(store, "finish_job", late)
    run = asyncio.create_task(engine.jobs.run(alice, JobRequest(app=APP)))
    await reached.wait()
    run.cancel()
    await asyncio.wait({run}, timeout=2)
    assert run.cancelled() and finished(caplog) == []
    go_on.set()
    await asyncio.sleep(0.02)

    [job] = await engine.jobs.list_jobs(alice)
    assert job.state == "succeeded" and finished(caplog) == [(str(job.id), "succeeded", 2.5)]


@pytest.mark.usefixtures("takes_2_5_s")
async def test_a_store_that_hangs_on_every_write_holds_neither_the_caller_nor_its_slot(
    make_engine: EngineFactory,
    alice: ActorContext,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clean-up's own write has the same limit. The job stays ``running``: the next start ends it."""
    engine = await make_engine(stream_finalize_timeout_s=0.05)
    await allot(engine, alice)
    reached = asyncio.Event()

    async def hangs(*_: Any, **__: Any) -> Any:
        reached.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(engine.jobs._dispatcher._store, "finish_job", hangs)
    run = asyncio.create_task(engine.jobs.run(alice, JobRequest(app=APP)))
    await reached.wait()
    run.cancel()
    await asyncio.wait({run}, timeout=2)

    assert run.cancelled() and engine.admission.running == 0
    assert "jobs.close_failed" in events(caplog)
    assert finished(caplog) == []


@pytest.mark.usefixtures("takes_2_5_s")
async def test_a_stop_that_cancels_an_async_job_while_its_result_is_stored_keeps_the_result(
    make_engine: EngineFactory,
    alice: ActorContext,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await make_engine(async_drain_timeout_s=0.02)
    await allot(engine, alice)
    store = engine.jobs._dispatcher._store
    write, reached, go_on = store.finish_job_with_result, asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> Any:
        reached.set()
        await go_on.wait()
        return await write(*args, **kwargs)

    monkeypatch.setattr(store, "finish_job_with_result", slow)
    job = await engine.jobs.submit(alice, queued())
    step = asyncio.create_task(engine.jobs.worker.run_once())
    await reached.wait()
    stopping = asyncio.create_task(engine.jobs.worker.drain())
    await asyncio.sleep(0.1)  # past the drain timeout: the job's task is cancelled
    assert not stopping.done()
    go_on.set()
    await asyncio.wait_for(asyncio.gather(stopping, step), timeout=5)

    assert (await engine.jobs.get(alice, job.id)).state == "succeeded"
    assert (await engine.jobs.result(alice, job.id)).content == b"the runner's words"
    assert finished(caplog) == [(str(job.id), "succeeded", 2.5)]
    assert "jobs.finish_missed" not in events(caplog) and "jobs.async_claim_lost" not in events(caplog)


async def test_a_clock_set_back_while_a_job_runs_gives_no_negative_time(
    make_engine: EngineFactory,
    alice: ActorContext,
    transport: ScriptedTransport,
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="livepeer_builder.services.failover")

    def answer(_: Runner, __: JobRequest, ___: str | None) -> RunnerReply:
        clock.advance(-1)
        return ScriptedTransport.ok(b"ok")

    transport.steps = [answer]
    engine = await make_engine()
    await allot(engine, alice)
    result = await engine.jobs.run(alice, JobRequest(app=APP))

    assert finished(caplog) == [(str(result.job.id), "succeeded", 0.0)]
