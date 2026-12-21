"""ISS-46: the event log (D75). Every change to a job, its usage or its final cost writes its event in the
same transaction, on SQLite and on PostgreSQL.

What a consumer relies on: an event is there exactly when its change is, sequence order is commit order,
and an id is never written twice.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import event, insert, select, text, update

from livepeer_builder.contracts import (
    ActorContext,
    AttemptCost,
    Failure,
    Fees,
    Job,
    JobCost,
    JobRequest,
    MeasuredUsage,
    ResultRef,
    add_fees,
    billable_fees,
)
from livepeer_builder.store import SqlStore, create_engine, upgrade
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_attempt, make_job

ALICE = ActorContext(actor_id="alice", permissions=frozenset({"jobs.run"}))
FAILED = Failure(kind="runner_error", message="boom")


@pytest.fixture
async def sql(database_url: str) -> AsyncIterator[SqlStore]:
    store = await SqlStore.connect(database_url)
    yield store
    await store.close()


async def log(store: SqlStore) -> list[dict[str, Any]]:
    async with store.engine.connect() as conn:
        rows = (await conn.execute(select(t.events).order_by(t.events.c.sequence))).mappings()
        return [dict(row) for row in rows]


async def written(store: SqlStore) -> list[tuple[int, str]]:
    return [(row["sequence"], row["id"]) for row in await log(store)]


def running(clock: FixedClock, **fields: Any) -> Job:
    return make_job(clock, state="running").model_copy(update={"completed_at": None, **fields})


def usage(clock: FixedClock, tokens: int = 3) -> MeasuredUsage:
    return MeasuredUsage(quantities={"tokens": tokens}, source="app_reported", reported_at=clock.now())


# -- jobs and usage --------------------------------------------------------------------------------------


async def test_a_job_writes_created_then_finished_with_the_job_as_stored(
    sql: SqlStore, clock: FixedClock
) -> None:
    job = running(clock, operation_ref="order-1")
    await sql.create_job(job, "fp")
    await sql.start_attempt(make_attempt(job.id, clock))
    await sql.finish_attempt(make_attempt(job.id, clock, manifest_ids=("m-1",), allocation_id="a-1"))
    clock.advance(5)
    result = ResultRef(storage="inline", content_type="application/json", size_bytes=3, sha256="0" * 64)
    assert await sql.finish_job(job.id, "succeeded", None, result, clock.now())

    created, finished = await log(sql)
    assert [created["id"], finished["id"]] == [f"job:{job.id}:created", f"job:{job.id}:finished"]
    assert [created["sequence"], finished["sequence"]] == [1, 2]
    assert [created["type"], finished["type"]] == ["job.created", "job.finished"]
    for row in (created, finished):
        assert (row["schema_version"], row["tenant_id"], row["actor_id"]) == (1, "default", "alice")
        assert (row["job_id"], row["operation_ref"]) == (str(job.id), "order-1")
    stored = await sql.get_job(job.id)
    assert stored is not None
    assert finished["payload"] == stored.model_dump(mode="json")  # the attempts and their payments included
    assert created["payload"]["state"] == "running" and created["payload"]["attempts"] == []
    assert created["occurred_at"] == job.created_at and finished["occurred_at"] == stored.completed_at


async def test_a_job_that_ended_is_not_finished_twice(sql: SqlStore, clock: FixedClock) -> None:
    """A cancel that lands after the success has committed changes nothing, and says nothing."""
    job = running(clock)
    await sql.create_job(job, None)
    assert await sql.finish_job(job.id, "succeeded", None, None, clock.now())
    assert not await sql.finish_job(job.id, "failed", FAILED, None, clock.now())
    (_, finished) = await log(sql)
    assert finished["payload"]["state"] == "succeeded"


async def test_a_queued_job_is_created_queued_and_finishes_with_its_result(
    sql: SqlStore, clock: FixedClock
) -> None:
    job = running(clock, state="queued", mode="async")
    await sql.enqueue_job(job, None, JobRequest(app="a/b", mode="async"), ALICE)
    claimed = await sql.claim_job(job.id, clock.now())
    assert claimed is not None
    result = ResultRef(storage="stored", content_type="text/plain", size_bytes=2, sha256="0" * 64)
    assert await sql.finish_job_with_result(job.id, result, b"ok", clock.now(), claim=claimed[3])
    created, finished = await log(sql)
    assert created["payload"]["state"] == "queued"  # and no event for the claim: there is no job.started
    assert finished["payload"]["state"] == "succeeded" and finished["payload"]["result"]["size_bytes"] == 2


async def test_a_claim_that_lost_the_job_writes_no_event(sql: SqlStore, clock: FixedClock) -> None:
    job = running(clock, state="queued", mode="async")
    await sql.enqueue_job(job, None, JobRequest(app="a/b", mode="async"), ALICE)
    assert await sql.claim_job(job.id, clock.now()) is not None
    result = ResultRef(storage="stored", content_type="text/plain", size_bytes=2, sha256="0" * 64)
    assert not await sql.finish_job_with_result(job.id, result, b"ok", clock.now(), claim=99)
    assert not await sql.finish_job(job.id, "failed", FAILED, None, clock.now(), claim=99)
    assert [row["type"] for row in await log(sql)] == ["job.created"]


async def test_a_cancelled_job_and_every_expired_one_are_finished(sql: SqlStore, clock: FixedClock) -> None:
    jobs = [running(clock, state="queued", mode="async") for _ in range(3)]
    for job in jobs:
        await sql.enqueue_job(job, None, JobRequest(app="a/b", mode="async"), ALICE)
    assert await sql.cancel_queued(jobs[0].id, FAILED, clock.now())
    clock.advance(60)
    late = running(clock, state="queued", mode="async")
    await sql.enqueue_job(late, None, JobRequest(app="a/b", mode="async"), ALICE)
    assert await sql.expire_queued(clock.now() - timedelta(seconds=30), FAILED, clock.now()) == 2
    finished = [row["job_id"] for row in await log(sql) if row["type"] == "job.finished"]
    assert finished[0] == str(jobs[0].id) and sorted(finished[1:]) == sorted(str(j.id) for j in jobs[1:])
    assert [seq for seq, _ in await written(sql)] == list(range(1, 8))  # one each, and no hole


async def test_a_retry_is_a_job_of_its_own(sql: SqlStore, clock: FixedClock) -> None:
    """D57: the failed job it supersedes gets no event; the two share their operation_ref."""
    failed = running(clock, operation_ref="r")
    await sql.create_job(failed, "fp")
    await sql.finish_job(failed.id, "failed", FAILED, None, clock.now())
    again = running(clock, operation_ref="r")
    await sql.create_job(again, "fp", retry_of=failed.id)
    rows = await log(sql)
    assert [(row["type"], row["job_id"]) for row in rows] == [
        ("job.created", str(failed.id)),
        ("job.finished", str(failed.id)),
        ("job.created", str(again.id)),
    ]
    assert {row["operation_ref"] for row in rows} == {"r"}


async def test_usage_is_reported_once(sql: SqlStore, clock: FixedClock) -> None:
    job = running(clock)
    await sql.create_job(job, None)
    await sql.finish_job(job.id, "succeeded", None, None, clock.now())
    clock.advance(1)
    assert await sql.set_usage_once(job.id, usage(clock))
    assert not await sql.set_usage_once(job.id, usage(clock, tokens=9))
    reported = (await log(sql))[-1]
    assert (reported["id"], reported["type"]) == (f"job:{job.id}:usage", "usage.reported")
    assert reported["payload"]["usage"]["quantities"] == {"tokens": 3}
    assert reported["occurred_at"] == clock.now()
    assert len(await log(sql)) == 3


async def test_a_change_that_fails_after_its_event_takes_the_event_with_it(
    sql: SqlStore, clock: FixedClock
) -> None:
    job = running(clock)
    await sql.create_job(job, None)

    def dies(*_: Any) -> None:
        raise RuntimeError("the process died before the commit")

    event.listen(sql.engine.sync_engine, "commit", dies)
    try:
        with pytest.raises(RuntimeError):
            await sql.finish_job(job.id, "succeeded", None, None, clock.now())
    finally:
        event.remove(sql.engine.sync_engine, "commit", dies)
    stored = await sql.get_job(job.id)
    assert stored is not None and stored.state == "running"
    assert [row["type"] for row in await log(sql)] == ["job.created"]
    assert await sql.finish_job(job.id, "succeeded", None, None, clock.now())
    assert [seq for seq, _ in await written(sql)] == [1, 2]  # its number was given back too


async def test_an_event_outlives_its_job(sql: SqlStore, clock: FixedClock) -> None:
    job = running(clock)
    await sql.create_job(job, None)
    await sql.finish_job(job.id, "succeeded", None, None, clock.now())
    await sql.maintenance.purge(clock.now() + timedelta(days=10), 1, None)
    assert await sql.get_job(job.id) is None
    assert [row["type"] for row in await log(sql)] == ["job.created", "job.finished"]


# -- order -----------------------------------------------------------------------------------------------


async def test_a_later_event_is_never_visible_before_an_earlier_one(sql: SqlStore, clock: FixedClock) -> None:
    """The property a cursor needs. With an identity column, 11 can commit before 10, and a reader that
    moved to 11 never sees 10. The counter row makes the second writer wait for the first to commit."""
    if sql.engine.dialect.name != "postgresql":
        pytest.skip("SQLite has one writer at a time")
    first, second = running(clock), running(clock)
    holding, release = asyncio.Event(), asyncio.Event()

    async def slow() -> None:
        async with sql.engine.begin() as conn:
            await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            await conn.execute(update(t.event_log).values(next_sequence=t.event_log.c.next_sequence + 1))
            holding.set()
            await release.wait()
            await conn.execute(insert(t.events).values(_row(1, first, clock)))

    writer = asyncio.create_task(slow())
    await holding.wait()
    other = asyncio.create_task(sql.create_job(second, None))
    await asyncio.sleep(0.2)
    assert not other.done() and await log(sql) == []  # 2 is not there before 1 is
    release.set()
    await asyncio.gather(writer, other)
    assert [seq for seq, _ in await written(sql)] == [1, 2]


def _row(sequence: int, job: Job, clock: FixedClock) -> dict[str, Any]:
    return {
        "sequence": sequence,
        "id": f"job:{job.id}:created",
        "type": "job.created",
        "schema_version": 1,
        "occurred_at": clock.now(),
        "tenant_id": job.tenant_id,
        "actor_id": job.actor_id,
        "job_id": str(job.id),
        "operation_ref": None,
        "payload": {},
    }


async def test_many_writers_at_once_leave_no_hole_and_no_repeat(sql: SqlStore, clock: FixedClock) -> None:
    jobs = [running(clock) for _ in range(12)]
    await asyncio.gather(*(sql.create_job(job, None) for job in jobs))
    await asyncio.gather(*(sql.finish_job(job.id, "succeeded", None, None, clock.now()) for job in jobs))
    rows = await written(sql)
    assert [seq for seq, _ in rows] == list(range(1, 25)) and len({name for _, name in rows}) == 24


async def test_a_database_with_no_counter_row_refuses_the_write(sql: SqlStore, clock: FixedClock) -> None:
    """Never a job with no event, silently."""
    async with sql.engine.begin() as conn:
        await conn.execute(t.event_log.delete())
    with pytest.raises(RuntimeError, match="lpb_event_log"):
        await sql.create_job(running(clock), None)


# -- costs -----------------------------------------------------------------------------------------------


def fees(eth: str, usd: str | None = None, rows: int = 1) -> Fees:
    return Fees(fee_eth=Decimal(eth), fee_usd=None if usd is None else Decimal(usd), row_count=rows)


def cost(job_id: UUID, clock: FixedClock, *attempts: tuple[str, Fees], status: str = "observed") -> JobCost:
    parts = tuple(
        AttemptCost(attempt_number=n, cost_class=kind, fees=fee)  # type: ignore[arg-type]
        for n, (kind, fee) in enumerate(attempts, start=1)
    )
    return JobCost(
        job_id=job_id,
        status=status,  # type: ignore[arg-type]
        fees=add_fees(part.fees for part in parts),
        attempts=parts,
        first_observed_at=clock.now(),
        updated_at=clock.now(),
        billable=billable_fees(parts),
    )


async def ended(sql: SqlStore, clock: FixedClock) -> UUID:
    job = running(clock, operation_ref="r")
    await sql.create_job(job, None)
    await sql.finish_job(job.id, "succeeded", None, None, clock.now())
    return job.id


async def costs_of(sql: SqlStore) -> list[tuple[str, str, str]]:
    """Each cost event's type, revision and total, oldest first."""
    return [
        (row["type"], row["id"].rsplit(":", 1)[1], row["payload"]["fees"]["fee_eth"])
        for row in await log(sql)
        if row["type"].startswith("cost.")
    ]


