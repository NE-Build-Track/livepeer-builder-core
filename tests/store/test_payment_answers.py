"""``lpb costs open`` and ``lpb costs settle`` (ISS-49, D88; ``runtime/cost_settlement.py``), and the upgrade
that leaves them their work. SQLite and PostgreSQL."""

from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import column, insert, select, table, text, update

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import OpenPayments, UsagePage
from livepeer_builder.errors import InvalidRequest, NotFound
from livepeer_builder.runtime.cost_settlement import open_costs, settle
from livepeer_builder.runtime.cost_verification import verify_books
from livepeer_builder.store import SqlStore, create_engine, payment_answers
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade, upgrade
from livepeer_builder.testing import FixedClock, ScriptedTransport
from tests.store.books import ALLOCATION, Books, Ledger, open_books
from tests.store.conftest import make_attempt, make_job
from tests.store.test_async_restart import engine_on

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


async def before_ids(books: Books, name: str = "old", state: str = "succeeded") -> UUID:
    """A payment the signer confirmed and no usage was matched with, as the upgrade leaves it."""
    return await books.job(name, state=state, named=None, match="unmatched", recorded=False, answered=None, unanswered=None)  # fmt: skip


async def settled(books: Books, **asked: Any) -> Any:
    return await settle(books.store, books.ledger, books.clock, **(WHO | asked))


# -- what is open --------------------------------------------------------------------------------------


async def test_the_report_names_each_open_payment_and_who_can_close_it(books: Books) -> None:
    old = await before_ids(books)
    books.clock.advance(1)
    missing = await books.job("missing", answered=2)
    books.ledger.charge("u1", "m", "missing", "1", books.clock.now())
    books.clock.advance(1)
    waits = await books.job("waits", answered=1, unanswered=1)
    books.ledger.charge("u2", "m", "waits", "1", books.clock.now())
    await books.job("done")
    books.ledger.charge("u3", "m", "done", "1", books.clock.now())
    await books.job("lost", payment="unknown", state="uncertain")
    await books.sync()
    report = await listed(books)
    assert [(p.job_id, p.open_for, p.charges, p.payment_session_id) for p in report.payments] == [
        (old, "operator", 0, None),
        (missing, "charge", 1, "missing"),
        (waits, "wait", 1, "waits"),
    ]
    first = report.payments[0]
    assert (first.allocation_id, first.manifest_id, first.tenant_id, first.actor_id) == (
        ALLOCATION, "m", "default", "alice",
    )  # fmt: skip
    assert (first.attempt_number, first.seq) == (1, 0)
    assert first.ended_at == books.clock.now() - timedelta(seconds=2)


async def test_the_report_writes_nothing(books: Books) -> None:
    await before_ids(books)

    async def everything() -> list[Any]:
        async with books.store.engine.connect() as conn:
            return [(await conn.execute(select(each))).all() for each in t.metadata.sorted_tables]

    held = await everything()
    await listed(books)
    assert await everything() == held


# -- an id ---------------------------------------------------------------------------------------------


async def test_an_id_settles_an_old_payment_from_its_charge_also_one_stored_already(books: Books) -> None:
    job = await before_ids(books)
    books.ledger.charge("u1", "m", "found", "0.4", books.clock.now())
    await books.sync()  # the charge is stored, and nobody's
    assert await status(books, job) == ("pending", 0, "pending")
    assert (await books.reconcile()).unattributed.fee_eth == Decimal("0.4")
    done = await settled(books, job_id=job, payment_session_id="found")
    [answer] = done.answers
    assert (answer.answer, answer.payment_session_id, answer.answered_by, answer.reason) == (
        "payment_session", "found", "mike", "found in the provider's usage",
    )  # fmt: skip
    assert answer.answered_at == books.clock.now()
    await books.sync()
    assert await status(books, job) == ("observed", Decimal("0.4"), "delivered")
    report = await books.reconcile()
    assert (report.unattributed.fee_eth, report.balanced) == (0, True)
    assert (await listed(books)).payments == ()


async def test_the_command_reads_usage_first_so_a_charge_it_has_not_seen_counts(books: Books) -> None:
    job = await before_ids(books)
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
    job = await before_ids(books)
    await books.sync()  # reads the last page again: the two purged rows are cached once more
    before = await books.reconcile()
    with pytest.raises(InvalidRequest, match=says):
        await settled(books, job_id=job, payment_session_id=session)
    assert await status(books, job) == ("pending", 0, "pending")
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


