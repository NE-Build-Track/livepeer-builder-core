"""What a job paid is stored with its attempt and with its end (ISS-49, ``store/payment_log.py``). SQLite
and PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import Attempt, Job, SignedSession, SyncCheckpoint, UsageRow
from livepeer_builder.services.cost_classes import classify
from livepeer_builder.services.costs import CostService, CostSyncWorker
from livepeer_builder.services.policy import DefaultPolicy
from livepeer_builder.store import SqlStore
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FakeUsageSource, FixedClock
from tests.store.books import ALLOCATION
from tests.store.conftest import make_attempt, make_job


@pytest.fixture
async def sql(database_url: str) -> AsyncIterator[SqlStore]:
    store = await SqlStore.connect(database_url)
    yield store
    await store.close()


def paid(session: str | None = "ps-1", **counts: int) -> SignedSession:
    match = "matched" if session else "unmatched"
    return SignedSession(manifest_id="m-1", payment_session_id=session, match=match, **counts)  # type: ignore[arg-type]


def usage_row(row_id: str, session: str, eth: str) -> UsageRow:
    return UsageRow(
        id=row_id, event_id=None, status="applied", manifest_id=None, allocation_id=ALLOCATION,
        payment_session_id=session, request_id=None, pipeline=None, computed_fee_eth=Decimal(eth),
        computed_fee_usd=None, currency=None, created_at=FixedClock().now(),
    )  # fmt: skip


async def running(sql: SqlStore, clock: FixedClock, *sessions: SignedSession) -> tuple[Job, Attempt]:
    job = make_job(clock, state="running")
    await sql.create_job(job, None)
    attempt = make_attempt(job.id, clock)
    await sql.start_attempt(attempt)
    sent = any(session.payment_state == "paid" for session in sessions)
    return job, attempt.model_copy(update={"sessions": sessions, "payment_sent": sent})


async def stored(sql: SqlStore, job: Job) -> tuple[SignedSession, ...]:
    found = await sql.get_job(job.id)
    assert found is not None
    return found.attempts[0].sessions


async def cost_open(engine: AsyncEngine, job: Job) -> bool:
    async with engine.connect() as conn:
        found = await conn.execute(select(t.jobs.c.cost_open).where(t.jobs.c.id == str(job.id)))
        return bool(found.scalar_one())


async def test_the_end_of_a_job_stores_its_counts_and_marks_its_cost_as_open(
    sql: SqlStore, clock: FixedClock
) -> None:
    job, attempt = await running(sql, clock, paid())
    await sql.record_payment_evidence(attempt)
    assert await stored(sql, job) == (paid(),) and not await cost_open(sql.engine, job)
    ended = attempt.model_copy(update={"sessions": (paid(answered=3, unanswered=1),)})
    assert await sql.finish_job(job.id, "succeeded", None, None, clock.now(), attempts=[ended])
    assert await stored(sql, job) == (paid(answered=3, unanswered=1),)
    assert await cost_open(sql.engine, job)


async def test_every_ended_job_s_cost_is_open_until_its_final_cost_is_stored(
    sql: SqlStore, clock: FixedClock
) -> None:
    """A free job's too: its cost is ``none``, and that is stored once, like any other."""
    paid_job, attempt = await running(sql, clock, paid(answered=1, unanswered=0))
    free, _ = await running(sql, clock)
    costs = CostService(sql, DefaultPolicy(), clock, CostSyncWorker(FakeUsageSource(), sql))
    assert await sql.jobs_for_projection() == []
    for job, attempts in ((paid_job, [attempt]), (free, [])):
        assert await sql.finish_job(job.id, "succeeded", None, None, clock.now(), attempts=attempts)
        assert await cost_open(sql.engine, job)
    await costs.sync_once()
    assert await cost_open(sql.engine, paid_job) and not await cost_open(sql.engine, free)
    await sql.apply_usage([usage_row("u1", "ps-1", "0.1")], SyncCheckpoint(resume_cursor=None))
    await costs.sync_once()
    assert not await cost_open(sql.engine, paid_job)


async def test_a_cost_stored_from_older_evidence_does_not_close_it(sql: SqlStore, clock: FixedClock) -> None:
    job, attempt = await running(sql, clock, paid(answered=1, unanswered=0))
    await sql.finish_job(job.id, "succeeded", None, None, clock.now(), attempts=[attempt])
    found = await sql.job_for_projection(job.id)
    assert found is not None
    await sql.apply_usage([usage_row("u1", "ps-1", "0.1")], SyncCheckpoint(resume_cursor=None))
    cost = classify(found[0], [usage_row("u0", "ps-1", "9")]).model_copy(update={"updated_at": clock.now()})
    assert cost.status == "observed"
    await sql.save_projection(cost, evidence_version=found[1])
    assert await cost_open(sql.engine, job) and await sql.jobs_for_projection() == [job.id]


async def test_a_job_that_had_ended_is_changed_by_no_second_end(sql: SqlStore, clock: FixedClock) -> None:
    job, attempt = await running(sql, clock, paid(answered=1, unanswered=0))
    assert await sql.finish_job(job.id, "succeeded", None, None, clock.now(), attempts=[attempt])
    late = attempt.model_copy(update={"sessions": (paid(answered=9, unanswered=9),)})
    assert not await sql.finish_job(job.id, "failed", None, None, clock.now(), attempts=[late])
    assert await stored(sql, job) == (paid(answered=1, unanswered=0),)


