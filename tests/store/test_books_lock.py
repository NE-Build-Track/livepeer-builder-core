"""The books lock (``lock_books``, ``store/evidence.py``): what it keeps apart, and whether PostgreSQL needs it
(ISS-49, left open). SQLite and PostgreSQL.

Each test holds one operation inside its transaction, after it has looked and before it commits, runs the
other, and then lets the first go. Both orders. With the lock the second waits. The ``locked`` fixture runs a
test a second time, on PostgreSQL only, at READ COMMITTED, with ``lock_books`` doing nothing in every module
that holds it.

The books are the oracle. After both have committed, the ledger is read again from the start, as when the
provider refuses the cursor. Then each applied charge must be counted in exactly one place (``places``),
reconciliation must balance, and ``lpb costs verify`` must find no difference.

What they show without the lock, on PostgreSQL:

- A sync, ``settle_waited`` and the write of a late id lose nothing beside a purge. The rows they share keep
  them apart where they meet: the job's row, the payment's row. A row a purge has deleted and not committed
  is still there to a sync, and a row it has committed is counted already.
- ``lpb costs settle`` does need it. An id given while a purge takes its charge counts that charge twice: in
  the purged total and on the job. A write-off over an allocation fails on a job a purge takes, and nothing
  is written.
"""

import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import timedelta
from decimal import Decimal
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from livepeer_builder.errors import InvalidRequest, NotFound
from livepeer_builder.runtime.cost_settlement import settle
from livepeer_builder.runtime.cost_verification import verify_books
from livepeer_builder.store import evidence, payment_answers, purged, sql
from livepeer_builder.store import jobs as job_writes
from livepeer_builder.store import schema as t
from livepeer_builder.store.charges import attributed
from livepeer_builder.store.purged import counted, of_purged_job
from livepeer_builder.testing import FixedClock
from tests.store.books import ALLOCATION, Books, open_books
from tests.store.test_payment_answers import WHO, unnamed

FIRST = pytest.mark.parametrize("purge_first", [True, False], ids=["purge first", "other first"])


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    """On SQLite an operation waits a minute for the lock here, not the engine's 5 s: a CI machine that stalls
    while the first operation is held would otherwise fail the second with ``database is locked``."""
    async with open_books(database_url, clock) as opened:
        if database_url.startswith("sqlite"):
            event.listen(opened.store.engine.sync_engine, "checkout", _wait_a_minute)
        yield opened


def _wait_a_minute(connection: Any, *_: Any) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA busy_timeout=60000")
    cursor.close()


async def _no_lock(_: AsyncConnection) -> None:
    """The books lock, taken nowhere."""


# The modules that import the lock by name. ``runtime/cost_settlement.py`` imports it from ``evidence`` as it runs.
HOLDERS = {
    "livepeer_builder.store.evidence",
    "livepeer_builder.store.sql",
    "livepeer_builder.store.retention",
}