async def test_an_old_payment_with_no_charge_is_written_off_as_delivered_at_no_fee(books: Books) -> None:
    job = await before_ids(books)
    await settled(books, job_id=job)
    await books.sync()
    assert await status(books, job) == ("observed", 0, "delivered")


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

    job = await before_ids(books)
    settings = EngineSettings(database_url=url(books), log_json=False)
    with pytest.raises(InvalidRequest):
        await settle_costs(settings, **(WHO | {"job_id": job} | asked))


# -- the answers are records ---------------------------------------------------------------------------


async def test_the_books_verify_after_an_answer_and_after_a_late_charge(books: Books, tmp_path: Any) -> None:
    old, aside = await before_ids(books), await books.job("s1", answered=2)
    books.ledger.charge("u1", "m", "found", "0.4", books.clock.now())
    books.ledger.charge("u2", "m", "s1", "1", books.clock.now())
    await books.sync()
    await settled(books, job_id=old, payment_session_id="found")
    await settled(books, job_id=aside)
    for _ in range(2):
        await books.sync()
        report = await verify_books(url(books), books.ledger, books.clock)
        assert (report.ok, report.differences) == (True, ())
        books.ledger.charge("late", "m", "found", "0.1", books.clock.now())  # and a charge after the answer
    assert await status(books, old) == ("corrected", Decimal("0.5"), "delivered")


async def test_an_answer_outlives_its_job(books: Books) -> None:
    job = await before_ids(books)
    await settled(books, job_id=job)
    await books.sync()
    books.days(40)
    assert await books.purge(jobs=30) == (1, 0)
    async with books.store.engine.connect() as conn:
        kept = (await conn.execute(select(t.payment_answers.c.job_id, t.payment_answers.c.answered_by))).all()
    assert kept == [(str(job), "mike")]


# -- the upgrade ---------------------------------------------------------------------------------------

ENTRIES = table(
    "lpb_payment_sessions",
    *(column(c.name, c.type) for c in t.payment_sessions.columns if c.name in (
        "job_id", "attempt_number", "seq", "manifest_id", "payment_session_id", "match_status", "payment_state",
    )),
)  # fmt: skip
OLD = {
    "matched": ("paid", "matched", "s-matched"),
    "long": ("paid", "matched", "s-long"),  # a call that paid many times: several charges, one cost
    "confirmed": ("paid", "unmatched", None),  # its job may have been delivered
    "ambiguous": ("paid", "ambiguous", None),
    "unknown": ("unknown", "unmatched", None),
    "refused": ("unpaid", "unmatched", None),
}


async def at_0026(database_url: str, clock: FixedClock) -> tuple[dict[str, UUID], Ledger]:
    """A database as the release before left it: each kind of payment on a delivered job, and the costs its
    own sync stored."""
    engine = create_engine(database_url)
    await upgrade(engine)
    store, jobs, ledger = SqlStore(engine), {}, Ledger()
    for name in OLD:
        job = make_job(clock)
        await store.create_job(job, None)
        await store.start_attempt(make_attempt(job.id, clock, allocation_id=ALLOCATION))
        jobs[name] = job.id
    await downgrade(engine, "0026")
    async with engine.begin() as conn:
        for name, (state, match, session) in OLD.items():
            await conn.execute(
                insert(ENTRIES).values(
                    job_id=str(jobs[name]), attempt_number=1, seq=0, manifest_id=f"m-{name}",
                    payment_session_id=session, match_status=match, payment_state=state,
                )
            )  # fmt: skip
        stored = {"matched": ("observed", "1", 1), "long": ("observed", "3", 3), "confirmed": ("pending", "0", 0),
                  "ambiguous": ("observed", "0", 0), "unknown": ("pending", "0", 0), "refused": ("none", "0", 0)}  # fmt: skip
        for name, (status_, fee, rows) in stored.items():
            classes = {"observed": "delivered", "pending": "pending"}
            attempts = [] if status_ == "none" else [{
                "attempt_number": 1, "cost_class": "uncertain" if name == "ambiguous" else classes[status_],
                "fees": {"fee_eth": fee, "fee_usd": None if rows else "0", "row_count": rows},
            }]  # fmt: skip
            await conn.execute(
                text(
                    "INSERT INTO lpb_cost_projections (job_id, status, fee_eth, fee_usd, row_count, attempts, "
                    "updated_at, evidence_version, revision, first_observed_at) VALUES (:job, :status, :fee, :usd, :rows, "
                    ":attempts, :at, 0, :revision, :at)"
                ),
                {"job": str(jobs[name]), "status": status_, "fee": fee, "rows": rows, "usd": None if rows else "0",
                 "attempts": __import__("json").dumps(attempts), "at": clock.now() + timedelta(seconds=1),
                 "revision": int(status_ == "observed")},
            )  # fmt: skip
    await engine.dispose()
    ledger.charge("u1", "m-matched", "s-matched", "1", clock.now(), usd=None)
    for number in range(3):
        ledger.charge(f"long{number}", "m-long", "s-long", "1", clock.now(), usd=None)
    ledger.charge("u-confirmed", "m-confirmed", "s-found", "2", clock.now(), usd=None)
    return jobs, ledger


