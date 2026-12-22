"""``lpb costs open`` and ``lpb costs settle`` (ISS-49, D88; ``runtime/cost_settlement.py``). SQLite and
PostgreSQL."""

from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select, update

from livepeer_builder.contracts import OpenPayments
from livepeer_builder.errors import InvalidRequest, NotFound
from livepeer_builder.runtime.cost_settlement import open_costs, settle
from livepeer_builder.runtime.cost_verification import verify_books
from livepeer_builder.store import create_engine, head_revision, payment_answers
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import upgrade
from livepeer_builder.testing import FixedClock
from tests.store.books import ALLOCATION, Books, open_books
from tests.store.conftest import make_attempt, make_job

WHO = {"by": "mike", "reason": "found in the provider's usage"}


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    async with open_books(database_url, clock) as opened:
        yield opened


def url(books: Books) -> str:
    return books.store.engine.url.render_as_string(hide_password=False)


async def listed(books: Books) -> OpenPayments:
    return await open_costs(url(books))


async def status(books: Books, job: UUID) -> tuple[str, Any, str]:
    cost = await books.store.get_projection(job)
    assert cost is not None
    return cost.status, cost.fees.fee_eth, ",".join(attempt.cost_class for attempt in cost.attempts)


async def unnamed(books: Books, name: str = "unnamed") -> UUID:
    """A payment the signer confirmed without naming its payment session: no charge can be told to be its."""
    return await books.job(name, named=None, match="unmatched")


async def settled(books: Books, **asked: Any) -> Any:
    return await settle(books.store, books.ledger, books.clock, **(WHO | asked))


# -- what is open --------------------------------------------------------------------------------------


async def test_the_report_names_each_open_payment_and_who_can_close_it(books: Books) -> None:
    first = await books.job("first")
    books.clock.advance(1)
    missing = await books.job("missing", answered=2)
    books.ledger.charge("u1", "m", "missing", "1", books.clock.now())
    books.clock.advance(1)
    waits = await books.job("waits", answered=1, unanswered=1)
    books.ledger.charge("u2", "m", "waits", "1", books.clock.now())
    await books.job("done")
    books.ledger.charge("u3", "m", "done", "1", books.clock.now())
    await books.job("lost", payment="unknown", state="uncertain")
    await unnamed(books)  # neither waits for anything: their costs are uncertain, and final
    await books.sync()
    report = await listed(books)
    assert report.revision == head_revision()
    assert [(p.job_id, p.open_for, p.charges, p.payment_session_id) for p in report.payments] == [
        (first, "charge", 0, "first"),
        (missing, "charge", 1, "missing"),
        (waits, "wait", 1, "waits"),
    ]
    oldest = report.payments[0]
    assert (oldest.allocation_id, oldest.manifest_id, oldest.tenant_id, oldest.actor_id) == (
        ALLOCATION, "m", "default", "alice",
    )  # fmt: skip
    assert (oldest.attempt_number, oldest.seq) == (1, 0)
    assert oldest.ended_at == books.clock.now() - timedelta(seconds=2)


async def test_the_report_writes_nothing(books: Books) -> None:
    await books.job("waits")

    async def everything() -> list[Any]:
        async with books.store.engine.connect() as conn:
            return [(await conn.execute(select(each))).all() for each in t.metadata.sorted_tables]

    held = await everything()
    await listed(books)
    assert await everything() == held


# -- an id ---------------------------------------------------------------------------------------------


async def test_an_id_settles_a_payment_from_its_charge_also_one_stored_already(books: Books) -> None:
    job = await unnamed(books)
    books.ledger.charge("u1", "m", "found", "0.4", books.clock.now())
    await books.sync()  # the charge is stored, and nobody's
    assert await status(books, job) == ("observed", 0, "uncertain")
    assert (await books.reconcile()).unattributed.fee_eth == Decimal("0.4")
    done = await settled(books, job_id=job, payment_session_id="found")
    [answer] = done.answers
    assert (answer.answer, answer.payment_session_id, answer.answered_by, answer.reason) == (
        "payment_session", "found", "mike", "found in the provider's usage",
    )  # fmt: skip
    assert answer.answered_at == books.clock.now()
    await books.sync()
    assert await status(books, job) == ("corrected", Decimal("0.4"), "delivered")
    report = await books.reconcile()
    assert (report.unattributed.fee_eth, report.balanced) == (0, True)
    assert (await listed(books)).payments == ()