def _take_the_lock_nowhere(database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """On PostgreSQL only. On SQLite the lock is also what makes a transaction the one writer before it reads:
    without it, a writer that read first fails with ``database is locked`` once the other commits."""
    if database_url.startswith("sqlite"):
        pytest.skip("on SQLite the lock makes a transaction the one writer: the question is PostgreSQL's")
    names = [name for name in list(sys.modules) if name.startswith("livepeer_builder.")]
    holders = {
        name for name in names if getattr(sys.modules[name], "lock_books", None) is evidence.lock_books
    }
    assert holders >= HOLDERS, f"lock_books is no longer imported by name into {sorted(HOLDERS - holders)}"
    for name in holders:
        monkeypatch.setattr(sys.modules[name], "lock_books", _no_lock)


@pytest.fixture(params=[True, False], ids=["with the lock", "without the lock"])
def locked(request: pytest.FixtureRequest, database_url: str, monkeypatch: pytest.MonkeyPatch) -> bool:
    if not request.param:
        _take_the_lock_nowhere(database_url, monkeypatch)
    return bool(request.param)


@pytest.fixture
def without_the_lock(database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _take_the_lock_nowhere(database_url, monkeypatch)


class Hold:
    """Stops an operation inside its transaction, the first time ``name`` of ``module`` has returned and
    ``when`` holds for its arguments, until ``go`` is set."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        module: ModuleType,
        name: str,
        when: Callable[..., bool] = lambda *_: True,
    ) -> None:
        self.reached, self.go = asyncio.Event(), asyncio.Event()
        original = getattr(module, name)

        async def held(*args: Any, **kwargs: Any) -> Any:
            done = await original(*args, **kwargs)
            if not self.reached.is_set() and when(*args):
                self.reached.set()
                await self.go.wait()
            return done

        monkeypatch.setattr(module, name, held)


def has_rows(_: AsyncConnection, rows: Any, *__: Any) -> bool:
    return bool(rows)


async def waiting_on_a_lock(books: Books) -> bool:
    """On PostgreSQL: a backend of this test's database waits for a lock, the advisory lock or a row's."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with books.store.engine.connect() as conn:
        return bool((await conn.execute(query)).scalar_one())


async def blocks(books: Books, two: "asyncio.Future[Any]") -> bool:
    """Whether ``two`` is held up by the first operation. On PostgreSQL it must be seen waiting for a lock: a
    slow start is not taken for one (review of #341). SQLite shows nobody who waits, so there a second that has
    not finished after a moment is taken as waiting, the weaker check."""
    if books.store.engine.dialect.name != "postgresql":
        await asyncio.wait({two}, timeout=0.3)
        return not two.done()
    for _ in range(400):
        if two.done():
            return False
        if await waiting_on_a_lock(books):
            return not two.done()
        await asyncio.sleep(0.05)
    return False


async def interleave(
    books: Books,
    hold: Hold,
    first: Coroutine[Any, Any, Any],
    second: Coroutine[Any, Any, Any],
    *,
    waits: bool,
    refused: tuple[type[BaseException], ...] = (),
) -> tuple[Any, Any]:
    """Run ``first`` to its hold, then ``second`` until it is seen to wait or has finished, then let ``first``
    go. Asserts whether ``second`` waited: a second that does not wait must finish while the first is held.
    Returns what each returned, or the error it raised when the test expects it (``refused``). Any other error
    is raised here, so that reading the ledger again afterwards cannot hide a write that failed (#341)."""
    one = asyncio.ensure_future(first)
    tasks = [one]
    try:
        async with asyncio.timeout(60):
            reached = asyncio.ensure_future(hold.reached.wait())
            await asyncio.wait({one, reached}, return_when=asyncio.FIRST_COMPLETED)
            reached.cancel()
            assert hold.reached.is_set(), f"the first ended before its hold: {await one!r}"
            two = asyncio.ensure_future(second)
            tasks.append(two)
            if waits:
                assert await blocks(books, two), "the second did not wait for the first"
            else:
                await asyncio.wait({two}, timeout=20)
                assert two.done(), "the second waited for the first"
    finally:
        hold.go.set()
        done = await asyncio.gather(*tasks, return_exceptions=True)
    for result in done:
        if isinstance(result, BaseException) and not isinstance(result, refused):
            raise result
    return done[0], done[1]


async def places(books: Books) -> dict[str, list[str]]:
    """Where the books count each applied charge of the ledger: on a kept job, in the purged total, as a purged
    job's that is still cached, or as nobody's. A charge in no place is lost, and one in two counted twice."""
    usage, deleted = t.usage_rows.c, t.purged_usage.c
    applied = usage.status == "applied"
    where = {
        "job": select(usage.id).where(applied, attributed()),
        "purged total": select(deleted.id).where(deleted.counted.is_(True)),
        "purged job": select(usage.id).where(applied, ~attributed(), ~counted(), of_purged_job()),
        "nobody": select(usage.id).where(applied, ~attributed(), ~counted(), ~of_purged_job()),
    }
    async with books.store.engine.connect() as conn:
        found = {place: set((await conn.execute(query)).scalars()) for place, query in where.items()}
    charges = [row.id for row in books.ledger.rows if row.status == "applied"]
    return {row_id: [place for place, ids in found.items() if row_id in ids] for row_id in charges}


async def read_again(books: Books) -> dict[str, list[str]]:
    """The ledger read from the start, the costs worked out, and where each charge is counted then."""
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.cost_cursor).values(resume_cursor="no longer taken"))
    await books.sync()
    return await places(books)