async def test_the_first_final_cost_is_observed_and_the_same_again_is_nothing(
    sql: SqlStore, clock: FixedClock
) -> None:
    job_id = await ended(sql, clock)
    pending = await sql.save_projection(
        cost(job_id, clock, ("pending", fees("0", rows=0)), status="pending"), evidence_version=0
    )
    assert pending.status == "pending" and await costs_of(sql) == []
    clock.advance(1)
    stored = await sql.save_projection(cost(job_id, clock, ("delivered", fees("1.50"))), evidence_version=1)
    assert stored.status == "observed" and await costs_of(sql) == [("cost.observed", "r1", "1.50")]
    row = (await log(sql))[-1]
    assert row["id"] == f"cost:{job_id}:r1" and row["occurred_at"] == clock.now()
    assert (row["tenant_id"], row["actor_id"], row["operation_ref"]) == ("default", "alice", "r")
    assert JobCost.model_validate(row["payload"]) == stored == await sql.get_projection(job_id)

    # the same amounts, written another way, from newer evidence: the version moves, and nothing is said
    again = await sql.save_projection(cost(job_id, clock, ("delivered", fees("1.5"))), evidence_version=2)
    assert again.status == "observed" and len(await costs_of(sql)) == 1
    assert job_id not in await sql.jobs_for_projection()