async def test_the_report_says_before_the_upgrade_what_it_will_leave_open(
    database_url: str, clock: FixedClock
) -> None:
    jobs, _ = await at_0026(database_url, clock)
    report = await open_costs(database_url)
    assert report.revision == "0026"
    assert [(p.job_id, p.open_for, p.manifest_id) for p in report.payments] == [
        (jobs["confirmed"], "operator", "m-confirmed")
    ]
    assert report.becomes_uncertain == 2  # the ambiguous one and the one whose answer was lost


async def test_a_database_older_than_the_report_reads_is_refused(database_url: str) -> None:
    engine = create_engine(database_url)
    await upgrade(engine, "0013")
    await engine.dispose()
    with pytest.raises(InvalidRequest, match="between 0014 and"):
        await open_costs(database_url)


async def test_the_engine_starts_after_the_upgrade_and_each_old_payment_has_its_rule(
    database_url: str, clock: FixedClock
) -> None:
    jobs, ledger = await at_0026(database_url, clock)
    async with open_books(database_url, clock) as books:  # migrates, as an engine's start does
        books.ledger = ledger
        books = Books(books.store, clock, ledger)
        await books.sync()
        costs = {name: await status(books, job) for name, job in jobs.items()}
        assert costs == {
            "matched": ("observed", 1, "delivered"),  # as it was stored
            "long": ("observed", 3, "delivered"),  # held to no count: every charge it has
            "confirmed": ("pending", 0, "pending"),
            "ambiguous": ("observed", 0, "uncertain"),
            "unknown": ("observed", 0, "uncertain"),  # the rule of a lost first answer
            "refused": ("none", 0, ""),
        }
        cost = await books.store.get_projection(jobs["matched"])
        assert cost is not None and cost.first_observed_at == clock.now() + timedelta(seconds=1)  # untouched

        clock.advance(2 * 3600)  # past the alert, and an hourly read
        await books.sync()
        assert await status(books, jobs["confirmed"]) == ("pending", 0, "pending")
        assert books.costs.pending_too_long is not None and books.costs.pending_too_long[0] == 1
        report = await listed(books)
        assert [(p.job_id, p.open_for) for p in report.payments] == [(jobs["confirmed"], "operator")]

        await settled(books, job_id=jobs["confirmed"], payment_session_id="s-found")
        await books.sync()
        assert await status(books, jobs["confirmed"]) == ("observed", 2, "delivered")
        assert books.costs.pending_too_long == (0, None)
        assert (await listed(books)).payments == ()
        assert (await books.reconcile()).balanced is True
        assert (await verify_books(database_url, ledger, clock)).ok


async def test_a_long_call_from_before_gets_its_later_charge_as_a_correction(
    database_url: str, clock: FixedClock
) -> None:
    jobs, ledger = await at_0026(database_url, clock)
    async with open_books(database_url, clock) as opened:
        books = Books(opened.store, clock, ledger)
        await books.sync()
        ledger.charge("long3", "m-long", "s-long", "1", clock.now(), usd=None)
        await books.sync()
        assert await status(books, jobs["long"]) == ("corrected", 4, "delivered")


