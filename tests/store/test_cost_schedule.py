"""When the engine asks for its jobs' charges (``services/cost_schedule.py``, D88). SQLite and PostgreSQL.

The clock is moved by hand and each step of the loop is run at the time the one before it named, so the times
of every read are exact. The last tests run the loop itself.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import insert, select, text

from livepeer_builder.contracts import ActorContext, UsagePage
from livepeer_builder.store import schema as t
from livepeer_builder.store.evidence import costs_to_work_out, open_costs_ended_after
from livepeer_builder.store.jobs import _job_values
from livepeer_builder.testing import FixedClock
from tests.store.books import Books, open_books
from tests.store.conftest import make_job

ADMIN = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
HOUR = 3600.0


class Asked:
    """The provider's feed, noting when each read of it began, in seconds from the start of the test."""

    def __init__(self, books: Books) -> None:
        self.books, self.away = books, False
        self.times: list[float] = []
        self.began = books.clock.now()
        self._page = books.ledger.page
        books.ledger.page = self.page  # type: ignore[method-assign]

    async def page(self, cursor: str | None, limit: int = 1000) -> UsagePage:
        self.times.append((self.books.clock.now() - self.began).total_seconds())
        if self.away:
            raise ConnectionError("Batteries is away")
        return await self._page(cursor, limit)


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    async with open_books(database_url, clock) as opened:
        yield opened


@pytest.fixture
async def asked(books: Books) -> Asked:
    """The feed of an engine that has just started: the read it makes as it starts is at 0."""
    feed = Asked(books)
    await books.costs.schedule.step()
    assert feed.times == [0]
    return feed


async def live(books: Books, seconds: float) -> None:
    """Let the loop live for ``seconds``: each step runs when the last one said, and never later."""
    schedule, until = books.costs.schedule, books.clock.now() + timedelta(seconds=seconds)
    while True:
        again = await schedule.step()
        assert again > books.clock.now(), "a step that is due at once would spin"
        if again > until:
            books.clock.advance((until - books.clock.now()).total_seconds())
            return
        books.clock.advance((again - books.clock.now()).total_seconds())


def charge(books: Books, session: str, row: str = "", eth: str = "1") -> None:
    books.ledger.charge(row or f"u-{session}", "m", session, eth, books.clock.now())


async def status(books: Books, job: UUID) -> str:
    cost = await books.store.get_projection(job)
    return "not stored" if cost is None else cost.status


async def test_a_job_s_cost_is_read_five_seconds_after_it_ended(books: Books, asked: Asked) -> None:
    books.clock.advance(100)
    job = await books.job("s1")
    charge(books, "s1")
    await live(books, 4)
    assert asked.times == [0] and await status(books, job) == "not stored"
    await live(books, 60)
    assert asked.times == [0, 105] and await status(books, job) == "observed"
    await live(books, HOUR - 100)  # it is final: no retry, and the next read is an hour after the last
    assert asked.times == [0, 105]


async def test_a_missing_charge_is_looked_for_twice_more_and_then_every_hour(
    books: Books, asked: Asked
) -> None:
    job = await books.job("s1")
    await live(books, 3 * HOUR)
    assert asked.times == [0, 5, 300, 1800, 5400, 9000]
    assert await status(books, job) == "pending"
    charge(books, "s1")
    await live(books, HOUR)
    assert asked.times[-1] == 12600 and await status(books, job) == "observed"


async def test_an_idle_engine_asks_once_an_hour(books: Books, asked: Asked) -> None:
    await live(books, 24 * HOUR)
    assert asked.times == [n * HOUR for n in range(25)][: len(asked.times)] and len(asked.times) in (24, 25)


async def test_a_job_that_paid_nobody_causes_no_read(books: Books, asked: Asked) -> None:
    job = await books.job("refused", payment="unpaid", state="failed")
    await live(books, HOUR - 1)
    assert asked.times == [0] and await status(books, job) == "none"


