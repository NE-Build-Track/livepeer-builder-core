"""ISS-35, D79 points 3 and 4: what a retention purge may not do to the costs. SQLite and PostgreSQL.

Four effects were found by test on 13 November 2026, all with retention on (the default keeps everything):

- **R1.** A purge that left one cached ledger session and one log entry for a manifest made the next sync
  call them a match, whoever the two were: a fee was credited to the wrong job. Charges are found by their
  payment session now (D88), which leaves nothing to match.
- **R2.** A purged job's fees read ``unattributed``.
- **R3.** Once the job and later its usage rows were purged, its fees were counted nowhere, and
  reconciliation never balanced again.
- **R4.** With a kept job's usage rows purged, its next charge had its cost computed again from the rows that
  were left, and stored lower.

The provider's ``spent`` is the sum of its ledger (``books.Ledger``), so ``balanced`` says whether the engine
still accounts for every charge.
"""

import asyncio
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update

from livepeer_builder.contracts import Fees, JobCost
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade, upgrade
from livepeer_builder.testing import FixedClock
from tests.store.books import Books, open_books


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    async with open_books(database_url, clock) as opened:
        yield opened


# -- R1: a purge never moves a fee from one job to another --------------------------------------------------


async def test_r1_two_jobs_under_one_manifest_keep_their_own_fees_whatever_is_purged(books: Books) -> None:
    """A manifest can come again (``books.job`` signs every session under the same one). A charge names its
    payment session, so nothing that is deleted makes it another job's."""
    await books.job("s1")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    books.days(29.5)
    newer = await books.job("s2")
    await books.sync()
    assert (await books.store.get_projection(newer)).status == "pending"  # type: ignore[union-attr]
    books.days(0.75)  # the older is past 30 days
    assert await books.purge(jobs=30, usage=30) == (1, 1)
    await books.sync()  # reads the last page again, and the purged row on it
    assert await books.fee(newer) == 0
    assert (await books.reconcile()).balanced is True
    books.ledger.charge("u2", "m", "s2", "2", books.clock.now())
    await books.sync()
    assert await books.fee(newer) == 2
    assert (await books.reconcile()).balanced is True


async def test_r1_a_charge_stored_before_its_id_is_the_job_s_though_a_purge_runs_between(
    books: Books,
) -> None:
    """The signer stores its event before it answers, and another job's sync can read the charge first. It is
    seconds old then, and a purge takes nothing younger than a day."""
    books.ledger.charge("u1", "m", "s1", "3", books.clock.now())
    await books.sync()
    assert (await books.reconcile()).unattributed.fee_eth == 3
    assert await books.purge(jobs=1, usage=1) == (0, 0)
    job = await books.job("s1")
    await books.sync()
    assert await books.fee(job) == 3
    report = await books.reconcile()
    assert (report.unattributed.fee_eth, report.balanced) == (0, True)


# -- R2 and R3: the running total of what retention removed -------------------------------------------------


async def test_r2_a_purged_job_s_fees_are_reported_as_such_and_not_as_unattributed(books: Books) -> None:
    await books.job("s1")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    books.ledger.charge("u2", "m1", "s1", "0.5", books.clock.now())
    books.ledger.charge("forged", "x", "s-x", "0.25", books.clock.now())
    await books.sync()
    books.days(40)
    kept = await books.job("s2")
    books.ledger.charge("u3", "m2", "s2", "2", books.clock.now())
    await books.sync()
    assert await books.purge(jobs=30) == (1, 0)
    report = await books.reconcile()
    assert report.purged is not None
    assert (report.purged.fee_eth, report.purged.row_count) == (Decimal("1.5"), 2)
    assert report.unattributed.fee_eth == Decimal("0.25")
    assert report.by_class["delivered"].fee_eth == Decimal("2") == await books.fee(kept)
    assert report.balanced is True


async def test_r3_the_books_balance_after_the_job_and_then_its_rows_are_purged(books: Books) -> None:
    """In either order, over several purges, with the ledger read again after each: the last page always
    is, and its rows are cached again."""
    for number in range(3):
        await books.job(f"s{number}")
        books.ledger.charge(f"u{number}", f"m{number}", f"s{number}", "1", books.clock.now())
        books.ledger.charge(f"forged{number}", "x", "s-x", "0.1", books.clock.now())
        await books.sync()
        books.days(20)
    total = Decimal("3.3")
    for _ in range(4):
        await books.purge(jobs=30)
        assert (await books.reconcile()).balanced is True
        await books.purge(jobs=30, usage=30)
        assert (await books.reconcile()).balanced is True
        await books.sync()  # reads the last page again, and every purged row on it
        report = await books.reconcile()
        assert report.balanced is True
        assert report.provider_spent is not None and report.provider_spent.amount == total
        books.days(20)
    assert report.purged is not None
    assert report.purged.fee_eth == total and report.by_class["delivered"].fee_eth == 0
    assert report.purged.fee_usd == 6


