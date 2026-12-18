"""When a job's cost is final (D88): the charge table of docs/contracts/payments.md#cost-classification, as
cost classification reads it (``cost_classes.waits``) and as the store asks it of every payment session at
once (``store/charges.py``). Both are asked the same questions here, and have to agree. SQLite and PostgreSQL.
"""

import itertools
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from livepeer_builder.contracts import SignedSession
from livepeer_builder.services.cost_classes import waits
from livepeer_builder.store import charges
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock
from tests.store.books import Books, open_books

COUNTS = [(None, None), (1, 0), (1, 1), (2, 0), (2, 1), (3, 2)]
DECISIONS = [None, "waited", "written_off"]


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    async with open_books(database_url, clock) as opened:
        yield opened


def every_session() -> list[tuple[SignedSession, int]]:
    """Every kind of payment session a job can have, with each number of charges that matters to it."""
    found: list[dict[str, Any]] = []
    for settled in DECISIONS:
        for answered, unanswered in COUNTS:
            found.append({"answered": answered, "unanswered": unanswered, "settled": settled, "id": True})
        for state, match in itertools.product(("paid", "unknown", "unpaid"), ("unmatched", "ambiguous")):
            found.append({"payment_state": state, "match": match, "settled": settled, "recorded": False})
        found.append({"payment_state": "unknown", "answered": 0, "unanswered": 1, "settled": settled})
        found.append({"answered": 1, "unanswered": 0, "settled": settled})  # paid, and it named no session
        found.append({"payment_state": "unpaid", "answered": 0, "unanswered": 0, "settled": settled})
        found.append({"settled": settled, "recorded": False, "id": True})
    sessions = []
    for number, (fields, stored) in enumerate(itertools.product(found, range(6))):
        told = dict(fields)
        session = f"ps-{number}" if told.pop("id", False) else None
        if session is None and stored:
            continue  # a charge is a session's by the id alone
        match = {"match": "matched"} if session else {}
        sessions.append(
            (SignedSession(manifest_id="m", payment_session_id=session, **(told | match)), stored)
        )
    return sessions


async def test_the_store_and_the_classification_agree_on_every_payment_session(books: Books) -> None:
    expected: dict[UUID, bool] = {}
    for number, (session, stored) in enumerate(every_session()):
        fields = session.model_dump(exclude={"manifest_id", "payment_session_id", "payment_state"})
        payment = session.payment_state
        name = session.payment_session_id or "none"
        job = await books.job(name, payment=payment, **(fields | {"named": session.payment_session_id}))
        for charge in range(stored):
            books.ledger.charge(f"u{number}-{charge}", "m", name, "1", books.clock.now())
        books.ledger.charge(f"ignored-{number}", "m", name, "1", books.clock.now(), status="quarantined")
        expected[job] = waits(session, stored)
    await books.sync_rows()
    async with books.store.engine.connect() as conn:
        found = await conn.execute(select(t.payment_sessions.c.job_id).where(charges.waiting()))
        waiting = {UUID(job_id) for job_id in found.scalars()}
    assert waiting == {job for job, waits_still in expected.items() if waits_still}
    assert len(waiting) > 20 and len(expected) - len(waiting) > 20


@pytest.mark.parametrize(
    ("counts", "stored", "before", "after"),
    [
        ((2, 0), 1, "pending", "pending"),  # a charge is known to be missing: no time makes that final
        ((2, 0), 2, "observed", "observed"),  # none can come
        ((2, 1), 2, "pending", "observed"),  # one may come, until it has been waited for
        ((2, 1), 3, "observed", "observed"),  # it came
        ((2, 1), 1, "pending", "pending"),
        ((None, None), 0, "pending", "pending"),  # cut off with an id: one signing was answered
        ((None, None), 1, "pending", "observed"),
    ],
)
async def test_a_cost_is_final_when_no_other_charge_can_come_or_one_was_waited_for(
    books: Books, counts: tuple[int | None, int | None], stored: int, before: str, after: str
) -> None:
    job = await books.job("s", answered=counts[0], unanswered=counts[1])
    for number in range(stored):
        books.ledger.charge(f"u{number}", "m", "s", "1", books.clock.now())
    await books.sync()
    assert await status(books, job) == before
    books.clock.advance(299)
    await books.sync()
    assert await status(books, job) == before
    books.clock.advance(1)  # a read that began five minutes after the job ended
    await books.sync()
    assert await status(books, job) == after
    assert await books.fee(job) == stored
    assert (await books.reconcile()).balanced is True