async def test_a_changed_cost_is_a_correction_whatever_label_it_came_with(
    sql: SqlStore, clock: FixedClock
) -> None:
    job_id = await ended(sql, clock)
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("1"))), evidence_version=1)
    stored = await sql.save_projection(cost(job_id, clock, ("delivered", fees("2"))), evidence_version=2)
    assert stored.status == "corrected"
    kept = await sql.save_projection(
        cost(job_id, clock, ("delivered", fees("2"))), evidence_version=3
    )  # classify always says observed
    assert kept.status == "corrected"  # the label its last change gave it
    assert await costs_of(sql) == [("cost.observed", "r1", "1"), ("cost.corrected", "r2", "2")]
    assert (await log(sql))[-1]["payload"]["status"] == "corrected"


async def test_a_fee_that_moves_between_attempts_is_a_correction(sql: SqlStore, clock: FixedClock) -> None:
    """Same total: but ``billable`` is the delivered attempts' alone."""
    job_id = await ended(sql, clock)
    before = cost(job_id, clock, ("failed_after_payment", fees("1")), ("delivered", fees("2")))
    after = cost(job_id, clock, ("failed_after_payment", fees("2")), ("delivered", fees("1")))
    assert before.fees == after.fees
    await sql.save_projection(before, evidence_version=1)
    assert (await sql.save_projection(after, evidence_version=2)).status == "corrected"
    assert [kind for kind, *_ in await costs_of(sql)] == ["cost.observed", "cost.corrected"]