async def test_charges_another_job_s_read_brought_make_a_cost_final_without_a_request(
    books: Books, asked: Asked
) -> None:
    await books.job("s1")
    charge(books, "s1")
    books.clock.advance(3)
    charge(books, "s2")  # stored by the first job's read, two seconds later
    second = await books.job("s2", answered=1, unanswered=0)
    await live(books, 120)
    assert asked.times == [0, 5]
    assert await status(books, second) == "observed"


async def test_a_lost_answer_is_settled_by_the_first_retry(books: Books, asked: Asked) -> None:
    job = await books.job("s1", answered=1, unanswered=1)
    charge(books, "s1")
    await live(books, 299)
    assert asked.times == [0, 5] and await status(books, job) == "pending"
    await live(books, 2)
    assert asked.times == [0, 5, 300] and await status(books, job) == "observed"
    await live(books, 1800)
    assert asked.times == [0, 5, 300]


async def test_an_outage_uses_up_the_retries_and_causes_no_loop(books: Books, asked: Asked) -> None:
    job = await books.job("s1")
    charge(books, "s1")
    asked.away = True
    await live(books, 2 * HOUR)
    assert asked.times == [0, 5, 300, 1800, 5400]
    asked.away = False
    await live(books, HOUR)
    assert asked.times[-1] == 9000 and await status(books, job) == "observed"


async def test_an_outage_of_ten_minutes_ends_at_the_second_retry_and_raises_no_alert(
    books: Books, asked: Asked
) -> None:
    job = await books.job("s1")
    charge(books, "s1")
    asked.away = True
    await live(books, 600)
    asked.away = False
    for _ in range(60):
        await live(books, 60)
        assert (books.costs.pending_too_long or (0, None))[0] == 0
    assert await status(books, job) == "observed" and 1800 in asked.times


async def test_the_alert_is_raised_on_time_without_a_read(books: Books, asked: Asked) -> None:
    await books.job("s1")
    await live(books, HOUR - 1)
    assert books.costs.pending_too_long == (0, None)
    before = list(asked.times)
    await live(books, 61)
    assert books.costs.pending_too_long is not None and books.costs.pending_too_long[0] == 1
    assert asked.times == before


async def test_jobs_that_end_all_the_time_share_reads_five_seconds_apart(books: Books, asked: Asked) -> None:
    """One job a second for a minute, and the reads are those of a busy engine: one every five seconds."""
    jobs = []
    for number in range(60):
        jobs.append(await books.job(f"s{number}"))
        charge(books, f"s{number}")
        await live(books, 1)
    await live(books, 10)
    gaps = [b - a for a, b in zip(asked.times, asked.times[1:], strict=False)]
    assert min(gaps) >= 5 and len(asked.times) <= 15
    assert {await status(books, job) for job in jobs} == {"observed"}


async def test_an_engine_that_is_never_quiet_still_settles_a_lost_answer_and_a_crash(
    books: Books, asked: Asked
) -> None:
    """Any read at or after the time does it: also when the one at that time failed."""
    lost = await books.job("lost", answered=1, unanswered=1)
    crashed = await books.job("crashed", state="uncertain", answered=None, unanswered=None)
    charge(books, "lost"), charge(books, "crashed")
    for number in range(80):
        asked.away = number == 75  # the read due at five minutes
        await books.job(f"s{number}")
        charge(books, f"s{number}")
        await live(books, 4)
    assert [await status(books, job) for job in (lost, crashed)] == ["observed", "observed"]


async def test_a_restart_reads_at_once_and_remembers_what_is_open(books: Books, asked: Asked) -> None:
    job = await books.job("s1")
    charge(books, "s1")
    again = Books(books.store, books.clock, books.ledger)  # killed before the follow-up
    books.clock.advance(3)
    await again.costs.schedule.step()
    assert asked.times == [0, 3] and await status(books, job) == "observed"


async def test_an_admin_s_sync_is_a_read_like_any_other(books: Books, asked: Asked) -> None:
    await books.job("s1")
    await live(books, 4)
    await books.costs.sync_now(ADMIN)
    await live(books, 100)
    assert asked.times == [0, 4, 9]  # the follow-up waits until it is five seconds after that one