async def status(books: Books, job: UUID) -> str:
    cost = await books.store.get_projection(job)
    assert cost is not None
    return cost.status


async def test_a_read_that_failed_settles_nothing(books: Books) -> None:
    job = await books.job("s", answered=1, unanswered=1)
    books.ledger.charge("u1", "m", "s", "1", books.clock.now())
    await books.sync()
    books.clock.advance(600)
    page = books.ledger.page

    async def away(cursor: str | None, limit: int = 1000) -> Any:
        raise ConnectionError("the usage feed is away")

    books.ledger.page = away  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await books.sync()
    assert await status(books, job) == "pending"
    books.ledger.page = page  # type: ignore[method-assign]
    await books.sync()
    assert await status(books, job) == "observed"


async def test_a_read_that_began_too_early_settles_nothing_however_long_it_took(books: Books) -> None:
    """The charge may have been made after the read passed the place it belongs in."""
    job = await books.job("s", answered=1, unanswered=1)
    books.ledger.charge("u1", "m", "s", "1", books.clock.now())
    books.clock.advance(299)
    page = books.ledger.page

    async def slow(cursor: str | None, limit: int = 1000) -> Any:
        books.clock.advance(600)
        return await page(cursor, limit)

    books.ledger.page = slow  # type: ignore[method-assign]
    await books.sync()
    assert await status(books, job) == "pending"


async def test_a_charge_that_comes_after_the_wait_corrects_the_cost(books: Books) -> None:
    job = await books.job("s", answered=1, unanswered=1)
    books.ledger.charge("u1", "m", "s", "1", books.clock.now())
    books.clock.advance(300)
    await books.sync()
    assert (await status(books, job), await books.fee(job)) == ("observed", 1)
    books.ledger.charge("u2", "m", "s", "2", books.clock.now())
    await books.sync()
    assert (await status(books, job), await books.fee(job)) == ("corrected", 3)


async def test_the_decision_is_stored_so_a_read_never_judges_the_time(books: Books) -> None:
    job = await books.job("s", answered=1, unanswered=1)
    books.ledger.charge("u1", "m", "s", "1", books.clock.now())
    await books.sync()
    books.clock.advance(3600)
    assert (await books.costs.for_job(books.alice, job)).status == "pending"  # no read of usage has said so
    await books.sync()
    assert (await books.costs.for_job(books.alice, job)).status == "observed"
    stored = await books.store.get_job(job)
    assert stored is not None and stored.attempts[0].sessions[0].settled == "waited"


async def test_a_charge_whose_page_was_stored_before_the_read_failed_is_not_lost(books: Books) -> None:
    """Also one of a job that was settled: its cost is open again from the transaction that stored it."""
    books.ledger.page_size = 1
    job = await books.job("s")
    books.ledger.charge("u1", "m", "s", "1", books.clock.now())
    await books.sync()
    assert await status(books, job) == "observed"
    books.ledger.charge("u2", "m", "s", "2", books.clock.now())
    books.ledger.charge("u3", "m", "other", "2", books.clock.now())
    page = books.ledger.page

    async def fails_on_the_last(cursor: str | None, limit: int = 1000) -> Any:
        read = await page(cursor, limit)
        if any(row.id == "u3" for row in read.items):
            raise ConnectionError("cut off")
        return read

    books.ledger.page = fails_on_the_last  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await books.sync()
    assert await books.store.jobs_for_projection() == [job]
    books.ledger.page = page  # type: ignore[method-assign]
    await books.sync()
    assert (await status(books, job), await books.fee(job)) == ("corrected", 3)