async def test_r3_a_ledger_read_again_from_the_start_counts_nothing_twice(books: Books) -> None:
    """A cursor the provider no longer takes starts the sync over: every purged row is cached again."""
    books.ledger.page_size = 1
    for number in range(3):
        await books.job(f"s{number}")
        books.ledger.charge(f"u{number}", f"m{number}", f"s{number}", "1", books.clock.now())
    await books.sync()
    books.days(40)
    assert await books.purge(jobs=30, usage=30) == (3, 3)
    assert await books.cached() == []
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.cost_cursor).values(resume_cursor="no longer taken"))
    await books.sync()
    assert await books.cached() == ["u0", "u1", "u2"]
    report = await books.reconcile()
    assert report.purged is not None and report.purged.fee_eth == 3
    assert report.unattributed.fee_eth == 0 and report.balanced is True
    assert await books.purge(usage=30) == (0, 3)  # and again: they are counted already
    assert (await books.reconcile()).balanced is True


async def test_r3_a_missing_usd_price_stays_missing_in_the_total(books: Books) -> None:
    await books.job("s1")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now(), usd=None)
    books.ledger.charge("u2", "m1", "s1", "1", books.clock.now())
    books.ledger.charge("q", "m1", "s1", "9", books.clock.now(), status="quarantined")
    await books.sync()
    books.days(40)
    await books.purge(jobs=30, usage=30)
    report = await books.reconcile()
    assert report.purged is not None
    assert (report.purged.fee_eth, report.purged.fee_usd, report.purged.row_count) == (2, None, 2)


async def test_r3_each_allocation_has_its_own_total(books: Books) -> None:
    for allocation, fee in (("alloc", "1"), ("second", "5")):
        await books.job(f"s-{allocation}", allocation=allocation)
        books.ledger.charge(f"u-{allocation}", "m", f"s-{allocation}", fee, books.clock.now(),
                            allocation=allocation)  # fmt: skip
    await books.sync()
    books.days(29)
    await books.job("s2", allocation="second")  # so that the actor's allocations are still known
    books.days(2)
    await books.purge(jobs=30, usage=30)
    reports = [await books.reconcile(allocation) for allocation in ("alloc", "second")]
    assert [r.purged.fee_eth for r in reports if r.purged] == [1, 5]
    assert [r.balanced for r in reports] == [True, True]


@pytest.mark.parametrize("purged_first", [False, True], ids=["sync, then purge", "purge, then sync"])
async def test_r3_the_upgrade_brings_back_what_an_earlier_release_purged(
    books: Books, purged_first: bool
) -> None:
    """That release deleted a kept job's row, and a whole job with its rows, and kept no record of either. The
    upgrade has the ledger read again once, so nothing is missing and nothing is counted twice, also when the
    provider refuses the cursor later (#298 review)."""
    books.ledger.page_size = 2
    kept = await books.job("s1")
    gone = await books.job("s2")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    books.ledger.charge("u2", "m1", "s1", "2", books.clock.now())
    books.ledger.charge("u3", "m2", "s2", "4", books.clock.now())
    for number in range(3):  # so that the cursor is past all of them
        books.ledger.charge(f"other{number}", "x", "s-x", "0", books.clock.now())
    await books.sync()
    cost = await books.store.get_projection(kept)
    await downgrade(books.store.engine, "0024")
    async with books.store.engine.begin() as conn:  # the earlier release's purge
        await conn.execute(delete(t.usage_rows).where(t.usage_rows.c.id.in_(("u1", "u3"))))
        for table in (t.payment_sessions, t.cost_projections, t.attempts):
            await conn.execute(delete(table).where(table.c.job_id == str(gone)))
        await conn.execute(delete(t.jobs).where(t.jobs.c.id == str(gone)))
    await upgrade(books.store.engine)
    assert (await books.reconcile()).balanced is False
    books.days(40)
    if purged_first:
        await books.purge(jobs=30)
        await books.sync()
    else:
        await books.sync()
        again = await books.store.get_projection(kept)
        assert cost is not None and again is not None  # the same cost from all of its rows, and no correction
        assert again.model_copy(update={"updated_at": cost.updated_at}) == cost
        await books.purge(jobs=30)
    for _ in range(2):
        report = await books.reconcile()
        assert report.purged is not None
        assert (report.purged.fee_eth, report.unattributed.fee_eth, report.balanced) == (3, 4, True)
        async with books.store.engine.begin() as conn:
            await conn.execute(update(t.cost_cursor).values(resume_cursor="no longer taken"))
        await books.sync()
    await books.purge(usage=30)
    report = await books.reconcile()
    assert report.purged is not None and (report.purged.fee_eth, report.balanced) == (7, True)


async def test_r3_a_charge_that_arrives_after_its_job_was_purged_is_that_job_s_too(books: Books) -> None:
    """The session is remembered as a purged job's, so its late rows are too, cached and then deleted."""
    await books.job("s1")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    await books.sync()
    books.days(40)
    await books.purge(jobs=30, usage=30)
    books.ledger.charge("late", "m1", "s1", "4", books.clock.now())
    await books.sync()
    report = await books.reconcile()
    assert report.purged is not None
    assert (report.purged.fee_eth, report.unattributed.fee_eth, report.balanced) == (5, 0, True)
    books.days(40)
    await books.purge(usage=30)
    assert await books.reconcile() == report