async def test_a_sync_waits_for_the_one_that_is_running(books: Books) -> None:
    running, reading, most = 0, asyncio.Event(), 0

    async def slow(cursor: str | None, limit: int = 1000) -> UsagePage:
        nonlocal running, most
        running += 1
        most = max(most, running)
        reading.set()
        await asyncio.sleep(0.01)
        running -= 1
        return UsagePage(items=(), next_cursor="")

    books.ledger.page = slow  # type: ignore[method-assign]
    await asyncio.gather(*(books.costs.sync_now(ADMIN) for _ in range(4)), books.costs.schedule.step())
    assert reading.is_set() and most == 1


async def test_what_is_due_is_found_in_the_index_of_the_open_costs(books: Books) -> None:
    """So it does not grow with the history: 2,000 jobs whose cost is final, and one that is open."""
    long_ago = books.clock.now() - timedelta(days=1)
    closed = [
        _job_values(make_job(books.clock).model_copy(update={"completed_at": long_ago}))
        | {"cost_open": False}
        for _ in range(2000)
    ]
    async with books.store.engine.begin() as conn:
        await conn.execute(insert(t.jobs), closed)
    await books.job("s1")
    assert await books.store.first_open_cost(long_ago - timedelta(days=1)) == books.clock.now()
    assert await plan_of(books, open_costs_ended_after(long_ago - timedelta(days=1))) == "lpb_jobs_cost_open"


async def plan_of(books: Books, query: Any) -> str:
    """The index the database reads for ``query`` as the engine sends it, or its whole plan when it is not
    the index of the open costs. A plan of the same question written by hand shows nothing: SQLite uses a
    partial index only for a condition written as the index has it (#317 review)."""
    async with books.store.engine.begin() as conn:
        sent = str(query.compile(conn.engine.sync_engine, compile_kwargs={"literal_binds": True}))
        if conn.dialect.name == "postgresql":
            await conn.execute(text("ANALYZE lpb_jobs"))
            plan = str((await conn.execute(text("EXPLAIN " + sent))).all())
        else:
            plan = str((await conn.execute(text("EXPLAIN QUERY PLAN " + sent))).all())
    return "lpb_jobs_cost_open" if "lpb_jobs_cost_open" in plan else plan


async def test_the_costs_to_work_out_are_found_in_that_index_too(books: Books) -> None:
    closed = [_job_values(make_job(books.clock)) | {"cost_open": False} for _ in range(2000)]
    async with books.store.engine.begin() as conn:
        await conn.execute(insert(t.jobs), closed)
    job = await books.job("s1")
    assert await books.store.jobs_for_projection() == [job]
    listed = (
        select(t.jobs.c.id)
        .outerjoin(t.cost_projections, t.cost_projections.c.job_id == t.jobs.c.id)
        .where(costs_to_work_out())
    )
    assert await plan_of(books, listed) == "lpb_jobs_cost_open"


# -- the loop ------------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def running_loop(books: Books) -> AsyncIterator[None]:
    stop = asyncio.Event()
    task = asyncio.create_task(books.costs.run(stop))
    try:
        yield
    finally:
        stop.set()
        async with asyncio.timeout(5):
            await task


async def until(what: Any) -> None:
    for _ in range(500):
        if what():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it never came")


async def test_the_loop_sleeps_until_a_job_ends_and_is_woken_once_for_many(books: Books) -> None:
    feed = Asked(books)
    steps = 0
    step = books.costs.schedule.step

    async def counted() -> Any:
        nonlocal steps
        steps += 1
        return await step()

    books.costs.schedule.step = counted  # type: ignore[method-assign]
    async with running_loop(books):
        await until(lambda: books.costs.last_synced_at is not None)
        job = await books.job("s1")
        charge(books, "s1")
        for _ in range(1000):
            books.costs.schedule.job_ended()
        await asyncio.sleep(0.05)
        assert (steps, feed.times) == (1, [0])  # no query for any of them: their time has not come
        books.clock.advance(5)
        books.costs.schedule._wake.set()  # the clock is moved by hand, so no timer ends the sleep
        await until(lambda: steps == 2)
        await until(lambda: books.costs.read_began == books.clock.now())
    assert feed.times == [0, 5] and await status(books, job) == "observed"