async def test_a_missing_usd_price_is_not_the_same_as_zero(sql: SqlStore, clock: FixedClock) -> None:
    job_id = await ended(sql, clock)
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("1", "0"))), evidence_version=1)
    stored = await sql.save_projection(cost(job_id, clock, ("delivered", fees("1"))), evidence_version=2)
    assert stored.status == "corrected" and stored.fees.fee_usd is None


async def test_a_cost_pending_again_is_compared_with_what_was_last_said(
    sql: SqlStore, clock: FixedClock
) -> None:
    """A payment found late puts a final cost back to pending. The interim row is no baseline."""
    job_id = await ended(sql, clock)
    final = cost(job_id, clock, ("delivered", fees("1")))
    await sql.save_projection(final, evidence_version=1)
    waiting = cost(job_id, clock, ("delivered", fees("1")), ("pending", fees("0", rows=0)), status="pending")
    assert (await sql.save_projection(waiting, evidence_version=2)).status == "pending"
    back = await sql.save_projection(final, evidence_version=3)  # it was nothing: the row is as it was
    assert back.status == "observed" and back.attempts == final.attempts and len(await costs_of(sql)) == 1
    await sql.save_projection(waiting, evidence_version=4)
    more = cost(job_id, clock, ("delivered", fees("1")), ("failed_after_payment", fees("3")))
    assert (await sql.save_projection(more, evidence_version=5)).status == "corrected"
    assert [rev for _, rev, _ in await costs_of(sql)] == ["r1", "r2"]