async def assert_the_books_hold(books: Books) -> None:
    report = await books.reconcile()
    assert report.balanced is True, report
    url = books.store.engine.url.render_as_string(hide_password=False)
    verified = await verify_books(url, books.ledger, books.clock)
    assert (verified.ok, verified.differences) == (True, ())


def answer(books: Books, **asked: Any) -> Coroutine[Any, Any, Any]:
    """``lpb costs settle``, which reads the ledger first."""
    return settle(books.store, books.ledger, books.clock, **(WHO | asked))


# -- a sync, settle_waited and a late id: nothing lost, with the lock or without it -------------------------


@FIRST
async def test_a_sync_from_the_start_and_a_purge_of_usage_lose_nothing(
    books: Books, locked: bool, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider refused the cursor, so the sync reads every row the purge is deleting. Without the lock
    neither waits. A row deleted and not committed is still there to the sync, which skips it as stored, and
    the purge's delete does not wait for a row the sync only read."""
    await books.job("s1")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    books.ledger.charge("x1", None, None, "2", books.clock.now())  # nobody's
    await books.job("s2", state="uncertain")  # kept for good, and so are its charges
    books.ledger.charge("u2", "m", "s2", "4", books.clock.now())
    await books.sync()
    books.days(40)
    assert await books.purge(jobs=30) == (1, 0)  # u1 is a purged job's now
    books.ledger.charge("u3", "m", "s2", "8", books.clock.now())  # and the sync has something new to store
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.cost_cursor).values(resume_cursor="no longer taken"))
    purging, syncing = books.purge(usage=30), books.sync_rows()
    if purge_first:
        hold = Hold(monkeypatch, purged, "usage_deleted", has_rows)
        deleted, _ = await interleave(books, hold, purging, syncing, waits=locked)
    else:
        hold = Hold(monkeypatch, sql, "bump_evidence_on_new_rows", has_rows)
        _, deleted = await interleave(books, hold, syncing, purging, waits=locked)
    assert deleted == (0, 2)
    assert await places(books) == {
        "u1": ["purged total"],
        "x1": ["purged total"],
        "u2": ["job"],
        "u3": ["job"],
    }
    assert await read_again(books) == {  # the same, once the ledger is read again
        "u1": ["purged total"],
        "x1": ["purged total"],
        "u2": ["job"],
        "u3": ["job"],
    }
    await assert_the_books_hold(books)