async def test_a_store_that_fails_is_tried_again_and_does_not_spin(
    books: Books, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def away(ended_after: object) -> None:
        raise ConnectionError("the database is away")

    monkeypatch.setattr(books.store, "first_open_cost", away)
    async with running_loop(books):
        await until(lambda: any(getattr(r, "event", "") == "costs.follow_up_failed" for r in caplog.records))
        await asyncio.sleep(0.05)
    failed = [r for r in caplog.records if getattr(r, "event", "") == "costs.follow_up_failed"]
    assert len(failed) == 1


class Ticking(FixedClock):
    """A clock that has moved on each time it is read, as a real one has."""

    def now(self) -> Any:
        self.advance(0.000001)
        return super().now()


async def test_an_engine_whose_clock_moves_reads_as_it_starts(database_url: str) -> None:
    """Found in review of #317: with a clock that moves between two reads of it, the first read was never due,
    and the loop asked the store again and again without ever asking the provider."""
    async with open_books(database_url, Ticking()) as books:
        feed = Asked(books)
        again = await books.costs.schedule.step()
        assert len(feed.times) == 1 and books.costs.read_began is not None
        assert again > books.clock.now() + timedelta(seconds=4)


async def test_a_job_that_ends_while_a_step_runs_still_has_its_follow_up(books: Books) -> None:
    """The step's queries were made before the job ended, and it is told of the end while it is due, so the
    notice changes nothing by itself: the loop takes it up when the step returns."""
    feed, step = Asked(books), books.costs.schedule.step
    ended: list[UUID] = []

    async def a_job_ends_meanwhile() -> Any:
        said = await step()
        if not ended and books.costs.read_began is not None:
            ended.append(await books.job("s1"))
            charge(books, "s1")
            books.costs.schedule.job_ended()
        return said

    books.costs.schedule.step = a_job_ends_meanwhile  # type: ignore[method-assign]
    async with running_loop(books):
        await until(lambda: bool(ended))
        await asyncio.sleep(0.02)
        books.clock.advance(5)
        books.costs.schedule._wake.set()  # the clock is moved by hand, so no timer ends the sleep
        await until(lambda: len(feed.times) == 2)
        await until(lambda: books.costs.last_synced_at == books.clock.now())
    assert feed.times == [0, 5] and await status(books, ended[0]) == "observed"


async def test_an_alert_another_process_settled_is_cleared_without_a_read(books: Books, asked: Asked) -> None:
    job = await books.job("s1")
    await live(books, HOUR + 61)
    assert books.costs.pending_too_long is not None and books.costs.pending_too_long[0] == 1
    other = Books(books.store, books.clock, books.ledger)  # ``lpb costs settle``, or an admin elsewhere
    charge(books, "s1")
    await other.sync()
    assert await status(books, job) == "observed"
    before = list(asked.times)
    await live(books, 61)
    assert books.costs.pending_too_long == (0, None)
    assert asked.times == before  # and the provider was not asked


async def test_an_admin_s_read_while_the_schedule_waits_its_turn_is_the_read_that_was_due(
    books: Books, asked: Asked
) -> None:
    """Found in review of #317: the schedule decided that a read was due, an admin's sync took the lock first,
    and the schedule then read the provider a second time straight after it."""
    await live(books, 0)
    await books.job("s1")
    books.costs.schedule.job_ended()
    books.clock.advance(5)
    still_due = books.costs.schedule._still_due

    async def an_admin_syncs_meanwhile(now: Any) -> bool:
        due = await still_due(now)
        await books.costs.sync_once()  # it ends before the schedule gets its turn
        return due

    books.costs.schedule._still_due = an_admin_syncs_meanwhile  # type: ignore[method-assign]
    again = await books.costs.schedule.step()
    assert asked.times == [0, 5]  # and not 5 twice
    assert again == books.clock.now() + timedelta(seconds=60)  # the minute's count; the next read is at 300
    books.clock.advance(1)
    await books.costs.sync_once()  # an admin's own request is always made
    assert asked.times == [0, 5, 6]