async def test_when_the_last_cost_event_is_gone_the_stored_final_cost_is_the_baseline(
    sql: SqlStore, clock: FixedClock
) -> None:
    job_id = await ended(sql, clock)
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("1"))), evidence_version=1)
    async with sql.engine.begin() as conn:
        await conn.execute(t.events.delete())
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("1"))), evidence_version=2)
    assert await costs_of(sql) == []
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("4"))), evidence_version=3)
    assert await costs_of(sql) == [("cost.corrected", "r2", "4")]


async def test_a_slower_sync_never_rewinds_a_cost(sql: SqlStore, clock: FixedClock) -> None:
    job_id = await ended(sql, clock)
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("1"))), evidence_version=1)
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("2"))), evidence_version=5)
    late = await sql.save_projection(cost(job_id, clock, ("delivered", fees("1"))), evidence_version=3)
    assert (
        late.fees.fee_eth == Decimal(2) and late.status == "corrected"
    )  # what is stored, not what it brought
    assert [rev for _, rev, _ in await costs_of(sql)] == ["r1", "r2"]
    await sql.save_projection(cost(job_id, clock, ("delivered", fees("3"))), evidence_version=6)
    assert [rev for _, rev, _ in await costs_of(sql)] == ["r1", "r2", "r3"]


@pytest.mark.parametrize("already", [False, True], ids=["the first cost", "a correction"])
async def test_two_saves_at_once_write_one_event(sql: SqlStore, clock: FixedClock, already: bool) -> None:
    job_id = await ended(sql, clock)
    if already:
        await sql.save_projection(cost(job_id, clock, ("delivered", fees("1"))), evidence_version=1)
    one, two = await asyncio.gather(
        *(
            sql.save_projection(cost(job_id, clock, ("delivered", fees(eth))), evidence_version=2)
            for eth in ("2", "3")
        )
    )
    stored = await sql.get_projection(job_id)
    said = await costs_of(sql)
    assert said[-1][2] == str(stored.fees.fee_eth if stored else None)  # the last word is what is stored
    assert len({rev for _, rev, _ in said}) == len(said)  # and no id was taken twice
    assert stored in (one, two)


async def test_newer_evidence_is_never_lost_to_an_older_save_that_came_first(
    sql: SqlStore, clock: FixedClock
) -> None:
    job_id = await ended(sql, clock)
    await asyncio.gather(
        *(
            sql.save_projection(cost(job_id, clock, ("delivered", fees(str(n)))), evidence_version=n)
            for n in range(1, 9)
        )
    )
    stored, said = await sql.get_projection(job_id), await costs_of(sql)
    assert stored is not None and stored.fees.fee_eth == Decimal(8)
    assert said[-1][2] == "8" and [rev for _, rev, _ in said] == [f"r{n}" for n in range(1, len(said) + 1)]


