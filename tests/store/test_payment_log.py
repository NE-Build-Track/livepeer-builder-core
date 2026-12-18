"""What a job paid is stored with its attempt and with its end (ISS-49, ``store/payment_log.py``), and
migration 0027. SQLite and PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import insert, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import Attempt, Job, SignedSession, SyncCheckpoint
from livepeer_builder.services.cost_classes import classify
from livepeer_builder.services.costs import CostService, CostSyncWorker
from livepeer_builder.services.policy import DefaultPolicy
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FakeUsageSource, FixedClock
from tests.store.conftest import make_attempt, make_job
from tests.store.test_usage_fee_migration import usage_row


@pytest.fixture
async def sql(database_url: str) -> AsyncIterator[SqlStore]:
    store = await SqlStore.connect(database_url)
    yield store
    await store.close()


def paid(session: str | None = "ps-1", **counts: int) -> SignedSession:
    match = "matched" if session else "unmatched"
    return SignedSession(manifest_id="m-1", payment_session_id=session, match=match, **counts)  # type: ignore[arg-type]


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


# -- migration 0027 -----------------------------------------------------------------------------------


@pytest.fixture
async def engine(database_url: str) -> Any:
    made = create_engine(database_url)
    yield made
    await made.dispose()


async def test_a_session_recorded_after_a_later_one_is_stored_with_its_manifest(
    engine: AsyncEngine, clock: FixedClock
) -> None:
    """Found by John in review of #315. The later session is recorded first, so the earlier one's place is
    stored with no manifest. Its own report then brought the manifest in memory only, and the stored row kept
    none: in this slice its charges were never matched."""
    from livepeer_builder.contracts import PaymentReport
    from livepeer_builder.services.evidence import _with_session

    await upgrade(engine)
    sql = SqlStore(engine)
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


async def session_rows(engine: AsyncEngine) -> list[tuple[str, str | None]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT match_status, payment_session_id FROM lpb_payment_sessions ORDER BY manifest_id")
        )
        return [(match, session) for match, session in rows]


async def at_0026(engine: AsyncEngine, clock: FixedClock, *ids: str | None) -> list[Job]:
    """One ended job for each id, matched with it when it has one, as the release at 0026 left them."""
    await upgrade(engine)
    sql, jobs = SqlStore(engine), []
    for _ in ids:
        job = make_job(clock)
        await sql.create_job(job, None)
        jobs.append(job)
        await sql.start_attempt(make_attempt(job.id, clock, allocation_id="a1"))
    await downgrade(engine, "0026")
    entries = sa_payment_sessions()
    async with engine.begin() as conn:
        for n, (job, session) in enumerate(zip(jobs, ids, strict=True)):
            await conn.execute(
                insert(entries).values(
                    job_id=str(job.id), attempt_number=1, seq=0, manifest_id=f"m-{n}",
                    payment_session_id=session, match_status="matched" if session else "unmatched",
                    payment_state="paid",
                )
            )  # fmt: skip
    return jobs


def sa_payment_sessions() -> Any:
    """The table at 0026: without the counts."""
    from sqlalchemy import column, table

    kept = [c for c in t.payment_sessions.columns if c.name not in ("answered", "unanswered")]
    return table("lpb_payment_sessions", *(column(c.name, c.type) for c in kept))


async def test_the_upgrade_keeps_every_match_and_knows_no_count(
    engine: AsyncEngine, clock: FixedClock
) -> None:
    jobs = await at_0026(engine, clock, "ps-1", "ps-2", None)
    await upgrade(engine)
    assert await current_revision(engine) == head_revision()
    assert await session_rows(engine) == [("matched", "ps-1"), ("matched", "ps-2"), ("unmatched", None)]
    sql = SqlStore(engine)
    for job in jobs:
        [session] = await stored(sql, job)
        assert (session.answered, session.unanswered) == (None, None)


async def test_an_id_two_entries_hold_is_taken_from_both_and_the_engine_starts(
    engine: AsyncEngine, clock: FixedClock
) -> None:
    jobs = await at_0026(engine, clock, "ps-1", "ps-1", "ps-2")  # no release made such a pair
    await upgrade(engine)
    assert await session_rows(engine) == [("ambiguous", None), ("ambiguous", None), ("matched", "ps-2")]
    sql = SqlStore(engine)
    versions = []
    for job in jobs:
        found = await sql.job_for_projection(job.id)
        assert found is not None
        versions.append(found[1])
    assert versions == [1, 1, 0]  # their stored costs are worked out again


async def test_the_downgrade_drops_what_it_added_and_the_release_before_can_go_on(
    engine: AsyncEngine, clock: FixedClock
) -> None:
    await upgrade(engine)
    sql = SqlStore(engine)
    job, attempt = await running(sql, clock, paid(answered=2, unanswered=0))
    await sql.finish_job(job.id, "succeeded", None, None, clock.now(), attempts=[attempt])
    await sql.apply_usage([usage_row("u1", "ps-1", "0.1")], SyncCheckpoint(resume_cursor=None))
    found = await sql.job_for_projection(job.id)
    assert found is not None
    async with engine.begin() as conn:  # it waits for the second charge, from the job's current evidence
        await conn.execute(
            text(
                "INSERT INTO lpb_cost_projections (job_id, status, fee_eth, row_count, attempts, updated_at, "
                "evidence_version, revision) VALUES (:job, 'pending', '0.1', 1, '[]', :at, :version, 0)"
            ),
            {"job": str(job.id), "at": clock.now(), "version": found[1]},
        )
    await downgrade(engine, "0026")
    async with engine.connect() as conn:  # the release before works it out again, by its own rule
        ahead = await conn.execute(
            text(
                "SELECT j.evidence_version > p.evidence_version FROM lpb_jobs j "
                "JOIN lpb_cost_projections p ON p.job_id = j.id"
            )
        )
        assert [bool(each) for each in ahead.scalars()] == [True]
    async with engine.connect() as conn:
        jobs, sessions, indexes = await conn.run_sync(
            lambda sync: (
                {c["name"] for c in inspect(sync).get_columns("lpb_jobs")},
                {c["name"] for c in inspect(sync).get_columns("lpb_payment_sessions")},
                {i["name"]: bool(i["unique"]) for i in inspect(sync).get_indexes("lpb_payment_sessions")},
            )
        )
    assert "cost_open" not in jobs and not {"answered", "unanswered"} & sessions
    assert indexes["lpb_payment_sessions_session"] is False
    assert await session_rows(engine) == [("matched", "ps-1")]
    await upgrade(engine)  # what a release before it wrote has no counts, and is held to none
    assert await stored(sql, job) == (paid().model_copy(update={"recorded": False}),)
