"""One ``jobs.finished`` line for each running job that ends, so an operator can follow jobs in the log."""

import logging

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
    assert [getattr(record, "event", "") for record in caplog.records] == ["jobs.finish_missed"]
