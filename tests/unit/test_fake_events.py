"""ISS-46: the events feed on every side of the facade: the FakeEngine, the engine, and the engine over REST
(``test_fake_engine_contract.py``). A test of an application that follows the feed meets what it will meet."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from livepeer_builder.contracts import AttemptCost, Fees, Job, JobCost, JobRequest
from livepeer_builder.errors import AccessDenied, CursorExpired, InvalidRequest, JobFailed
from livepeer_builder.testing import FakeEngine, Reply, runner
from tests.unit.test_fake_engine_contract import ADMIN, ALICE, APP, BOB, Side, side  # noqa: F401 - a fixture

READER = ALICE.model_copy(update={"permissions": ALICE.permissions | {"events.read"}})
OTHER = BOB.model_copy(update={"permissions": READER.permissions})
REQUEST = JobRequest(app=APP, operation_ref="order-1")


async def test_a_job_and_its_usage_are_the_same_events_on_every_side(side: Side) -> None:  # noqa: F811
    async with side() as engine:
        assert (await engine.events.after(READER, 0)).events == ()
        job = (await engine.jobs.run(READER, REQUEST)).job
        await engine.jobs.report_usage(READER, job.id, {"tokens": 3})
        await engine.jobs.report_usage(READER, job.id, {"tokens": 3})  # a repeat stores nothing
        with pytest.raises(InvalidRequest):
            await engine.jobs.report_usage(READER, job.id, {"tokens": 4})
        page = await engine.events.after(READER, 0)
        first = await engine.events.after(READER, 0, limit=1)
        held = await engine.jobs.get(READER, job.id)
    assert [(event.sequence, event.type, event.id) for event in page.events] == [
        (1, "job.created", f"job:{job.id}:created"),
        (2, "job.finished", f"job:{job.id}:finished"),
        (3, "usage.reported", f"job:{job.id}:usage"),
    ]
    assert {(event.tenant_id, event.actor_id, event.operation_ref) for event in page.events} == {
        ("default", "alice", "order-1")
    }
    created, finished, reported = (Job.model_validate(event.payload) for event in page.events)
    assert (created.state, created.attempts, created.completed_at) == ("running", (), None)
    assert (finished.state, finished.usage) == ("succeeded", None)
    assert reported == held
    assert (page.next_cursor, first.next_cursor, first.epoch) == (3, 1, page.epoch)


async def test_a_stream_is_created_before_it_has_an_attempt_on_every_side(side: Side) -> None:  # noqa: F811
    """Its attempt is stored when a runner is tried, so an application cannot count on one in the first event."""
    async with side(chunks=(b"a",)) as engine:
        assert engine.jobs.streaming is not None
        stream = await engine.jobs.streaming.stream(READER, REQUEST)
        assert [chunk async for chunk in stream] == [b"a"]
        await stream.aclose()
        created, finished = (await engine.events.after(READER, 0)).events
    assert (created.type, created.payload["state"], created.payload["attempts"]) == (
        "job.created",
        "running",
        [],
    )
    assert (finished.type, len(finished.payload["attempts"])) == ("job.finished", 1)


async def test_a_failed_job_finishes_on_every_side(side: Side) -> None:  # noqa: F811
    async with side(fails=True) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(READER, REQUEST)
        events = (await engine.events.after(READER, 0)).events
    assert [event.type for event in events] == ["job.created", "job.finished"]
    assert Job.model_validate(events[-1].payload) == failed.value.job


async def test_a_cancelled_job_finishes_on_every_side(side: Side) -> None:  # noqa: F811
    async with side() as engine:
        queued = await engine.jobs.submit(READER, REQUEST.model_copy(update={"mode": "async"}))
        (created,) = (await engine.events.after(READER, 0)).events
        assert Job.model_validate(created.payload) == queued
        await engine.jobs.cancel(READER, queued.id)
        await engine.jobs.cancel(READER, queued.id)  # a repeat ends nothing
        events = (await engine.events.after(READER, created.sequence)).events
    assert [(event.type, event.payload["failure"]["reason"]) for event in events] == [
        ("job.finished", "cancelled")
    ]


async def test_who_reads_what_and_what_is_refused_on_every_side(side: Side) -> None:  # noqa: F811
    async with side() as engine:
        await engine.jobs.run(READER, REQUEST)
        assert (await engine.events.after(OTHER, 0)).events == ()
        assert len((await engine.events.after(ADMIN, 0)).events) == 2
        with pytest.raises(AccessDenied):
            await engine.events.after(ALICE, 0)
        with pytest.raises(InvalidRequest):
            await engine.events.after(READER, -1)
        epoch = (await engine.events.after(READER, 0)).epoch
        for cursor, sent in ((3, None), (1, "another")):
            with pytest.raises(CursorExpired) as expired:
                await engine.events.after(READER, cursor, epoch=sent)
            assert (expired.value.floor, expired.value.resume_after) == (0, 2)
            assert expired.value.epoch == epoch
        assert (await engine.events.after(READER, 2, epoch=epoch)).next_cursor == 2


def cost_of(job: Job, fee: str, status: str = "observed") -> JobCost:
    fees = Fees(fee_eth=Decimal(fee), row_count=1)
    at = datetime(2026, 12, 1, tzinfo=UTC)
    return JobCost(
        job_id=job.id, status=status, fees=fees, billable=fees, first_observed_at=at, updated_at=at,
        attempts=(AttemptCost(attempt_number=1, cost_class="delivered", fees=fees),),
    )  # type: ignore[arg-type]  # fmt: skip


async def test_the_fakes_costs_come_from_record_cost() -> None:
    engine = FakeEngine(runners=[runner(APP)])
    job = (await engine.jobs.run(READER, REQUEST)).job
    engine.record_cost(cost_of(job, "0.1", "pending"))  # not final: no event
    assert (await engine.costs.for_job(READER, job.id)).status == "pending"
    assert engine.record_cost(cost_of(job, "0.1")).status == "observed"
    engine.record_cost(cost_of(job, "0.10"))  # the same amount says nothing new
    assert engine.record_cost(cost_of(job, "0.2")).status == "corrected"
    events = (await engine.events.after(READER, 2)).events
    assert [(event.type, event.id) for event in events] == [
        ("cost.observed", f"cost:{job.id}:r1"),
        ("cost.corrected", f"cost:{job.id}:r2"),
    ]
    assert JobCost.model_validate(events[-1].payload) == await engine.costs.for_job(READER, job.id)


async def test_a_changed_payload_does_not_change_the_log_on_any_side(side: Side) -> None:  # noqa: F811
    async with side() as engine:
        await engine.jobs.run(READER, REQUEST)
        kept = (await engine.events.after(READER, 0)).model_copy(deep=True)
        for event in (await engine.events.after(READER, 0)).events:
            event.payload["attempts"].append("changed")
            event.payload.pop("id")
        assert await engine.events.after(READER, 0) == kept


async def test_the_fakes_log_is_purged_and_renamed_as_the_engines() -> None:
    engine = FakeEngine(runners=[runner(APP)], replies={(APP, ""): Reply()})
    await engine.jobs.run(READER, REQUEST)
    log = engine.jobs.log
    assert await log.purge_events(datetime(2020, 1, 1, tzinfo=UTC)) == 0
    assert await log.purge_events(datetime.now(UTC)) == 2
    with pytest.raises(CursorExpired) as expired:
        await engine.events.after(READER, 1)
    assert expired.value.resume_after == 2
    before = expired.value.epoch
    assert await log.new_epoch() != before
    with pytest.raises(CursorExpired):
        await engine.events.after(READER, 2, epoch=before)
