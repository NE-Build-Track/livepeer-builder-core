"""ISS-28, D71 Q4: the ended jobs whose cost is still pending (``PendingCostReads``). SQLite and PostgreSQL.

Pending is what cost classification says of an ended job: one of its manifests that may have charged
(not ``unpaid``) waits for usage, ``unmatched`` or ``matched`` with no ``applied`` row yet. A running job
is not counted (its cost is pending until it ends), nor one that ended after the cut-off. Like
classification, a stored projection that still stands for the job is read in place of its rows.
"""

from collections.abc import AsyncIterator
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import update

from livepeer_builder.contracts import CostStatus, Fees, JobCost, SyncCheckpoint, UsageRow
from livepeer_builder.store import SqlStore, schema
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_attempt, make_job


@pytest.fixture
async def sql(database_url: str) -> AsyncIterator[SqlStore]:
    store = await SqlStore.connect(database_url)
    yield store
    await store.close()


async def ended(
    sql: SqlStore, clock: FixedClock, manifest: str | None, *, actor: str = "alice", state: str = "succeeded"
) -> UUID:
    job = make_job(clock, actor=actor, state=state)
    await sql.create_job(job, None)
    await sql.start_attempt(make_attempt(job.id, clock))
    manifests = (manifest,) if manifest else ()
    await sql.finish_attempt(make_attempt(job.id, clock, manifest_ids=manifests, allocation_id="a1"))
    return job.id


async def set_session(sql: SqlStore, job_id: UUID, **columns: str) -> None:
    sessions = schema.payment_sessions
    async with sql.engine.begin() as conn:
        await conn.execute(update(sessions).where(sessions.c.job_id == str(job_id)).values(**columns))


def applied(row_id: str, session: str, manifest: str, clock: FixedClock) -> UsageRow:
    return UsageRow(
        id=row_id, event_id=None, status="applied", manifest_id=manifest, allocation_id="a1",
        payment_session_id=session, request_id=None, pipeline=None, computed_fee_eth=Decimal(1),
        computed_fee_usd=None, currency=None, created_at=clock.now(),
    )  # fmt: skip


async def test_only_ended_jobs_whose_usage_has_not_arrived_are_pending(
    sql: SqlStore, clock: FixedClock
) -> None:
    unmatched = await ended(sql, clock, "m-unmatched")
    clock.advance(60)
    arrived = await ended(sql, clock, "m-arrived")
    await sql.apply_usage(
        [applied("u-1", "s-arrived", "m-arrived", clock)], SyncCheckpoint(resume_cursor="c1")
    )
    await sql.match_sessions(())
    matched_waiting = await ended(sql, clock, "m-matched")
    await set_session(sql, matched_waiting, match_status="matched", payment_session_id="s-none-yet")
    refused = await ended(sql, clock, "m-refused")
    await set_session(sql, refused, payment_state="unpaid")
    free = await ended(sql, clock, None)  # nothing signed: no cost at all
    ambiguous = await ended(sql, clock, "m-ambiguous")
    await set_session(sql, ambiguous, match_status="ambiguous")  # usage came; the join was not unique
    running = await ended(sql, clock, "m-running", state="running")
    clock.advance(60)

    count, listed = await sql.pending_costs_ended_before(clock.now())
    assert count == 2 and [job_id for job_id, _ in listed] == [unmatched, matched_waiting]  # oldest first
    assert {arrived, refused, free, ambiguous, running}.isdisjoint(job_id for job_id, _ in listed)
    assert listed[0][1] < listed[1][1]  # when each ended


async def test_the_cut_off_the_scope_and_the_limit(sql: SqlStore, clock: FixedClock) -> None:
    first = await ended(sql, clock, "m-1")
    clock.advance(60)
    cutoff = clock.now()
    await ended(sql, clock, "m-2")  # ended at the cut-off: not before it
    bobs = await ended(sql, clock, "m-3", actor="bob")
    clock.advance(60)

    assert (await sql.pending_costs_ended_before(cutoff))[0] == 1
    count, oldest = await sql.pending_costs_ended_before(clock.now(), limit=1)
    assert count == 3 and [job_id for job_id, _ in oldest] == [first]
    assert (await sql.pending_costs_ended_before(clock.now(), "default", "bob"))[1][0][0] == bobs
    assert (await sql.pending_costs_ended_before(clock.now(), "default", "alice"))[0] == 2
    assert (await sql.pending_costs_ended_before(clock.now(), "elsewhere"))[0] == 0


async def project(sql: SqlStore, clock: FixedClock, job_id: UUID, status: CostStatus) -> None:
    found = await sql.job_for_projection(job_id)
    assert found is not None
    cost = JobCost(
        job_id=job_id, status=status, fees=Fees(fee_eth=Decimal(1), fee_usd=None, row_count=1), attempts=(),
        first_observed_at=clock.now(), updated_at=clock.now(),
    )  # fmt: skip
    await sql.save_projection(cost, evidence_version=found[1])


async def test_a_projection_that_stands_for_the_job_is_read_in_place_of_its_rows(
    sql: SqlStore, clock: FixedClock
) -> None:
    """Usage retention deletes a matched session's rows and keeps the job (#231 review): its projection,
    stored after it ended from its current evidence, still says what classification says."""
    observed, pending, stale = [await ended(sql, clock, f"m-{n}") for n in range(3)]
    for job_id in (observed, pending, stale):
        await set_session(sql, job_id, match_status="matched", payment_session_id=f"s-{job_id}")
    clock.advance(60)
    await project(sql, clock, observed, "observed")
    await project(sql, clock, pending, "pending")
    await project(sql, clock, stale, "observed")
    jobs = schema.jobs
    async with sql.engine.begin() as conn:  # evidence changed since: the projection no longer stands
        await conn.execute(
            update(jobs).where(jobs.c.id == str(stale)).values(evidence_version=jobs.c.evidence_version + 1)
        )

    count, listed = await sql.pending_costs_ended_before(clock.now())
    assert count == 2 and {job_id for job_id, _ in listed} == {pending, stale}