async def test_a_downgrade_after_an_answer_leaves_the_payment_matched(
    database_url: str, clock: FixedClock
) -> None:
    jobs, ledger = await at_0026(database_url, clock)
    async with open_books(database_url, clock) as opened:
        books = Books(opened.store, clock, ledger)
        await settled(books, job_id=jobs["confirmed"], payment_session_id="s-found")
        await downgrade(opened.store.engine, "0026")
        async with opened.store.engine.connect() as conn:
            row = (
                await conn.execute(
                    select(ENTRIES.c.match_status, ENTRIES.c.payment_session_id).where(
                        ENTRIES.c.job_id == str(jobs["confirmed"])
                    )
                )
            ).one()
        assert tuple(row) == ("matched", "s-found")
        await upgrade(opened.store.engine)


async def test_the_engine_s_own_write_and_an_operator_s_answer_never_lock_each_other_out(
    books: Books,
) -> None:
    import asyncio

    for number in range(8):
        job = await before_ids(books, f"old-{number}")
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
        assert (await status(books, job))[0] == "observed"
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.jobs).values(cost_open=t.jobs.c.cost_open))


# -- found in review of #318 ---------------------------------------------------------------------------


async def test_an_id_for_a_lost_answer_on_a_job_that_succeeded_bills_nobody(
    database_url: str, clock: FixedClock
) -> None:
    """The id says whose the charge is. It does not say that the signer answered: the payment stays
    ``unknown``, and the cost ``uncertain``. With ``paid`` the job, which succeeded, was billed for it."""
    jobs, ledger = await at_0026(database_url, clock)
    async with open_books(database_url, clock) as books:
        books = Books(books.store, clock, ledger)
        ledger.charge("u-unknown", "m-unknown", "s-lost", "0.7", clock.now(), usd=None)
        await books.sync()
        assert await status(books, jobs["unknown"]) == ("observed", 0, "uncertain")
        await settled(books, job_id=jobs["unknown"], payment_session_id="s-lost")
        await books.sync()
        assert await status(books, jobs["unknown"]) == ("corrected", Decimal("0.7"), "uncertain")
        cost = await books.store.get_projection(jobs["unknown"])
        assert cost is not None and cost.billable.fee_eth == 0
        stored = await books.store.get_job(jobs["unknown"])
        assert stored is not None and stored.state == "succeeded"
        assert [s.payment_state for s in stored.attempts[0].sessions] == ["unknown"]
        assert (await books.reconcile()).balanced is True


async def test_an_engine_starts_on_the_upgraded_database_and_reads_its_costs(
    database_url: str, clock: FixedClock
) -> None:
    """``BuilderEngine`` itself, and not only its store: the start migrates, recovers and reads usage."""
    jobs, ledger = await at_0026(database_url, clock)
    supply = EngineSupply(usage_source=ledger)  # type: ignore[arg-type]
    async with engine_on(database_url, clock, ScriptedTransport(), supply=supply) as engine:
        await engine.start()
        await engine.costs.sync_once()
        health = engine.health()
        assert health.ready and health.cost_sync_error is None and health.payments_without_id == 0
        found = {name: await engine.store.get_projection(job) for name, job in jobs.items()}
        said = {name: (cost.status, cost.fees.fee_eth) for name, cost in found.items() if cost is not None}
        assert said == {
            "matched": ("observed", 1), "long": ("observed", 3), "confirmed": ("pending", 0),
            "ambiguous": ("observed", 0), "unknown": ("observed", 0), "refused": ("none", 0),
        }  # fmt: skip
        report = await open_costs(database_url)
        assert [(p.job_id, p.open_for) for p in report.payments] == [(jobs["confirmed"], "operator")]


async def test_a_payment_that_is_not_there_is_refused_before_usage_is_read(books: Books) -> None:
    """The read of usage is a write of its own, so what can be refused without it is refused first."""
    old = await before_ids(books)
    books.ledger.charge("u1", "m", "found", "1", books.clock.now())
    for asked, error in (
        ({"job_id": old, "attempt_number": 2}, NotFound),
        ({"job_id": old, "seq": 3, "payment_session_id": "found"}, NotFound),
        ({"job_id": await books.job("has-one"), "payment_session_id": "found"}, InvalidRequest),
        ({"job_id": await books.job("refused", payment="unpaid")}, InvalidRequest),
    ):
        with pytest.raises(error):
            await settled(books, **asked)
    async with books.store.engine.connect() as conn:
        assert (await conn.execute(select(t.usage_rows))).all() == []
        assert (await conn.execute(select(t.cost_cursor))).all() == []
    with pytest.raises(InvalidRequest, match="holds no charge"):  # this one is known only after the read
        await settled(books, job_id=old, payment_session_id="mistyped")
    async with books.store.engine.connect() as conn:
        assert len((await conn.execute(select(t.usage_rows))).all()) == 1
        assert (await conn.execute(select(t.payment_answers))).all() == []


