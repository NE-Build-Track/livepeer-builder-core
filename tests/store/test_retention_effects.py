"""ISS-35, D79 points 3 and 4: what a retention purge may not do to the costs. SQLite and PostgreSQL.

Four effects were found by test on 13 November 2026, all with retention on (the default keeps everything):

- **R1.** A purge that left one cached ledger session and one log entry for an ambiguous key made the next
  sync call them a match, whoever the two were: a fee was credited to the wrong job.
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
from sqlalchemy import delete, insert, select, update

from livepeer_builder.contracts import Fees, JobCost, SignedSession, SyncCheckpoint
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade, upgrade
from livepeer_builder.testing import FixedClock
from tests.store.books import ALLOCATION, Books, open_books
from tests.store.conftest import make_attempt


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    async with open_books(database_url, clock) as opened:
        yield opened


# -- R1: a purge never turns an ambiguous key into a match ------------------------------------------------


async def test_r1_purging_the_older_job_and_session_leaves_the_newer_job_ambiguous(books: Books) -> None:
    """Two jobs on one key, and only the older one's charge arrived. Both retentions take the older half: its
    job inside the newer's day, and its row once that day is over. One entry and one session are left, and
    they are no match by that. Inside the day, only the record of the purge says so."""
    await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    books.days(29.5)
    newer = await books.job("m")
    await books.sync()
    assert await books.match(newer) == [("ambiguous", None)]
    books.days(0.75)  # the older is past 30 days, and the newer inside its day
    assert await books.purge(jobs=30, usage=30) == (1, 0)  # the row stays while the newer may still match
    await books.sync()
    assert await books.match(newer) == [("ambiguous", None)]
    books.days(1)
    assert await books.purge(jobs=30, usage=30) == (0, 1)
    await books.sync()
    assert await books.match(newer) == [("ambiguous", None)]
    assert await books.fee(newer) == 0
    assert (await books.reconcile()).balanced is True


async def test_r1_the_usage_purge_alone_never_credits_another_session_s_fee(books: Books) -> None:
    """The rows of a session no kept job has (another engine's, or forged) are purged, and a later job signs
    the same key: a manifest is 32 bits. The purged row comes back with the ledger's last page. The job is
    inside its day, so only the record of the purge stops it being billed a fee ``purged`` already counts."""
    books.ledger.charge("u1", "m", "s1", "7", books.clock.now())
    await books.sync()
    books.days(40)
    assert await books.purge(usage=30) == (0, 1)
    later = await books.job("m")
    await books.sync()
    assert await books.cached() == ["u1"]
    assert await books.match(later) == [("ambiguous", None)]
    assert await books.fee(later) == 0
    assert (await books.reconcile()).balanced is True


async def test_r1_the_job_purge_alone_never_credits_the_purged_job_s_fee(books: Books) -> None:
    """Two jobs on one key, and only the older one's charge arrived. Purging the older job leaves one entry
    and one session: the older job's fee would be billed to the newer, which is inside its day."""
    await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    books.days(29.5)
    newer = await books.job("m")
    await books.sync()
    assert await books.match(newer) == [("ambiguous", None)]
    books.days(0.75)  # the older is past 30 days, and the newer inside its day
    assert await books.purge(jobs=30) == (1, 0)
    await books.sync()
    assert await books.match(newer) == [("ambiguous", None)]
    assert await books.fee(newer) == 0


async def test_r1_a_later_job_with_a_purged_job_s_key_is_not_credited_its_fee(books: Books) -> None:
    """A manifest is 32 bits, so a key can come again. The purged job's rows are still cached."""
    await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    books.days(40)
    assert await books.purge(jobs=30) == (1, 0)
    later = await books.job("m")
    await books.sync()
    assert await books.match(later) == [("ambiguous", None)]
    assert await books.fee(later) == 0
    assert (await books.reconcile()).balanced is True


async def test_r1_an_ambiguous_key_is_looked_at_again_only_soon_after_its_attempt(books: Books) -> None:
    """What an earlier release purged left no trace, so age alone has to settle it: a day after the attempt
    an ambiguous key stays so, whatever the cache holds by then."""
    job = await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    books.ledger.charge("u2", "m", "s2", "2", books.clock.now())
    await books.sync()
    books.days(2)
    async with books.store.engine.begin() as conn:  # the purge of an earlier release: no record of it
        await conn.execute(delete(t.usage_rows).where(t.usage_rows.c.id == "u1"))
    books.ledger.rows.pop(0)  # nor is it on the page read again
    await books.sync()
    assert await books.match(job) == [("ambiguous", None)]
    books.ledger.charge("u3", "m", "s2", "3", books.clock.now())  # a new row asks about the key too
    await books.sync()
    assert await books.match(job) == [("ambiguous", None)]


async def test_r1_an_attempt_a_crash_left_open_ended_with_its_job(books: Books) -> None:
    """Its ``ended_at`` is never written, and the key must not stay open for a match because of that."""
    job = await books.job("m", state="uncertain")
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.attempts).values(ended_at=None, outcome="in_flight"))
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    books.ledger.charge("u2", "m", "s2", "2", books.clock.now())
    await books.sync()
    books.days(2)
    async with books.store.engine.begin() as conn:
        await conn.execute(delete(t.usage_rows).where(t.usage_rows.c.id == "u1"))
    books.ledger.rows.pop(0)
    await books.sync()
    assert await books.match(job) == [("ambiguous", None)]