# -- the migration --------------------------------------------------------------------------------------


async def test_the_migration_starts_an_empty_log_and_counts_final_costs_as_said(
    database_url: str, clock: FixedClock
) -> None:
    """No backfill (D75 point 7): a cost that was final before the log is revision 1, so its next change is a
    correction and not a first observation."""
    engine = create_engine(database_url)
    await upgrade(engine, "0023")
    jobs = {status: make_job(clock) for status in ("observed", "corrected", "pending", "none")}
    async with engine.begin() as conn:
        for status, job in jobs.items():
            await conn.execute(
                text(
                    "INSERT INTO lpb_jobs (id, tenant_id, actor_id, mode, app, state, created_at, completed_at) "
                    "VALUES (:id, 'default', 'alice', 'immediate', 'a/b', 'succeeded', :now, :now)"
                ),
                {"id": str(job.id), "now": clock.now()},
            )
            await conn.execute(
                text(
                    "INSERT INTO lpb_cost_projections (job_id, status, fee_eth, row_count, updated_at) "
                    "VALUES (:id, :status, '1', 1, :now)"
                ),
                {"id": str(job.id), "status": status, "now": clock.now()},
            )
    await upgrade(engine)
    store = SqlStore(engine)
    async with engine.connect() as conn:
        found = await conn.execute(select(t.cost_projections.c.job_id, t.cost_projections.c.revision))
        revisions = {job_id: revision for job_id, revision in found}
        counter = (await conn.execute(select(t.event_log))).mappings().one()
        floor = (await conn.execute(select(t.event_floor.c.floor))).scalar_one()
    assert revisions == {
        str(job.id): (1 if status in ("observed", "corrected") else 0) for status, job in jobs.items()
    }
    assert counter["next_sequence"] == 1 and len(counter["epoch"]) == 36 and floor == 0
    assert await log(store) == []

    await store.save_projection(
        cost(jobs["observed"].id, clock, ("delivered", fees("7"))), evidence_version=1
    )
    await store.save_projection(cost(jobs["pending"].id, clock, ("delivered", fees("8"))), evidence_version=1)
    assert await costs_of(store) == [("cost.corrected", "r2", "7"), ("cost.observed", "r1", "8")]
    corrected = next(row["payload"] for row in await log(store) if row["type"] == "cost.corrected")
    assert [(a["attempt_number"], a["cost_class"]) for a in corrected["attempts"]] == [
        (1, "delivered")
    ]  # repaired

    await downgrade(engine, "0023")
    await upgrade(engine)  # an engine that went back wrote no events: the log starts again
    assert await log(store) == []
    await engine.dispose()


async def test_usage_set_directly_is_written_once_too_and_a_missing_job_is_no_error(
    sql: SqlStore, clock: FixedClock
) -> None:
    """``set_usage``, which a store without the conditional write offers alone (#294 review)."""
    job = running(clock)
    await sql.create_job(job, None)
    await sql.set_usage(job.id, usage(clock))
    await sql.set_usage(job.id, usage(clock, tokens=9))  # the job and its event would differ
    await sql.set_usage(UUID(int=7), usage(clock))  # purged since it was read
    stored = await sql.get_job(job.id)
    assert stored is not None and stored.usage == usage(clock)
    await sql.create_job(running(clock), None)
    assert [sequence for sequence, _ in await written(sql)] == [1, 2, 3]  # no number taken for nothing


async def test_tasks_take_turns_on_an_in_memory_database(clock: FixedClock) -> None:
    """It has one connection. Two transactions at once on it would commit each other's writes, or fail with
    "SQL statements in progress" (#297's first run)."""
    store = await SqlStore.connect("sqlite+aiosqlite:///:memory:")
    jobs = [running(clock) for _ in range(12)]
    await asyncio.gather(*(store.create_job(job, None) for job in jobs))
    await asyncio.gather(*(store.finish_job(job.id, "succeeded", None, None, clock.now()) for job in jobs))
    assert [sequence for sequence, _ in await written(store)] == list(range(1, 25))
    await store.close()