async def test_the_command_reads_usage_first_so_a_charge_it_has_not_seen_counts(books: Books) -> None:
    job = await unnamed(books)
    books.ledger.charge("u1", "m", "found", "0.4", books.clock.now())
    done = await settled(books, job_id=job, payment_session_id="found")
    assert done.usage_rows_read == 1 and len(done.answers) == 1


@pytest.mark.parametrize(
    ("session", "says"),
    [
        ("no-such", "holds no charge"),  # a typing error, or a charge that retention deleted
        ("taken", "is the payment of job"),
        ("elsewhere", "was charged to allocation other"),
        ("of-a-purged-job", "retention has deleted"),
        ("counted", "counted twice"),
    ],
)
async def test_an_id_is_refused_when_its_charge_is_not_this_payment_s_to_take(
    books: Books, session: str, says: str
) -> None:
    await books.job("of-a-purged-job")
    books.ledger.charge("gone", "m", "of-a-purged-job", "1", books.clock.now())
    books.ledger.charge("old", "m", "counted", "1", books.clock.now())
    await books.sync()
    books.days(40)
    assert await books.purge(jobs=30, usage=30) == (1, 2)  # both are in the purged total now
    await books.job("taken")
    books.ledger.charge("u1", "m", "taken", "1", books.clock.now())
    books.ledger.charge("u2", "m", "elsewhere", "1", books.clock.now(), allocation="other")
    job = await unnamed(books)
    await books.sync()  # reads the last page again: the two purged rows are cached once more
    before = await books.reconcile()
    with pytest.raises(InvalidRequest, match=says):
        await settled(books, job_id=job, payment_session_id=session)
    assert await status(books, job) == ("observed", 0, "uncertain")
    assert await books.reconcile() == before and before.balanced is True
    async with books.store.engine.connect() as conn:
        assert (await conn.execute(select(t.payment_answers))).all() == []


async def test_a_payment_that_cannot_be_settled_is_refused(books: Books) -> None:
    refused = await books.job("no", payment="unpaid", state="failed")
    has_one = await books.job("s1")
    running = make_job(books.clock, state="running")
    await books.store.create_job(running, None)
    await books.store.start_attempt(make_attempt(running.id, books.clock, 1, ("m",), ALLOCATION))
    await books.store.record_payment_evidence(make_attempt(running.id, books.clock, 1, ("m",), ALLOCATION))
    with pytest.raises(InvalidRequest, match="refused this payment"):
        await settled(books, job_id=refused)
    with pytest.raises(InvalidRequest, match="has its payment session already"):
        await settled(books, job_id=has_one, payment_session_id="other")
    with pytest.raises(InvalidRequest, match="has not ended"):
        await settled(books, job_id=running.id)
    for missing in ({"job_id": has_one, "attempt_number": 2}, {"job_id": has_one, "seq": 1}):
        with pytest.raises(NotFound):
            await settled(books, **missing)


async def test_a_lost_first_answer_can_be_given_its_id_and_is_still_not_billed(books: Books) -> None:
    """The operator gets the link back that the engine never had. The job stays uncertain."""
    job = await books.job("lost", payment="unknown", state="uncertain")
    books.ledger.charge("u1", "m", "found", "0.4", books.clock.now())
    await books.sync()
    assert await status(books, job) == ("observed", 0, "uncertain")
    await settled(books, job_id=job, payment_session_id="found")
    await books.sync()
    assert await status(books, job) == ("corrected", Decimal("0.4"), "uncertain")
    cost = await books.store.get_projection(job)
    assert cost is not None and cost.billable.fee_eth == 0
    assert (await books.reconcile()).balanced is True


# -- a write-off ---------------------------------------------------------------------------------------


async def test_a_write_off_makes_the_cost_final_with_the_charges_that_are_there(books: Books) -> None:
    """A charge the provider set aside is never applied, and names no payment session."""
    job = await books.job("s1", answered=2)
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    books.ledger.charge("aside", "m", None, "1", books.clock.now(), status="quarantined")
    await books.sync()
    books.clock.advance(7200)
    await books.sync()
    assert await status(books, job) == ("pending", 1, "pending")  # no time makes it final
    done = await settled(books, job_id=job)
    assert [(a.answer, a.payment_session_id) for a in done.answers] == [("written_off", "s1")]
    await books.sync()
    assert await status(books, job) == ("observed", 1, "delivered")
    assert (await settled(books, job_id=job)).answers == ()  # it waits for nothing: no second answer
    assert (await books.reconcile()).balanced is True