async def test_an_id_is_refused_when_retention_counted_one_of_its_charges_that_is_gone(books: Books) -> None:
    """Two charges of one payment session that no job has. Retention deletes the older and counts it. The id
    was accepted from the one that is left, and a read of the whole ledger then gave the job both: 4 counted
    of 3 spent. The deleted row's payment session is kept, so the id is refused while the row is away too."""
    old = await before_ids(books)
    long_ago = books.clock.now() - timedelta(days=10)
    books.ledger.charge("u1", "m", "found", "1", long_ago)
    await books.sync()
    assert await books.purge(usage=5) == (0, 1)
    books.ledger.rows.clear()  # the provider's last page no longer has the old one
    books.ledger.charge("u2", "m", "found", "2", books.clock.now())
    await books.sync()
    with pytest.raises(InvalidRequest, match="counted twice"):
        await settled(books, job_id=old, payment_session_id="found")
    await settled(books, job_id=old)  # written off instead
    await books.sync()
    assert await status(books, old) == ("observed", 0, "delivered")


async def test_the_report_before_the_upgrade_counts_the_payments_that_share_an_id(
    database_url: str, clock: FixedClock
) -> None:
    jobs, _ = await at_0026(database_url, clock)
    engine = create_engine(database_url)
    async with engine.begin() as conn:
        shared = ENTRIES.c.job_id.in_([str(jobs["matched"]), str(jobs["long"])])
        await conn.execute(update(ENTRIES).where(shared).values(payment_session_id="s-both"))
    await engine.dispose()
    report = await open_costs(database_url)
    assert report.becomes_uncertain == 4  # those two, the ambiguous one and the one whose answer was lost
    engine = create_engine(database_url)
    await upgrade(engine)
    async with engine.connect() as conn:
        both = t.payment_sessions.c.job_id.in_([str(jobs["matched"]), str(jobs["long"])])
        kept = await conn.execute(select(t.payment_sessions.c.match_status).where(both))
        assert list(kept.scalars()) == ["ambiguous", "ambiguous"]
    await engine.dispose()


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


async def test_an_ambiguous_payment_takes_no_id_and_stays_uncertain(
    database_url: str, clock: FixedClock
) -> None:
    """The upgrade says that its cost is uncertain for good. An id made it ``matched``, and its job, which
    succeeded, billable. It is refused before usage is read, and under the lock too."""
    jobs, ledger = await at_0026(database_url, clock)
    async with open_books(database_url, clock) as books:
        books = Books(books.store, clock, ledger)
        ledger.charge("u-other", "m-ambiguous", "s-other", "0.3", clock.now(), usd=None)
        await books.sync()
        with pytest.raises(InvalidRequest, match="takes no payment session"):
            await settled(books, job_id=jobs["ambiguous"], payment_session_id="s-other")
        async with books.store.engine.begin() as conn:
            key = (jobs["ambiguous"], 1, 0)
            with pytest.raises(InvalidRequest, match="takes no payment session"):
                await payment_answers.give_id(conn, key, "s-other", "mike", "why", clock.now())
        await books.sync()
        assert await status(books, jobs["ambiguous"]) == ("observed", 0, "uncertain")
        cost = await books.store.get_projection(jobs["ambiguous"])
        assert cost is not None and cost.billable.fee_eth == 0
        async with books.store.engine.connect() as conn:
            assert (await conn.execute(select(t.payment_answers))).all() == []


async def test_a_payment_whose_attempt_records_no_allocation_takes_no_id(books: Books) -> None:
    """Review of #318. With no allocation the check that the charge is the payment's own was skipped. The id
    was taken, the charge left the unattributed usage of the allocation it was made to, and it was in no
    allocation's books, since an attempt with none is in nobody's reconciliation: that allocation no longer
    balanced. Refused before usage is read, and under the lock."""
    job = await before_ids(books)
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
    await settled(books, job_id=job)  # a write-off closes it
    async with books.store.engine.connect() as conn:
        assert [row.answer for row in await conn.execute(select(t.payment_answers))] == ["written_off"]


