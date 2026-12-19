"""ISS-35: whatever order things happened in, the costs the engine ends with are the ones one clean pass over
the provider's ledger gives, and its books balance. The main guard of cost sync and retention; the readable
cases are in ``test_replay.py`` and ``test_retention_effects.py``. SQLite and PostgreSQL.

A history is a list of steps: a job with the payment sessions it signed and how often, a charge of one of them
or of none, before its job paid or long after, a sync that reads the ledger in pages of any size (some rows
twice), a sync killed before or after any of its writes, a cursor the provider refuses, a job's end, minutes
and days passing, a purge.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, update

from livepeer_builder.contracts import SignedSession, UsagePage
from livepeer_builder.services.costs import CostService, CostSyncWorker
from livepeer_builder.services.policy import DefaultPolicy
from livepeer_builder.store import SqlStore, replay
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock
from tests.faults import Death, Killed, watch
from tests.store.books import ALLOCATION, Books, Ledger
from tests.store.conftest import make_attempt, make_job

WRITES = ("apply_usage", "settle_waited", "save_projection")
ALLOCATIONS = st.sampled_from([ALLOCATION, ALLOCATION, ALLOCATION, "second"])


@dataclass(frozen=True)
class Job:
    """Attempts, each with its payment sessions: what the signer said, and how often it did and did not
    answer (``None``: the engine stopped during the call)."""

    state: str
    attempts: tuple[tuple[tuple[str, int | None, int | None], ...], ...]
    allocation: str


@dataclass(frozen=True)
class Charge:
    """Of the ``session``-th payment session of its allocation, whether a job has paid it yet or not."""

    session: int | None
    eth: str
    usd: str | None
    status: str
    allocation: str


@dataclass(frozen=True)
class LastPaid:
    """A charge of the payment session that was paid last."""

    eth: str


@dataclass(frozen=True)
class Sync:
    page_size: int = 100
    read_twice: int = 0  # how many rows before its cursor each page repeats
    killed_at: int | None = None  # at which of its writes it dies
    written: bool = False  # after that write committed, rather than before it
    from_the_start: bool = False  # the provider refuses the cursor


@dataclass(frozen=True)
class End:
    """A running job ends."""


@dataclass(frozen=True)
class Days:
    days: float


@dataclass(frozen=True)
class Purge:
    jobs: int | None
    usage: int | None


jobs = st.builds(
    Job,
    state=st.sampled_from(["succeeded", "succeeded", "failed", "uncertain", "running"]),
    attempts=st.lists(
        st.lists(
            st.sampled_from(
                [
                    ("paid", 1, 0),
                    ("paid", 1, 0),
                    ("paid", 2, 0),
                    ("paid", 1, 1),
                    ("paid", None, None),
                    ("unknown", 0, 1),
                    ("unknown", None, None),
                    ("unpaid", 0, 0),
                ]
            ),
            max_size=2,
        ).map(tuple),
        min_size=1,
        max_size=2,
    ).map(tuple),
    allocation=ALLOCATIONS,
)
charges = st.builds(
    Charge,
    session=st.none() | st.integers(0, 6),
    eth=st.sampled_from(["1", "0.5", "0.000000000000000001"]),
    usd=st.sampled_from(["1", "0.25", None]),
    status=st.sampled_from(["applied", "applied", "applied", "ignored", "quarantined"]),
    allocation=ALLOCATIONS,
)
syncs = st.builds(
    Sync,
    page_size=st.integers(1, 4),
    read_twice=st.integers(0, 2),
    killed_at=st.none() | st.integers(0, 5),
    written=st.booleans(),
    from_the_start=st.sampled_from([False, False, True]),
)
days = st.builds(Days, st.sampled_from([0.004, 0.4, 2.0, 12.0, 31.0]))
purges = st.builds(Purge, jobs=st.sampled_from([None, 10]), usage=st.sampled_from([None, 10]))


@st.composite
def paid_jobs(draw: st.DrawFn) -> list[Any]:
    """A job with one payment session, its charges, and perhaps a sync: the ordinary case, so that the rest of
    a history has something to go wrong with."""
    state = draw(st.sampled_from(["succeeded", "succeeded", "uncertain"]))
    told: list[Any] = [Job(state, ((("paid", 1, 0),),), ALLOCATION)]
    told += [LastPaid("1") for _ in range(draw(st.integers(0, 2)))]
    return told + draw(st.lists(st.just(Sync(page_size=1)) | syncs, max_size=1))


# What takes several steps in a row to reach, so that chance alone would seldom find it.
chapters = st.one_of(
    st.lists(st.one_of(jobs, charges, syncs, st.just(End()), days, purges), min_size=1, max_size=3),
    paid_jobs(),
    paid_jobs(),
    st.tuples(st.just(Days(31.0)), purges),
    st.tuples(st.just(Days(31.0)), purges, syncs),
)  # fmt: skip
histories = st.lists(chapters, min_size=3, max_size=9).map(
    lambda told: [step for chapter in told for step in chapter]
)


class Paged(Ledger):
    """Pages that repeat the last rows of the page before, as a provider that pages by time may."""

    read_twice = 0

    async def page(self, cursor: str | None, limit: int = 1000) -> UsagePage:
        page = await super().page(cursor, limit)
        start = int(cursor[1:]) if cursor else 0
        repeated = tuple(self.rows[max(0, start - self.read_twice) : start])
        return page.model_copy(update={"items": repeated + page.items})


class History:
    """One engine living through the steps."""

    def __init__(self, store: SqlStore) -> None:
        self.clock, self.ledger = FixedClock(), Paged(page_size=100)
        self.books = Books(store, self.clock, self.ledger)
        self.store = store
        self._paid: dict[str, int] = {}  # how many payment sessions each allocation has had
        self._charged: dict[str, int] = {}  # the last of them that has a charge
        self._running: list[UUID] = []

    async def live(self, step: Any) -> None:
        match step:
            case Job():
                await self._job(step)
            case Charge():
                self._charge(
                    None if step.session is None else f"{step.allocation}-{step.session}", step.eth,
                    usd=step.usd, status=step.status, allocation=step.allocation,
                )  # fmt: skip
            case LastPaid():
                self._charge(f"{ALLOCATION}-{self._paid[ALLOCATION] - 1}", step.eth)
            case Sync():
                await self._sync(step)
            case End() if self._running:
                await self.store.finish_job(self._running.pop(), "succeeded", None, None, self.clock.now())
            case Days():
                self.books.days(step.days)
                if step.days >= 1:  # a charge comes seconds before its id, never days: those are nobody's now
                    for allocation, charged in self._charged.items():
                        self._paid[allocation] = max(self._paid.get(allocation, 0), charged + 1)
            case Purge():
                await self.books.purge(jobs=step.jobs, usage=step.usage)

    def _charge(self, session: str | None, eth: str, **fields: Any) -> None:
        if session is not None:
            allocation, number = session.rsplit("-", 1)
            self._charged[allocation] = max(self._charged.get(allocation, 0), int(number))
        self.ledger.charge(f"u{len(self.ledger.rows):03}", "m", session, eth, self.clock.now(), **fields)

    def _signed(self, allocation: str, state: str, answered: int | None, unanswered: int | None) -> Any:
        session = None
        if state == "paid":
            number = self._paid.get(allocation, 0)
            self._paid[allocation] = number + 1
            session = f"{allocation}-{number}"
        return SignedSession(
            manifest_id="m", payment_session_id=session, payment_state=state,  # type: ignore[arg-type]
            match="matched" if session else "unmatched", answered=answered, unanswered=unanswered,
        )  # fmt: skip

    async def _job(self, step: Job) -> None:
        job = make_job(self.clock, state=step.state)
        await self.store.create_job(job, None)
        for number, entries in enumerate(step.attempts, start=1):
            sessions = tuple(self._signed(step.allocation, *entry) for entry in entries)
            paid = any(state == "paid" for state, _, _ in entries)
            attempt = make_attempt(job.id, self.clock, number, allocation_id=step.allocation).model_copy(
                update={"sessions": sessions, "payment_sent": paid}
            )
            await self.store.start_attempt(attempt)
            await self.store.finish_attempt(attempt)
        if step.state == "running":
            self._running.append(job.id)

    async def _sync(self, step: Sync) -> None:
        self.ledger.page_size, self.ledger.read_twice = step.page_size, step.read_twice
        if step.from_the_start:
            async with self.store.engine.begin() as conn:
                await conn.execute(update(t.cost_cursor).values(resume_cursor="no longer taken"))
        if step.killed_at is None:
            await self.books.sync()
            return
        death = Death(*WRITES, number=step.killed_at)
        same = SqlStore(self.store.engine)
        store = watch(same, after=death) if step.written else watch(same, before=death)
        worker = CostSyncWorker(self.ledger, store)
        with contextlib.suppress(Killed):
            await CostService(store, DefaultPolicy(), self.clock, worker).sync_once()


@contextlib.asynccontextmanager
async def three_stores(database_url: str, directory: Path) -> AsyncIterator[tuple[SqlStore, ...]]:
    urls = (database_url, *(f"sqlite+aiosqlite:///{directory / name}.db" for name in ("stored", "rebuilt")))
    async with contextlib.AsyncExitStack() as stack:
        stores = []
        for url in urls:
            stores.append(await SqlStore.connect(url))
            stack.push_async_callback(stores[-1].close)
        yield tuple(stores)


async def emptied(store: SqlStore) -> None:
    async with store.engine.begin() as conn:
        for table in (*reversed(replay.COPIED), t.events):
            await conn.execute(delete(table))


async def check(stores: tuple[SqlStore, ...], steps: list[Any]) -> None:
    live, stored, rebuilt = stores
    for store in stores:
        await emptied(store)
    history = History(live)
    for step in steps:
        await history.live(step)
    history.ledger.page_size, history.ledger.read_twice = 100, 0
    await history.books.sync()  # the next sync that is left alone

    await replay.copy_books(live.engine, stored.engine)
    await replay.copy_books(live.engine, rebuilt.engine)
    await replay.reset_derived(rebuilt.engine)
    await Books(rebuilt, history.clock, history.ledger).sync()
    assert await replay.compare(stored.engine, rebuilt.engine) == []
    report = await history.books.reconcile()
    assert report.balanced is True, report


def test_any_history_ends_in_the_costs_of_one_clean_pass_and_balances(
    database_url: str, tmp_path: Path
) -> None:
    examples = 200 if database_url.startswith("sqlite") else 60
    with asyncio.Runner() as runner:
        opened = three_stores(database_url, tmp_path)
        stores = runner.run(opened.__aenter__())
        try:

            @settings(max_examples=examples, deadline=None, suppress_health_check=list(HealthCheck))
            @given(steps=histories)
            def holds(steps: list[Any]) -> None:
                runner.run(check(stores, steps))

            holds()
        finally:
            runner.run(opened.__aexit__(None, None, None))