async def test_a_write_off_of_a_payment_that_waits_for_nothing_is_no_answer(books: Books) -> None:
    """A payment with no payment session is final as it is: there is nothing to give up waiting for."""
    job = await unnamed(books)
    assert (await settled(books, job_id=job)).answers == ()
    await books.sync()
    assert await status(books, job) == ("observed", 0, "uncertain")
    async with books.store.engine.connect() as conn:
        assert (await conn.execute(select(t.payment_answers))).all() == []


async def test_every_open_payment_of_an_allocation_in_a_time_range_is_written_off_at_once(
    books: Books,
) -> None:
    """One price failure at the provider sets aside each charge of a USD allocation: there can be thousands."""
    early = await books.job("early", answered=2)
    books.clock.advance(60)
    start = books.clock.now()
    inside = [await books.job(f"s{number}", answered=2) for number in range(3)]
    fine = await books.job("fine")
    books.ledger.charge("u", "m", "fine", "1", books.clock.now())
    other = await books.job("other", answered=2, allocation="second")
    books.clock.advance(60)
    end = books.clock.now()
    late = await books.job("late", answered=2)
    await books.sync()
    done = await settled(books, job_id=None, allocation_id=ALLOCATION, ended_from=start, ended_before=end)
    assert sorted(answer.job_id for answer in done.answers) == sorted(inside)
    await books.sync()
    assert {(await status(books, job))[0] for job in (*inside, fine)} == {"observed"}
    assert {(await status(books, job))[0] for job in (early, other, late)} == {"pending"}


@pytest.mark.parametrize(
    "asked",
    [
        {"job_id": None},
        {"job_id": None, "allocation_id": ALLOCATION},
        {"by": " "},
        {"reason": ""},
    ],
)
async def test_an_answer_that_does_not_say_what_or_who_is_refused(
    books: Books, asked: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from livepeer_builder.config import EngineSettings
    from livepeer_builder.runtime import settle_costs

    job = await unnamed(books)
    settings = EngineSettings(database_url=url(books), log_json=False)
    with pytest.raises(InvalidRequest):
        await settle_costs(settings, **(WHO | {"job_id": job} | asked))


# -- the answers are records ---------------------------------------------------------------------------


async def test_the_books_verify_after_an_answer_and_after_a_late_charge(books: Books, tmp_path: Any) -> None:
    given, aside = await unnamed(books), await books.job("s1", answered=2)
    books.ledger.charge("u1", "m", "found", "0.4", books.clock.now())
    books.ledger.charge("u2", "m", "s1", "1", books.clock.now())
    await books.sync()
    await settled(books, job_id=given, payment_session_id="found")
    await settled(books, job_id=aside)
    for _ in range(2):
        await books.sync()
        report = await verify_books(url(books), books.ledger, books.clock)
        assert (report.ok, report.differences) == (True, ())
        books.ledger.charge("late", "m", "found", "0.1", books.clock.now())  # and a charge after the answer
    assert await status(books, given) == ("corrected", Decimal("0.5"), "delivered")


async def test_an_answer_outlives_its_job(books: Books) -> None:
    job = await books.job("never-charged")
    await settled(books, job_id=job)
    await books.sync()
    books.days(40)
    assert await books.purge(jobs=30) == (1, 0)
    async with books.store.engine.connect() as conn:
        kept = (await conn.execute(select(t.payment_answers.c.job_id, t.payment_answers.c.answered_by))).all()
    assert kept == [(str(job), "mike")]


async def test_the_engine_s_own_write_and_an_operator_s_answer_never_lock_each_other_out(
    books: Books,
) -> None:
    import asyncio

    for number in range(8):
        job = await unnamed(books)
        books.ledger.charge(f"u{number}", "m", f"found-{number}", "1", books.clock.now())
        await books.sync()
        attempt = make_attempt(job, books.clock, allocation_id=ALLOCATION)
        async with asyncio.timeout(20):
            await asyncio.gather(
                settled(books, job_id=job, payment_session_id=f"found-{number}"),
                books.store.record_payment_evidence(attempt),
                books.sync(),
            )
        await books.sync()
        assert await status(books, job) == ("corrected", 1, "delivered")
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.jobs).values(cost_open=t.jobs.c.cost_open))


# -- found in review of #318 ---------------------------------------------------------------------------