async def test_r1_a_refusal_within_the_window_still_leaves_the_other_entry_matched(books: Books) -> None:
    """What the second look is for (D54): the signer refuses one of two entries, and the other matches."""
    job = await books.job("m", payment="unknown")
    other = await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    assert await books.match(other) == [("ambiguous", None)]
    books.days(0.5)
    refused = make_attempt(job, books.clock, allocation_id=ALLOCATION).model_copy(
        update={
            "payment_sent": False,
            "sessions": (SignedSession(manifest_id="m", payment_state="unpaid"),),
        }
    )
    await books.store.record_payment_evidence(refused)
    await books.sync()
    assert await books.match(other) == [("matched", "s1")]


async def test_r1_a_refused_entry_that_is_purged_says_nothing_of_its_key(books: Books) -> None:
    """An ``unpaid`` entry never took part, so its job's purge does not stop a later job's match."""
    await books.job("m", payment="unpaid", state="failed")
    books.days(40)
    assert await books.purge(jobs=30) == (1, 0)
    later = await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    assert await books.match(later) == [("matched", "s1")]


async def test_r1_an_entry_matched_before_its_key_was_purged_is_ambiguous_too(books: Books) -> None:
    """Found by ``test_replay_properties.py``. A second job signs for a key that is matched already, and no
    sync gets to look before retention takes that job. A sync would have called both ambiguous, and a
    rebuild still does, so the purge leaves the first one so."""
    first = await books.job("m", state="uncertain")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    assert await books.match(first) == [("matched", "s1")]
    await books.job("m")
    books.days(40)
    assert await books.purge(jobs=30) == (1, 0)
    await books.sync()
    assert await books.match(first) == [("ambiguous", None)]
    assert await books.fee(first) == 0
    assert (await books.reconcile()).balanced is True


async def test_r1_a_ledger_row_no_sync_has_matched_yet_is_not_purged(books: Books) -> None:
    """A second session's row on a matched key was stored and the sync died. The key waits to be matched
    again, so the purge leaves the row, and the next sync finds both."""
    first = await books.job("m", state="uncertain")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    second = books.ledger.charge("u2", "m", "s2", "2", books.clock.now())
    await books.store.apply_usage([second], SyncCheckpoint(resume_cursor="c2"))
    books.days(40)
    assert await books.purge(usage=30) == (0, 0)
    await books.sync()
    assert await books.match(first) == [("ambiguous", None)]
    assert (await books.reconcile()).balanced is True


# -- R2 and R3: the running total of what retention removed -------------------------------------------------


async def test_r2_a_purged_job_s_fees_are_reported_as_such_and_not_as_unattributed(books: Books) -> None:
    await books.job("m1")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    books.ledger.charge("u2", "m1", "s1", "0.5", books.clock.now())
    books.ledger.charge("forged", "x", "s-x", "0.25", books.clock.now())
    await books.sync()
    books.days(40)
    kept = await books.job("m2")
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
        await books.job(f"m{number}")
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
        await books.job(f"m{number}")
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
    await books.job("m1")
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
        await books.job("m", allocation=allocation)
        books.ledger.charge(f"u-{allocation}", "m", f"s-{allocation}", fee, books.clock.now(),
                            allocation=allocation)  # fmt: skip
    await books.sync()
    books.days(29)
    await books.job("m2", allocation="second")  # so that the actor's allocations are still known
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
    kept = await books.job("m1")
    gone = await books.job("m2")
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
    await books.job("m1")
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
        await books.job(f"m{number}")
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
    job = await books.job("m1", state="uncertain")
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


async def test_r4_a_row_its_job_still_waits_to_be_matched_with_is_kept(books: Books) -> None:
    """An engine that was down longer than the retention reads old rows, and its purge can run between the
    page's write and the match."""
    job = await books.job("m1")
    charged = books.ledger.charge("u1", "m1", "s1", "5", books.clock.now())
    books.days(40)
    async with books.store.engine.begin() as conn:
        values = charged.model_dump() | {
            "computed_fee_eth": "5", "computed_fee_usd": "1", "synced_at": books.clock.now(),
        }  # fmt: skip
        await conn.execute(insert(t.usage_rows).values(values))
    assert await books.purge(usage=30) == (0, 0)
    await books.sync()
    assert await books.match(job) == [("matched", "s1")] and await books.fee(job) == 5


async def test_r4_the_purge_passes_over_kept_rows_to_the_ones_behind_them(books: Books) -> None:
    """The kept rows come first by id, more than one chunk of them."""
    await books.job("m1", state="uncertain")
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
    old = await books.job("m1")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    books.days(31)
    kept = await books.job("m2")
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
    job_id = await books.job("m")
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