async def test_a_charge_stored_while_its_job_s_cost_is_worked_out_is_not_missed(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The charge is read before the payment has its id. While its page is being stored the job ends and its
    cost is worked out, without the row: ``pending``, from evidence that looks current. The row is new to no
    later sync, so the stored charges are compared with the stored cost at every read (#316 review)."""
    from livepeer_builder.store import sql as sql_module

    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    looked = sql_module.bump_evidence_on_new_rows
    jobs: list[UUID] = []

    async def then_the_job_ends(conn: Any, rows: Any) -> None:
        await looked(conn, rows)  # it finds no job: the id is not there yet
        if not jobs:
            jobs.append(await books.job("s1"))  # the payment gets its id, and the job ends
            # another connection works its cost out now; this transaction's row is not committed yet
            found = await books.store.job_for_projection(jobs[0])
            assert found is not None
            await books.costs._refresh_projection(*found)

    monkeypatch.setattr(sql_module, "bump_evidence_on_new_rows", then_the_job_ends)
    if books.store.engine.dialect.name == "sqlite":
        pytest.skip("SQLite has one writer at a time: the job cannot end while a page is being stored")
    await books.sync()
    assert (await status(books, jobs[0]), await books.fee(jobs[0])) == ("observed", 1)


async def test_a_pending_cost_saved_after_a_final_one_from_the_same_evidence_is_not_kept(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reversed order of the case above (#316 review). One sync worked the cost out before the charge was
    committed, and saves it last: after another stored the charge, saved ``observed`` and closed the job. The
    pending save found the other's revision and wrote over it, and a closed job is not looked at again."""
    from livepeer_builder.store import sql as sql_module

    async def told_nobody(*_: object) -> None:
        return None

    job = await books.job("s1")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    save, others = books.store.save_projection, Books(books.store, books.clock, books.ledger)
    late: list[str] = []

    async def the_other_sync_ends_first(cost: Any, *args: Any, **said: Any) -> Any:
        if not late:
            late.append(cost.status)  # worked out with no charge stored
            with (
                monkeypatch.context() as before_the_id
            ):  # the charge was stored before the payment had its id
                before_the_id.setattr(sql_module, "bump_evidence_on_new_rows", told_nobody)
                await others.sync()  # stores the charge, saves ``observed`` from the same evidence, closes
        return await save(cost, *args, **said)

    found = await books.store.job_for_projection(job)
    assert found is not None
    monkeypatch.setattr(books.store, "save_projection", the_other_sync_ends_first)
    kept = await books.costs._refresh_projection(*found)
    assert late == ["pending"] and kept.status == "observed"
    for _ in range(2):
        assert (await status(books, job), await books.fee(job)) == ("observed", 1)
        await books.sync()
    assert await books.store.jobs_for_projection() == []


async def test_a_charge_whose_job_was_never_told_is_found_at_the_next_read(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However that came about: the process stopped right after it stored the charge, or its cost was stored
    over by another's. Nothing has to have been written for the next read to find it, and that read may bring
    no new row at all."""
    from livepeer_builder.store import sql as sql_module

    job = await books.job("s1")
    await books.sync()
    assert await status(books, job) == "pending"
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())

    async def told_nobody(*_: object) -> None:
        return None

    with monkeypatch.context() as stopped:
        stopped.setattr(sql_module, "bump_evidence_on_new_rows", told_nobody)
        stopped.setattr(sql_module, "reopen_missed", told_nobody)
        await books.sync()
    assert (await status(books, job), await books.fee(job)) == ("pending", 0)  # the charge is stored
    await books.sync()
    assert (await status(books, job), await books.fee(job)) == ("observed", 1)
    version = await evidence_version(books, job)
    await books.sync()  # and a cost that is final is not looked at again
    assert await evidence_version(books, job) == version


async def evidence_version(books: Books, job: UUID) -> int:
    found = await books.store.job_for_projection(job)
    assert found is not None
    return found[1]


async def test_two_sessions_of_one_attempt_under_one_manifest_keep_their_ids_and_counts(books: Books) -> None:
    """Asked for in review of #315: the matching by manifest cleared both ids when a sync found applied usage
    for a manifest that two sessions shared. Nothing derived is written over what the signer said any more."""
    job = await books.job("s1", "s2")  # one attempt, one allocation, and both name the manifest ``m``
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    books.ledger.charge("u2", "m", "s2", "2", books.clock.now())
    await books.sync()
    await books.sync()
    stored = await books.store.get_job(job)  # read again from the database
    assert stored is not None
    kept = [(s.payment_session_id, s.match, s.answered, s.unanswered) for s in stored.attempts[0].sessions]
    assert kept == [("s1", "matched", 1, 0), ("s2", "matched", 1, 0)]
    assert (await status(books, job), await books.fee(job)) == ("observed", 3)