async def test_an_id_for_a_lost_answer_on_a_job_that_succeeded_bills_nobody(books: Books) -> None:
    """The id says whose the charge is. It does not say that the signer answered: the payment stays
    ``unknown``, and the cost ``uncertain``. With ``paid`` the job, which succeeded, was billed for it."""
    job = await books.job("lost", payment="unknown", state="succeeded")
    books.ledger.charge("u1", "m", "found", "0.7", books.clock.now())
    await books.sync()
    assert await status(books, job) == ("observed", 0, "uncertain")
    await settled(books, job_id=job, payment_session_id="found")
    await books.sync()
    assert await status(books, job) == ("corrected", Decimal("0.7"), "uncertain")
    cost = await books.store.get_projection(job)
    assert cost is not None and cost.billable.fee_eth == 0
    stored = await books.store.get_job(job)
    assert stored is not None and stored.state == "succeeded"
    assert [s.payment_state for s in stored.attempts[0].sessions] == ["unknown"]
    assert (await books.reconcile()).balanced is True


async def test_a_payment_that_is_not_there_is_refused_before_usage_is_read(books: Books) -> None:
    """The read of usage is a write of its own, so what can be refused without it is refused first."""
    job = await unnamed(books)
    books.ledger.charge("u1", "m", "found", "1", books.clock.now())
    for asked, error in (
        ({"job_id": job, "attempt_number": 2}, NotFound),
        ({"job_id": job, "seq": 3, "payment_session_id": "found"}, NotFound),
        ({"job_id": await books.job("has-one"), "payment_session_id": "found"}, InvalidRequest),
        ({"job_id": await books.job("refused", payment="unpaid")}, InvalidRequest),
    ):
        with pytest.raises(error):
            await settled(books, **asked)
    async with books.store.engine.connect() as conn:
        assert (await conn.execute(select(t.usage_rows))).all() == []
        assert (await conn.execute(select(t.cost_cursor))).all() == []
    with pytest.raises(InvalidRequest, match="holds no charge"):  # this one is known only after the read
        await settled(books, job_id=job, payment_session_id="mistyped")
    async with books.store.engine.connect() as conn:
        assert len((await conn.execute(select(t.usage_rows))).all()) == 1
        assert (await conn.execute(select(t.payment_answers))).all() == []


async def test_an_id_is_refused_when_retention_counted_one_of_its_charges_that_is_gone(books: Books) -> None:
    """Two charges of one payment session that no job has. Retention deletes the older and counts it. The id
    was accepted from the one that is left, and a read of the whole ledger then gave the job both: 4 counted
    of 3 spent. The deleted row's payment session is kept, so the id is refused while the row is away too."""
    job = await unnamed(books)
    long_ago = books.clock.now() - timedelta(days=10)
    books.ledger.charge("u1", "m", "found", "1", long_ago)
    await books.sync()
    assert await books.purge(usage=5) == (0, 1)
    books.ledger.rows.clear()  # the provider's last page no longer has the old one
    books.ledger.charge("u2", "m", "found", "2", books.clock.now())
    await books.sync()
    with pytest.raises(InvalidRequest, match="counted twice"):
        await settled(books, job_id=job, payment_session_id="found")
    await books.sync()
    assert await status(books, job) == ("observed", 0, "uncertain")


async def test_an_id_is_refused_for_a_deleted_charge_that_named_its_payment_session_only_later(
    books: Books,
) -> None:
    """Retention counted the charge while the provider listed it with no payment session. It is listed with
    one now, and is cached again: it is in the purged total all the same."""
    job = await unnamed(books)
    long_ago = books.clock.now() - timedelta(days=10)
    books.ledger.charge("u1", "m", None, "1", long_ago)
    await books.sync()
    assert await books.purge(usage=5) == (0, 1)
    books.ledger.rows.clear()
    books.ledger.charge("u1", "m", "found", "1", long_ago)
    with pytest.raises(InvalidRequest, match="counted twice"):
        await settled(books, job_id=job, payment_session_id="found")
    assert await books.cached() == ["u1"]
    await books.sync()
    assert await status(books, job) == ("observed", 0, "uncertain")
    assert (await books.reconcile()).balanced is True