@FIRST
async def test_a_charge_stored_while_its_job_is_purged_is_a_purged_job_s(
    books: Books, locked: bool, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync stores a late charge of the job and raises the job's evidence version; the purge deletes the
    job. Without the lock the job's row keeps them apart: whichever comes second waits for it."""
    await books.job("s1")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    books.days(40)
    books.ledger.charge("late", "m", "s1", "2", books.clock.now())
    purging, syncing = books.purge(jobs=30), books.sync_rows()
    if purge_first:
        hold = Hold(monkeypatch, purged, "jobs_deleted")
        deleted, _ = await interleave(books, hold, purging, syncing, waits=True)
    else:
        hold = Hold(monkeypatch, sql, "bump_evidence_on_new_rows", has_rows)
        _, deleted = await interleave(books, hold, syncing, purging, waits=True)
    assert deleted == (1, 0)
    assert await places(books) == {"u1": ["purged job"], "late": ["purged job"]}  # as the operations left it
    assert await read_again(books) == {"u1": ["purged job"], "late": ["purged job"]}
    await assert_the_books_hold(books)


@FIRST
async def test_a_payment_that_waits_no_longer_and_the_purge_of_its_job_lose_nothing(
    books: Books, locked: bool, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``settle_waited`` stores that a payment waits no longer; the purge deletes the payment with its job.
    Without the lock the payment's row keeps them apart."""
    await books.job("s1", answered=1, unanswered=1)  # one charge may never come
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    books.days(40)
    purging, deciding = books.purge(jobs=30), books.store.settle_waited(books.clock.now())
    if purge_first:
        hold = Hold(monkeypatch, purged, "jobs_deleted")
        deleted, decided = await interleave(books, hold, purging, deciding, waits=True)
    else:
        hold = Hold(monkeypatch, sql, "settle_waited")
        decided, deleted = await interleave(books, hold, deciding, purging, waits=True)
    assert (deleted, decided) == ((1, 0), 0 if purge_first else 1)
    assert await places(books) == {"u1": ["purged job"]}  # as the operations left it
    assert await read_again(books) == {"u1": ["purged job"]}
    await assert_the_books_hold(books)


@FIRST
async def test_a_charge_read_before_its_id_is_the_job_s_while_a_purge_runs(
    books: Books, locked: bool, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The signer stores its event before it answers, so a charge can be stored seconds before its job has the
    id. The id is written with no books lock, so the lock is not what keeps this charge from the purge. The
    cutoff is: the purge takes no row younger than a day. Only SQLite's one writer makes either wait."""
    books.ledger.charge("x1", None, None, "2", books.clock.now() - timedelta(days=40))
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync_rows()
    purging, paying = books.purge(usage=30), books.job("s1")
    sqlite = books.store.engine.dialect.name == "sqlite"
    if purge_first:
        hold = Hold(monkeypatch, purged, "usage_deleted", has_rows)
        deleted, _ = await interleave(books, hold, purging, paying, waits=sqlite)
    else:
        hold = Hold(monkeypatch, job_writes, "append_sessions")
        _, deleted = await interleave(books, hold, paying, purging, waits=sqlite)
    assert deleted == (0, 1)
    assert await places(books) == {"x1": ["purged total"], "u1": ["job"]}  # as the operations left it
    assert await read_again(books) == {"x1": ["purged total"], "u1": ["job"]}
    await assert_the_books_hold(books)


# -- lpb costs settle: an operator's answer --------------------------------------------------------------


async def an_id_while_a_purge_takes_its_charge(
    books: Books, monkeypatch: pytest.MonkeyPatch, purge_first: bool, *, waits: bool
) -> tuple[Any, Any]:
    """A payment the signer did not name, and its charge, ten days old and nobody's. The operator
    gives the payment that charge's id while the purge of usage older than five days takes the charge. The
    answer looks at the charge (``_check_charge``), then writes the id."""
    job = await unnamed(books)
    books.ledger.charge("u1", "m", "found", "1", books.clock.now() - timedelta(days=10))
    await books.sync()
    purging, answering = books.purge(usage=5), answer(books, job_id=job, payment_session_id="found")
    if purge_first:
        hold = Hold(monkeypatch, purged, "usage_deleted", has_rows)
        return await interleave(books, hold, purging, answering, waits=waits, refused=(InvalidRequest,))
    hold = Hold(monkeypatch, payment_answers, "_check_charge")
    said, deleted = await interleave(books, hold, answering, purging, waits=waits)
    return deleted, said


@FIRST
async def test_an_operator_s_id_and_a_purge_of_its_charge_take_turns_under_the_lock(
    books: Books, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Purged first, the charge is in the purged total, and the id is refused. Answered first, the charge is
    the job's, and the purge leaves it."""
    deleted, said = await an_id_while_a_purge_takes_its_charge(books, monkeypatch, purge_first, waits=True)
    if purge_first:
        assert deleted == (0, 1)
        assert isinstance(said, InvalidRequest) and "counted twice" in str(said)
        assert await places(books) == {"u1": ["purged total"]}  # as the operations left it
        assert await read_again(books) == {"u1": ["purged total"]}
    else:
        assert deleted == (0, 0) and len(said.answers) == 1
        assert await places(books) == {"u1": ["job"]}  # as the operations left it
        assert await read_again(books) == {"u1": ["job"]}
    await assert_the_books_hold(books)


@FIRST
@pytest.mark.usefixtures("without_the_lock")
async def test_without_the_lock_an_operator_s_id_and_a_purge_of_its_charge_count_it_twice(
    books: Books, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PostgreSQL only. Neither waits: the answer only read the charge, and the purge only read the payments.
    Each saw the other's state from before. The purge deletes the charge as nobody's and adds it to the
    purged total; the answer gives the job its id. The books still balance until the ledger is read again.
    Then the charge is cached again, on the job, and in the total too: 2 counted of 1 spent. This is what
    the lock keeps from happening."""
    deleted, said = await an_id_while_a_purge_takes_its_charge(books, monkeypatch, purge_first, waits=False)
    assert deleted == (0, 1) and len(said.answers) == 1
    assert await places(books) == {"u1": ["purged total"]}
    assert await read_again(books) == {"u1": ["job", "purged total"]}
    report = await books.reconcile()
    assert report.purged is not None and report.provider_spent is not None
    one = Decimal(1)
    counted_as = (report.by_class["delivered"].fee_eth, report.purged.fee_eth)
    assert (counted_as, report.provider_spent.amount, report.balanced) == ((one, one), one, False)


@FIRST
async def test_an_operator_s_id_for_a_payment_whose_job_is_being_purged(
    books: Books, locked: bool, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer locks the payment's attempt before it looks (D54), as the purge does before it deletes, so
    the two take turns without the lock too. Answered first, the id goes with the job, and its charge is a
    purged job's. Purged first, the payment is not there any more."""
    job = await unnamed(books)
    books.days(40)
    books.ledger.charge("u1", "m", "found", "1", books.clock.now())
    await books.sync()
    purging, answering = books.purge(jobs=30), answer(books, job_id=job, payment_session_id="found")
    if purge_first:
        hold = Hold(monkeypatch, purged, "jobs_deleted")
        deleted, said = await interleave(books, hold, purging, answering, waits=True, refused=(NotFound,))
    else:
        hold = Hold(monkeypatch, payment_answers, "_check_charge")
        said, deleted = await interleave(books, hold, answering, purging, waits=True)
    assert deleted == (1, 0)
    if purge_first:
        assert isinstance(said, NotFound)
        assert await places(books) == {"u1": ["nobody"]}  # as the operations left it
        assert await read_again(books) == {"u1": ["nobody"]}
    else:
        assert len(said.answers) == 1
        assert await places(books) == {"u1": ["purged job"]}  # as the operations left it
        assert await read_again(books) == {"u1": ["purged job"]}
    await assert_the_books_hold(books)


@FIRST
async def test_a_write_off_over_an_allocation_while_a_purge_takes_its_jobs(
    books: Books, locked: bool, purge_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write-off lists the allocation's open payments (``open_on``), then locks and writes off each. With
    the lock it lists them before the purge or after it. Without it, it lists a payment the purge then takes,
    and fails with ``NotFound`` on it: nothing is written, and the books lose nothing."""
    began = books.clock.now()
    await books.job("waits-1")
    await books.job("waits-2")
    books.days(40)
    purging = books.purge(jobs=30)
    writing_off = answer(
        books, job_id=None, allocation_id=ALLOCATION, ended_from=began, ended_before=books.clock.now()
    )
    if purge_first:
        hold = Hold(monkeypatch, purged, "jobs_deleted")
        deleted, said = await interleave(books, hold, purging, writing_off, waits=True, refused=(NotFound,))
    else:
        hold = Hold(monkeypatch, payment_answers, "open_on")
        said, deleted = await interleave(books, hold, writing_off, purging, waits=locked, refused=(NotFound,))
    assert deleted == (2, 0)
    if locked:
        assert len(said.answers) == (0 if purge_first else 2)
    else:
        assert isinstance(said, NotFound)
    async with books.store.engine.connect() as conn:
        kept = (await conn.execute(select(t.payment_answers))).all()
    assert len(kept) == (2 if locked and not purge_first else 0)
    await assert_the_books_hold(books)