async def test_r3_two_purges_at_once_count_each_row_once(books: Books) -> None:
    """Every engine that runs jobs purges on its own clock, so two can be at it together, and a sync between two
    rounds caches every purged row again: the whole ledger is its last page. Whichever purge deletes such a
    row the second time, none adds it to the total again."""
    for number in range(20):
        await books.job(f"s{number}")
        books.ledger.charge(f"u{number}", f"m{number}", f"s{number}", "1", books.clock.now())
        books.ledger.charge(f"x{number}", "x", None, "1", books.clock.now())
    await books.sync()
    books.days(40)
    for jobs in (20, 0):
        counts = await asyncio.gather(*(books.purge(jobs=30, usage=30) for _ in range(3)))
        assert tuple(map(sum, zip(*counts, strict=True))) == (jobs, 40)
        report = await books.reconcile()
        assert report.purged is not None and report.purged.fee_eth == 40
        assert report.balanced is True
        await books.sync()
        assert len(await books.cached()) == 40


# -- R4: a kept job's rows stay ---------------------------------------------------------------------------


async def test_r4_a_kept_job_s_rows_outlive_the_cutoff_and_a_later_charge_adds_to_them(books: Books) -> None:
    """``uncertain`` jobs are never purged, so their rows never are either."""
    job = await books.job("s1", state="uncertain")
    books.ledger.charge("u1", "m1", "s1", "5", books.clock.now())
    books.ledger.charge("forged", "x", "s-x", "1", books.clock.now())
    await books.sync()
    books.days(40)
    assert await books.purge(jobs=30, usage=30) == (0, 1)  # the row that matches no job
    assert await books.cached() == ["u1"]
    books.ledger.charge("u2", "m1", "s1", "1", books.clock.now())
    await books.sync()
    assert await books.fee(job) == 6
    assert (await books.reconcile()).balanced is True


async def test_r4_the_purge_passes_over_kept_rows_to_the_ones_behind_them(books: Books) -> None:
    """The kept rows come first by id, more than one chunk of them."""
    await books.job("s1", state="uncertain")
    at = books.clock.now()
    books.ledger.page_size = 1000
    for number in range(600):
        books.ledger.charge(f"a{number:04}", "m1", "s1", "1", at)
    for number in range(1100):
        books.ledger.charge(f"b{number:04}", None, None, "1", at)
    await books.sync()
    books.days(40)
    assert await books.purge(usage=30) == (0, 1100)
    assert len(await books.cached()) == 600
    assert (await books.reconcile()).balanced is True
    async with books.store.engine.connect() as conn:
        assert (await conn.execute(select(t.purged_fees.c.row_count))).scalar_one() == 1100


# -- a purge while a sync saves a cost (#303) -------------------------------------------------------------


async def test_a_job_purged_before_its_cost_is_saved_does_not_end_the_sync(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cost sync has read a job, and retention purges it before its first cost is stored. The save answers
    with the cost it was given and stores nothing, and the sync goes on to the next job."""
    old = await books.job("s1")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    books.days(31)
    kept = await books.job("s2")
    books.ledger.charge("u2", "m2", "s2", "2", books.clock.now())
    save = books.store.save_projection
    saved: list[tuple[JobCost, JobCost]] = []

    async def after_a_purge(cost: JobCost, *, evidence_version: int) -> JobCost:
        if cost.job_id == old:
            assert await books.purge(jobs=30) == (1, 0)
        saved.append((cost, await save(cost, evidence_version=evidence_version)))
        return saved[-1][1]

    monkeypatch.setattr(books.store, "save_projection", after_a_purge)
    await books.sync()
    assert [given.job_id for given, _ in saved] == [old, kept]  # the purged job first: the sync went on
    given, answered = saved[0]
    assert answered == given and given.fees.fee_eth == 1
    assert await books.store.get_projection(old) is None
    assert await books.fee(kept) == 2
    assert (await books.reconcile()).balanced is True


async def test_a_cost_saved_while_a_purge_deletes_its_job_waits_and_stores_nothing(books: Books) -> None:
    """The purge has deleted the job and not committed yet, so the save can still see it."""
    job_id = await books.job("s1")
    found = await books.store.job_for_projection(job_id)
    assert found is not None
    cost = JobCost(
        job_id=job_id,
        status="pending",
        fees=Fees(),
        attempts=(),
        first_observed_at=None,
        updated_at=books.clock.now(),
    )
    async with books.store.engine.begin() as purging:
        for table in (t.payment_sessions, t.attempts, t.jobs):
            await purging.execute(
                delete(table).where((table.c.id if table is t.jobs else table.c.job_id) == str(job_id))
            )
        saving = asyncio.create_task(books.store.save_projection(cost, evidence_version=found[1]))
        await asyncio.sleep(0.2)
        assert not saving.done()
    assert await saving == cost
    assert await books.store.get_projection(job_id) is None