async def test_a_charge_purged_before_the_upgrade_still_stops_its_payment_session_being_given(
    books: Books,
) -> None:
    """Found by John in review of #318. Retention deleted the first charge of a payment session before 0027,
    which kept the row's id and not its payment session. A later charge of the session is cached. The id was
    taken on the strength of that one, and a read of the whole ledger then gave the job both, with the first
    still in the purged total. The provider lists every row with its payment session, so its usage is read
    whole before an id is taken, and what it says of the deleted rows is kept."""
    from livepeer_builder.contracts import SyncCheckpoint

    old = await before_ids(books)
    long_ago = books.clock.now() - timedelta(days=10)
    books.ledger.page_size = 1
    books.ledger.charge("u1", "m", "found", "1", long_ago)
    books.ledger.charge("u-other", "m", "another", "4", long_ago)  # so the cursor is past the first page
    await books.sync()
    assert await books.purge(usage=5) == (0, 2)
    async with books.store.engine.begin() as conn:  # as the release before left them
        await conn.execute(update(t.purged_usage).values(payment_session_id=None, counted=None))
    books.ledger.charge("u2", "m", "found", "2", books.clock.now())
    await books.sync()
    async with books.store.engine.connect() as conn:
        cached = set((await conn.execute(select(t.usage_rows.c.id))).scalars())
    assert "u1" not in cached and "u2" in cached  # only the later charge is there to be looked at

    with pytest.raises(InvalidRequest, match="counted twice"):
        await settled(books, job_id=old, payment_session_id="found")
    async with books.store.engine.connect() as conn:
        named = dict(
            (await conn.execute(select(t.purged_usage.c.id, t.purged_usage.c.payment_session_id))).all()
        )
        assert named == {"u1": "found", "u-other": "another"}
        assert (await conn.execute(select(t.payment_answers))).all() == []

    # the provider's usage is read from the start, as after a cursor it refuses: nothing is counted twice
    await books.store.apply_usage((), SyncCheckpoint(resume_cursor=None))
    await books.sync()
    after = await books.reconcile()
    assert after.balanced is True and (after.purged.fee_eth, after.unattributed.fee_eth) == (5, 2)
    assert await status(books, old) == ("pending", 0, "pending")
    await settled(books, job_id=old)  # written off instead
    await books.sync()
    assert (await books.reconcile()).balanced is True


async def test_no_id_is_taken_when_what_was_purged_cannot_be_looked_up(books: Books) -> None:
    """With rows deleted before 0027 and no provider to read, the question has no answer."""
    old = await before_ids(books)
    books.ledger.charge("u1", "m", "found", "1", books.clock.now() - timedelta(days=10))
    await books.sync()
    assert await books.purge(usage=5) == (0, 1)
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.purged_usage).values(payment_session_id=None, counted=None))
    books.ledger.charge("u2", "m", "found", "2", books.clock.now())
    await books.sync()
    with pytest.raises(InvalidRequest, match="cannot be told"):
        await settle(books.store, None, books.clock, job_id=old, payment_session_id="found", **WHO)
    assert (await settle(books.store, None, books.clock, job_id=old, **WHO)).answers  # a write-off needs none


async def test_a_read_of_the_ledger_that_goes_round_settles_nothing(books: Books) -> None:
    """Review of #318. The usual read, from the engine's own cursor, ends well. The read from the start comes
    back to a cursor it was at, before it reaches the charge that was purged. It stopped there without a
    word, and the id was taken from a history that had not been read."""
    from livepeer_builder.errors import ProviderError

    old = await before_ids(books)
    long_ago = books.clock.now() - timedelta(days=10)
    books.ledger.page_size = 1
    books.ledger.charge("u-first", "m", "another", "4", long_ago)
    books.ledger.charge("u1", "m", "found", "1", long_ago)
    books.ledger.charge("u-last", "m", "another", "4", long_ago)
    await books.sync()
    assert await books.purge(usage=5) == (0, 3)
    async with books.store.engine.begin() as conn:
        await conn.execute(update(t.purged_usage).values(payment_session_id=None, counted=None))
    books.ledger.charge("u2", "m", "found", "2", books.clock.now())
    await books.sync()
    page, first = books.ledger.page, []

    async def round_and_round(cursor: str | None, limit: int = 1000) -> Any:
        if cursor == "round":  # the scan from the start, come back to where it was
            return UsagePage(items=(), next_cursor="round")
        found = await page(cursor, limit)
        if cursor is None:
            first.append(found.next_cursor)
            return found.model_copy(update={"next_cursor": "round"})
        return found  # the engine's own cursor, at the end of the ledger

    books.ledger.page = round_and_round  # type: ignore[method-assign]
    with pytest.raises(ProviderError, match="did not advance"):
        await settled(books, job_id=old, payment_session_id="found")
    async with books.store.engine.connect() as conn:
        assert (await conn.execute(select(t.payment_answers))).all() == []
        kept = await conn.execute(select(t.payment_sessions.c.payment_session_id))
        assert list(kept.scalars()) == [None]  # the payment has no id
    assert first  # the scan from the start was made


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