async def test_a_deleted_row_that_was_no_charge_does_not_stop_its_payment_session_being_given(
    books: Books,
) -> None:
    """Retention deletes a quarantined row as any other, and its fee was never in the purged total: only an
    applied charge's is. An applied charge that was deleted still stops it."""
    job = await unnamed(books)
    long_ago = books.clock.now() - timedelta(days=10)
    books.ledger.charge("u-set-aside", "m", "found", "9", long_ago, status="quarantined")
    await books.sync()
    assert await books.purge(usage=5) == (0, 1)
    record = t.purged_usage.c
    async with books.store.engine.connect() as conn:
        kept = (await conn.execute(select(record.payment_session_id, record.counted))).all()
    assert kept == [("found", False)]
    books.ledger.charge("u2", "m", "found", "2", books.clock.now())
    await books.sync()
    await settled(books, job_id=job, payment_session_id="found")
    await books.sync()
    assert await status(books, job) == ("corrected", 2, "delivered")
    after = await books.reconcile()
    assert after.purged is not None and after.balanced is True
    assert (after.purged.fee_eth, after.unattributed.fee_eth) == (0, 0)

    # and one that was a charge still stops the next
    other = await unnamed(books)
    books.ledger.charge("u3", "m", "second", "1", long_ago)
    await books.sync()
    assert (await books.purge(usage=5))[1] >= 1
    books.ledger.charge("u4", "m", "second", "1", books.clock.now())
    await books.sync()
    with pytest.raises(InvalidRequest, match="counted twice"):
        await settled(books, job_id=other, payment_session_id="second")


async def test_the_report_leaves_a_stopped_sqlite_database_as_it_was(tmp_path: Any) -> None:
    """Also its journal mode, which ``PRAGMA journal_mode=WAL`` writes into the file, and it makes no file."""
    import sqlite3

    path = tmp_path / "stopped.db"
    url = f"sqlite+aiosqlite:///{path}"
    engine = create_engine(url)
    await upgrade(engine)
    await engine.dispose()
    with sqlite3.connect(path) as raw:
        assert raw.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    held = path.read_bytes()
    assert (await open_costs(url)).payments == ()
    with sqlite3.connect(path) as raw:
        assert raw.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert path.read_bytes() == held and sorted(each.name for each in tmp_path.iterdir()) == ["stopped.db"]
    with pytest.raises(InvalidRequest, match="no database at"):
        await open_costs(f"sqlite+aiosqlite:///{tmp_path / 'mistyped.db'}")
    assert not (tmp_path / "mistyped.db").exists()


async def test_a_payment_whose_attempt_records_no_allocation_takes_no_id(books: Books) -> None:
    """Review of #318. With no allocation the check that the charge is the payment's own was skipped. The id
    was taken, the charge left the unattributed usage of the allocation it was made to, and it was in no
    allocation's books, since an attempt with none is in nobody's reconciliation: that allocation no longer
    balanced. Refused before usage is read, and under the lock."""
    job = await unnamed(books)
    async with books.store.engine.begin() as conn:
        await conn.execute(
            update(t.attempts).where(t.attempts.c.job_id == str(job)).values(allocation_id=None)
        )
    books.ledger.charge("u1", "m", "found", "1", books.clock.now())
    with pytest.raises(InvalidRequest, match="records no allocation"):
        await settled(books, job_id=job, payment_session_id="found")
    async with books.store.engine.connect() as conn:  # refused before the read
        assert (await conn.execute(select(t.usage_rows))).all() == []
    await books.sync()
    async with books.store.engine.begin() as conn:
        with pytest.raises(InvalidRequest, match="records no allocation"):
            await payment_answers.give_id(conn, (job, 1, 0), "found", "mike", "why", books.clock.now())
    books_now = await books.reconcile()
    assert books_now.balanced is True and books_now.unattributed.fee_eth == 1  # the charge is still counted
    assert await status(books, job) == ("observed", 0, "uncertain")
    async with books.store.engine.connect() as conn:
        assert (await conn.execute(select(t.payment_answers))).all() == []


async def test_a_write_off_does_not_make_a_lost_answer_billable(books: Books) -> None:
    """Review of #318. The answer was lost and the count of what got no answer was left out, so the payment
    waits. An operator gives it its id, and writes it off. The write-off came before the check for a lost
    answer, and a job that succeeded was billed for the charge."""
    job = await books.job("lost", payment="unknown", state="succeeded", answered=0, unanswered=None)
    books.ledger.charge("u1", "m", "found", "0.4", books.clock.now())
    await books.sync()
    await settled(books, job_id=job, payment_session_id="found")
    await books.sync()
    assert await status(books, job) == ("pending", Decimal("0.4"), "pending")  # the count is not known
    written = await settled(books, job_id=job)
    assert [each.answer for each in written.answers] == ["written_off"]
    await books.sync()
    cost = await books.store.get_projection(job)
    assert cost is not None and [each.cost_class for each in cost.attempts] == ["uncertain"]
    assert (cost.fees.fee_eth, cost.billable.fee_eth) == (Decimal("0.4"), 0)
    assert (await books.reconcile()).balanced is True