async def test_what_is_known_of_a_payment_is_never_taken_back(sql: SqlStore, clock: FixedClock) -> None:
    job, attempt = await running(sql, clock, paid(answered=3, unanswered=1))
    await sql.finish_attempt(attempt)
    stale = SignedSession(manifest_id="m-1", payment_state="unknown", answered=1, unanswered=0)
    await sql.finish_attempt(attempt.model_copy(update={"sessions": (stale,)}))
    await sql.finish_attempt(attempt.model_copy(update={"sessions": (paid("ps-other"),)}))
    assert await stored(sql, job) == (paid(answered=3, unanswered=1),)


async def test_two_sessions_under_one_manifest_are_two_rows(sql: SqlStore, clock: FixedClock) -> None:
    both = (paid("ps-1", answered=1, unanswered=0), paid("ps-2", answered=2, unanswered=0))
    job, attempt = await running(sql, clock, *both)
    await sql.finish_attempt(attempt)
    await sql.finish_attempt(attempt)
    assert await stored(sql, job) == both


async def test_one_payment_session_belongs_to_one_attempt(sql: SqlStore, clock: FixedClock) -> None:
    _, first = await running(sql, clock, paid())
    await sql.finish_attempt(first)
    _, second = await running(sql, clock, paid())
    with pytest.raises(IntegrityError):
        await sql.finish_attempt(second)


async def test_new_evidence_on_an_ended_job_opens_its_cost_again(sql: SqlStore, clock: FixedClock) -> None:
    job, attempt = await running(sql, clock, paid(answered=1, unanswered=0))
    await sql.record_payment_evidence(attempt)
    assert not await cost_open(sql.engine, job)  # it runs: nothing to follow up yet
    await sql.finish_job(job.id, "succeeded", None, None, clock.now(), attempts=[attempt])
    async with sql.engine.begin() as conn:
        await conn.execute(update(t.jobs).values(cost_open=False))
    await sql.record_payment_evidence(attempt)
    assert await cost_open(sql.engine, job)


async def test_a_jobs_end_and_late_evidence_for_it_never_lock_each_other_out(
    sql: SqlStore, clock: FixedClock
) -> None:
    """Both lock the attempt first, then its sessions, then the job (D54)."""
    for _ in range(10):
        job, attempt = await running(sql, clock, paid(None, answered=1, unanswered=0))
        async with asyncio.timeout(20):
            ended, *_ = await asyncio.gather(
                sql.finish_job(job.id, "succeeded", None, None, clock.now(), attempts=[attempt]),
                *(sql.record_payment_evidence(attempt) for _ in range(4)),
            )
        assert ended and len(await stored(sql, job)) == 1


async def test_a_session_recorded_after_a_later_one_is_stored_with_its_manifest(
    sql: SqlStore, clock: FixedClock
) -> None:
    """Found by John in review of #315. The later session is recorded first, so the earlier one's place is
    stored with no manifest. Its own report then brought the manifest in memory only, and the stored row kept
    none: in this slice its charges were never matched."""
    from livepeer_builder.contracts import PaymentReport
    from livepeer_builder.services.evidence import _with_session

    job, attempt = await running(sql, clock)
    later = PaymentReport(manifest_id="m1", payment_session_id="ps-1", answered=1, seq=1)
    attempt = _with_session(attempt, later, "paid").model_copy(update={"payment_sent": True})
    await sql.record_payment_evidence(attempt)
    assert [(s.manifest_id, s.payment_state) for s in await stored(sql, job)] == [
        ("", "unpaid"),
        ("m1", "paid"),
    ]
    earlier = PaymentReport(manifest_id="m0", payment_session_id="ps-0", answered=1, seq=0)
    attempt = _with_session(attempt, earlier, "paid", final=True)
    await sql.record_payment_evidence(attempt)
    kept = [
        (s.manifest_id, s.payment_session_id, s.payment_state, s.answered) for s in await stored(sql, job)
    ]
    assert kept == [("m0", "ps-0", "paid", 1), ("m1", "ps-1", "paid", None)]
    assert [s.manifest_id for s in attempt.sessions] == ["m0", "m1"]


async def test_an_intent_that_names_nothing_and_lost_its_answer_is_kept(
    sql: SqlStore, clock: FixedClock
) -> None:
    """Review of #315. A transport remembers a session with no manifest, loses the signer's answer, and says
    ``answered=0`` with no count of what got no answer. Nothing named it, so it was dropped, at the intent
    and at the end of the call: a charge there may be, with no record and no cost left open."""
    from livepeer_builder.contracts import PaymentReport
    from livepeer_builder.services.evidence import _with_session

    job, attempt = await running(sql, clock)
    lost = PaymentReport(manifest_id="", answered=0)
    attempt = _with_session(attempt, lost, "unknown")  # the intent, before the signer is asked
    await sql.record_payment_evidence(attempt)
    attempt = _with_session(attempt, lost, lost.payment_state, final=True)  # the end of the call
    await sql.finish_job(job.id, "uncertain", None, None, clock.now(), attempts=[attempt])
    kept = [(s.manifest_id, s.payment_state, s.answered, s.unanswered) for s in await stored(sql, job)]
    assert kept == [("", "unknown", 0, None)]
    assert await cost_open(sql.engine, job)
    nothing = PaymentReport(manifest_id="")  # and one that says nothing at all is still nothing
    assert _with_session((await running(sql, clock))[1], nothing, "unknown").sessions == ()