async def test_the_report_before_the_upgrade_names_a_payment_that_waits_for_its_first_charge(
    database_url: str, clock: FixedClock
) -> None:
    """Review of #318. It has a payment session of its own, no charge yet, and a cost that is pending. The
    upgrade keeps it open, and the report before the upgrade left it out: it listed only payments with no
    payment session. The same payment, before and after."""
    async with open_books(database_url, clock) as books:
        waiting = await books.job("s-waiting")
        done = await books.job("s-done")
        books.ledger.charge("u1", "m", "s-done", "1", clock.now())
        await books.sync()
        assert await status(books, waiting) == ("pending", 0, "pending")
        after = await open_costs(database_url)
        assert [(p.job_id, p.open_for, p.payment_session_id) for p in after.payments] == [
            (waiting, "charge", "s-waiting")
        ]
        await downgrade(books.store.engine, "0026")
    before = await open_costs(database_url)
    assert before.revision == "0026" and before.becomes_uncertain == 0
    assert [(p.job_id, p.open_for, p.payment_session_id, p.charges) for p in before.payments] == [
        (waiting, "charge", "s-waiting", 0)
    ]
    assert done not in [p.job_id for p in before.payments]
    async with open_books(database_url, clock):  # upgrades again
        again = await open_costs(database_url)
    assert [(p.job_id, p.open_for) for p in again.payments] == [(waiting, "charge")]


@pytest.mark.parametrize("deleted", ["at 0027", "before 0027"])
async def test_a_deleted_row_that_was_no_charge_does_not_stop_its_payment_session_being_given(
    books: Books, deleted: str
) -> None:
    """Review of #318. Retention deletes a quarantined row as any other, and its fee was never in the purged
    total: only an applied charge's is. Its payment session was kept all the same, so an id was refused as
    "counted twice" for a charge that is counted nowhere, and the operator was told to write the payment off.
    An applied charge that was deleted still stops it."""
    old = await before_ids(books)
    long_ago = books.clock.now() - timedelta(days=10)
    books.ledger.charge("u-set-aside", "m", "found", "9", long_ago, status="quarantined")
    await books.sync()
    assert await books.purge(usage=5) == (0, 1)
    async with books.store.engine.begin() as conn:
        record = t.purged_usage.c
        kept = (await conn.execute(select(record.payment_session_id, record.counted))).one()
        assert tuple(kept) == ("found", False)
        if deleted == "before 0027":  # as the release before left it: the id, and nothing more
            await conn.execute(update(t.purged_usage).values(payment_session_id=None, counted=None))
    books.ledger.charge("u2", "m", "found", "2", books.clock.now())
    await books.sync()
    await settled(books, job_id=old, payment_session_id="found")
    await books.sync()
    assert await status(books, old) == ("observed", 2, "delivered")
    after = await books.reconcile()
    assert after.balanced is True and (after.purged.fee_eth, after.unattributed.fee_eth) == (0, 0)
    async with books.store.engine.connect() as conn:
        assert [
            tuple(row) for row in await conn.execute(select(record.payment_session_id, record.counted))
        ] == [("found", False)]

    # and one that was a charge still stops the next
    other = await before_ids(books, "another")
    books.ledger.charge("u3", "m", "second", "1", long_ago)
    await books.sync()
    assert (await books.purge(usage=5))[1] >= 1
    books.ledger.charge("u4", "m", "second", "1", books.clock.now())
    await books.sync()
    with pytest.raises(InvalidRequest, match="counted twice"):
        await settled(books, job_id=other, payment_session_id="second")
